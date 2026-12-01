"""Invoice intake, correction and the human-in-the-loop entry points.

Ingestion is **idempotent by document content**: the same invoice document
submitted twice (a retried webhook, a forwarded email, a double upload) resolves
to the same invoice rather than creating a second one. That check happens before
any processing, because the cheapest duplicate to handle is the one you never
create.
"""

from __future__ import annotations

from dataclasses import dataclass

from ledgermind.application.extraction.service import ExtractionService
from ledgermind.application.pipeline.processor import InvoiceProcessor, ProcessResult
from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.errors import ConflictError, ValidationError
from ledgermind.core.ids import new_id
from ledgermind.core.logging import get_logger
from ledgermind.core.money import Money
from ledgermind.domain.identity.models import Principal, Scope
from ledgermind.domain.invoices.models import Invoice, InvoiceLine, InvoiceStatus
from ledgermind.domain.workflow.models import Job, JobType
from ledgermind.infrastructure.db.unit_of_work import UnitOfWorkFactory

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class IngestResult:
    invoice: Invoice
    created: bool
    duplicate_of: str | None = None
    # Present when processing ran inline: the verdict plus the reasoning behind
    # it, so the caller that submitted the document also receives the decision.
    decision: ProcessResult | None = None


class InvoiceService:
    def __init__(self, uow_factory: UnitOfWorkFactory, processor: InvoiceProcessor,
                 *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._uow = uow_factory
        self._processor = processor
        self._clock = clock

    async def ingest(self, principal: Principal, *, document_text: str, source: str = "upload",
                     source_reference: str | None = None, process_now: bool = False) -> IngestResult:
        """Create an invoice from a document and queue (or run) processing."""
        principal.require(Scope.INVOICES_WRITE)
        if not (document_text or "").strip():
            raise ValidationError("document text is required")

        content_hash = ExtractionService.content_hash(document_text)
        async with self._uow() as uow:
            existing = await uow.invoices.find_by_content_hash(principal.tenant_id, content_hash)
            if existing is not None:
                # Byte-identical resubmission: return the original, do nothing else.
                return IngestResult(existing, created=False, duplicate_of=existing.id)

            invoice = Invoice(
                id=new_id("inv"), tenant_id=principal.tenant_id, document_text=document_text,
                content_hash=content_hash, source=source, source_reference=source_reference,
                created_by=principal.id, received_at=self._clock.now(),
            )
            await uow.invoices.create(invoice)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="invoice.ingest",
                                   resource_type="invoice", resource_id=invoice.id,
                                   detail={"source": source, "reference": source_reference})
            decision: ProcessResult | None = None
            if process_now:
                decision = await self._processor.process(uow, invoice)
                log.info("invoice processed inline", extra={"invoice_id": invoice.id,
                                                            "outcome": decision.outcome.value})
            else:
                await uow.jobs.enqueue(Job(
                    id=new_id("job"), tenant_id=principal.tenant_id,
                    job_type=JobType.PROCESS_INVOICE, subject_id=invoice.id,
                    idempotency_key=f"process:{invoice.id}",
                ))
        return IngestResult(invoice, created=True, decision=decision)

    async def reprocess(self, principal: Principal, invoice_id: str) -> ProcessResult:
        """Re-run the pipeline, e.g. after a human corrected the extracted data."""
        principal.require(Scope.INVOICES_WRITE)
        async with self._uow() as uow:
            invoice = await uow.invoices.require(invoice_id, principal.tenant_id)
            if invoice.status.is_terminal:
                raise ConflictError(f"invoice is {invoice.status.value} and cannot be reprocessed")
            result = await self._processor.process(uow, invoice)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="invoice.reprocess",
                                   resource_type="invoice", resource_id=invoice_id,
                                   summary=result.explain()[:2000])
        return result

    async def correct(self, principal: Principal, invoice_id: str, *, invoice_number: str | None = None,
                      vendor_id: str | None = None, po_number: str | None = None,
                      total_major: str | None = None, gl_code: str | None = None,
                      lines: list[dict] | None = None) -> Invoice:
        """Human correction of extracted data.

        Corrected fields are marked as human-sourced with full confidence --
        a person looked at the document, which is the strongest evidence
        available, and it should let the invoice clear the confidence gate.
        """
        principal.require(Scope.INVOICES_CODE)
        async with self._uow() as uow:
            invoice = await uow.invoices.require(invoice_id, principal.tenant_id)
            if invoice.status.is_terminal:
                raise ConflictError(f"invoice is {invoice.status.value}")

            changed: dict[str, str] = {}
            if invoice_number is not None:
                invoice.invoice_number = invoice_number
                changed["invoice_number"] = invoice_number
            if vendor_id is not None:
                await uow.vendors.require(vendor_id, principal.tenant_id)
                invoice.vendor_id = vendor_id
                changed["vendor_id"] = vendor_id
            if po_number is not None:
                invoice.po_number = po_number
                changed["po_number"] = po_number
            if total_major is not None:
                invoice.total = Money.from_major(total_major, invoice.currency)
                changed["total"] = total_major
            if gl_code is not None:
                invoice.gl_code = gl_code
                invoice.coded_by = principal.id
                changed["gl_code"] = gl_code
            if lines is not None:
                invoice.lines = [
                    InvoiceLine(
                        line_no=i, description=str(raw.get("description", ""))[:500],
                        quantity=float(raw.get("quantity", 0) or 0),
                        unit_price=Money.from_major(str(raw.get("unit_price", "0")), invoice.currency),
                        amount=Money.from_major(str(raw.get("amount", "0")), invoice.currency),
                        gl_code=raw.get("gl_code"), po_line_no=raw.get("po_line_no"),
                    )
                    for i, raw in enumerate(lines, start=1)
                ]
                changed["lines"] = str(len(invoice.lines))

            if changed and invoice.extraction is not None:
                from ledgermind.domain.invoices.models import ExtractionField

                for name, value in changed.items():
                    if name in ("invoice_number", "po_number", "gl_code"):
                        invoice.extraction.fields[name] = ExtractionField(value, 1.0, source="human")
                    elif name == "total":
                        invoice.extraction.fields["total"] = ExtractionField(value, 1.0, source="human")
                # A human has verified it; clear the review reasons and lift the score.
                invoice.extraction.needs_review_reasons = ()
                invoice.extraction.overall_confidence = max(invoice.extraction.overall_confidence, 0.95)

            invoice.touch(self._clock.now())
            await uow.invoices.save(invoice)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="invoice.correct",
                                   resource_type="invoice", resource_id=invoice_id, detail=changed)
        return invoice

    async def reject(self, principal: Principal, invoice_id: str, reason: str) -> Invoice:
        principal.require(Scope.INVOICES_APPROVE)
        async with self._uow() as uow:
            invoice = await uow.invoices.require(invoice_id, principal.tenant_id)
            invoice.rejected_reason = reason
            invoice.transition(InvoiceStatus.REJECTED, now=self._clock.now(), reason=reason)
            await uow.invoices.save(invoice)
            # Any open approval for a rejected invoice is now moot.
            pending = await uow.approvals.pending_for_invoice(invoice_id, principal.tenant_id)
            if pending is not None:
                pending.cancel(self._clock.now())
                await uow.approvals.save(pending)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="invoice.reject",
                                   resource_type="invoice", resource_id=invoice_id,
                                   summary=reason[:500])
        return invoice

    # -- reads ------------------------------------------------------------ #
    async def get(self, principal: Principal, invoice_id: str) -> Invoice:
        principal.require(Scope.INVOICES_READ)
        async with self._uow() as uow:
            return await uow.invoices.require(invoice_id, principal.tenant_id)

    async def list(self, principal: Principal, **filters) -> list[Invoice]:
        principal.require(Scope.INVOICES_READ)
        async with self._uow() as uow:
            return await uow.invoices.list(principal.tenant_id, **filters)

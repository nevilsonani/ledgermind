"""The invoice processing pipeline -- where the AI meets the business rules.

One invoice flows through a fixed, auditable sequence:

    extract -> resolve vendor -> three-way match -> risk -> policy -> decide

Each stage records *why* it concluded what it did, and the final decision is
one of exactly three outcomes:

``auto_approved``
    Everything agreed: confident extraction, clean match, approved vendor, no
    risk flags, amount inside the straight-through ceiling. No human touched it.
``needs_approval``
    A human with the required role must approve; the request names the reason.
``exception`` / ``rejected``
    A match, policy or risk problem a human must resolve first.

The conservative default is deliberate: anything the system is not sure about
goes to a person. Automating the easy majority and escalating the rest is the
product; auto-paying everything would be a liability.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum

from ledgermind.application.extraction.service import ExtractionService, fields_to_header
from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.config import Settings
from ledgermind.core.ids import new_id
from ledgermind.core.logging import get_logger
from ledgermind.core.money import Money
from ledgermind.domain.approvals.models import ApprovalRequest
from ledgermind.domain.identity.models import Role
from ledgermind.domain.invoices.models import Invoice, InvoiceStatus
from ledgermind.domain.matching.engine import MatchTolerance, match_invoice
from ledgermind.domain.policy.models import (
    ApprovalOutcome,
    ApprovalTier,
    SpendPolicy,
    evaluate_policy,
)
from ledgermind.domain.risk.engine import RiskCode, VendorHistory, assess_risk
from ledgermind.domain.vendors.models import Vendor, normalize_vendor_name
from ledgermind.infrastructure.db.unit_of_work import UnitOfWork

log = get_logger(__name__)


class ProcessOutcome(StrEnum):
    AUTO_APPROVED = "auto_approved"
    NEEDS_APPROVAL = "needs_approval"
    EXCEPTION = "exception"
    NEEDS_REVIEW = "needs_review"
    REJECTED = "rejected"



def narrate(reasons: list[str]) -> str:
    """Join decision reasons into something a person can read.

    Reasons arrive as independent clauses, some already punctuated and some
    not. Joining them with a bare space produces "match exception present risk
    flag present requires approval by ap_manager or higher", which reads as one
    broken sentence -- and this string is what an approver sees at the top of
    the invoice, so it has to be legible.
    """
    sentences = []
    for reason in reasons:
        text = (reason or "").strip().rstrip(".")
        if text:
            sentences.append(text[0].upper() + text[1:])
    return ". ".join(sentences) + ("." if sentences else "")

@dataclass(slots=True)
class ProcessResult:
    invoice_id: str
    outcome: ProcessOutcome
    reasons: list[str] = field(default_factory=list)
    approval_id: str | None = None
    match_summary: dict = field(default_factory=dict)
    risk_flags: list[str] = field(default_factory=list)
    policy: dict = field(default_factory=dict)
    extraction_confidence: float = 0.0

    def explain(self) -> str:
        return narrate(list(self.reasons))


class InvoiceProcessor:
    """Runs one invoice through the whole pipeline inside a single unit of work."""

    def __init__(self, extraction: ExtractionService, settings: Settings, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._extraction = extraction
        self._settings = settings
        self._clock = clock

    async def process(self, uow: UnitOfWork, invoice: Invoice) -> ProcessResult:
        now = self._clock.now()
        today = self._clock.today()
        reasons: list[str] = []

        # ---- 1. extraction ------------------------------------------------ #
        if invoice.extraction is None or invoice.status is InvoiceStatus.RECEIVED:
            if invoice.status is InvoiceStatus.RECEIVED:
                invoice.transition(InvoiceStatus.EXTRACTING, now=now)
            outcome = await self._extraction.extract(invoice.document_text)
            invoice.extraction = outcome.result
            invoice.currency = outcome.currency
            header = fields_to_header(outcome.result.fields, outcome.currency)
            invoice.set_header(
                invoice_number=header["invoice_number"] or invoice.invoice_number,
                po_number=header["po_number"] or invoice.po_number,
                subtotal=header["subtotal"], tax=header["tax"], total=header["total"],
                invoice_date=header["invoice_date"], due_date=header["due_date"],
            )
            invoice.vendor_name_raw = header["vendor_name"] or invoice.vendor_name_raw
            if outcome.lines and not invoice.lines:
                invoice.lines = outcome.lines
            reasons.append(f"Extracted {len(outcome.result.fields)} fields at "
                           f"{outcome.result.overall_confidence:.0%} confidence.")

        confidence = invoice.extraction.overall_confidence if invoice.extraction else 0.0
        extraction_confident = confidence >= self._settings.ai_confidence_floor
        if not extraction_confident:
            reasons.append(f"Extraction confidence {confidence:.0%} is below the "
                           f"{self._settings.ai_confidence_floor:.0%} threshold.")

        # ---- 2. vendor resolution ----------------------------------------- #
        vendor = await self._resolve_vendor(uow, invoice, now)
        if vendor is not None:
            invoice.vendor_id = vendor.id
            invoice.derive_due_date(vendor.payment_terms_days)
            if invoice.gl_code is None:
                invoice.gl_code = vendor.default_gl_code
        else:
            reasons.append("Vendor could not be matched to the vendor master.")

        # Missing the fields we need to decide at all -> human review.
        if invoice.total is None or not invoice.invoice_number:
            reasons.append("Missing invoice number or total; cannot process automatically.")
            invoice.transition(InvoiceStatus.NEEDS_REVIEW, now=now, reason=narrate(reasons))
            await uow.invoices.save(invoice)
            return ProcessResult(invoice.id, ProcessOutcome.NEEDS_REVIEW, reasons,
                                 extraction_confidence=confidence)

        if invoice.status in (InvoiceStatus.EXTRACTING, InvoiceStatus.NEEDS_REVIEW):
            invoice.transition(InvoiceStatus.MATCHING, now=now)

        # ---- 3. three-way match ------------------------------------------- #
        match_result = await self._run_match(uow, invoice)
        invoice.match_summary = match_result.to_summary()
        reasons.append(match_result.explanation)

        # ---- 4. risk / fraud ---------------------------------------------- #
        risk = await self._assess_risk(uow, invoice, vendor, today)
        invoice.risk_flags = list(risk.codes)
        for signal in risk.signals:
            reasons.append(f"[{signal.severity.value}] {signal.reason}")

        # A confirmed exact duplicate is rejected outright rather than queued for
        # approval: it is not a judgement call, and it should never consume an
        # approver's attention or risk being paid twice. The record is kept so
        # the attempt stays visible and auditable.
        exact_dup = next((s for s in risk.signals if s.code is RiskCode.EXACT_DUPLICATE), None)
        if exact_dup is not None:
            invoice.rejected_reason = exact_dup.reason
            invoice.transition(InvoiceStatus.REJECTED, now=now, reason=exact_dup.reason)
            await uow.invoices.save(invoice)
            await self._audit(uow, invoice, "invoice.rejected_duplicate", reasons)
            log.info("invoice rejected as duplicate", extra={"invoice_id": invoice.id})
            return ProcessResult(invoice.id, ProcessOutcome.REJECTED, reasons,
                                 match_summary=invoice.match_summary, risk_flags=invoice.risk_flags,
                                 extraction_confidence=confidence)

        # ---- 5. policy ----------------------------------------------------- #
        policy = await self._load_policy(uow, invoice.tenant_id, invoice.currency)
        decision = evaluate_policy(
            invoice, policy,
            vendor_is_approved=bool(vendor and vendor.payable),
            match_is_clean=match_result.is_clean,
            has_blocking_risk=risk.has_blocking,
            extraction_confident=extraction_confident,
        )
        invoice.decision_reason = narrate(reasons)
        reasons.extend(decision.reasons)

        # ---- 6. decide ------------------------------------------------------ #
        if decision.outcome is ApprovalOutcome.BLOCKED:
            invoice.rejected_reason = "; ".join(decision.violations)
            invoice.transition(InvoiceStatus.EXCEPTION, now=now, reason=invoice.rejected_reason)
            await uow.invoices.save(invoice)
            await self._audit(uow, invoice, "invoice.blocked", reasons)
            return ProcessResult(invoice.id, ProcessOutcome.EXCEPTION, reasons,
                                 match_summary=invoice.match_summary, risk_flags=invoice.risk_flags,
                                 policy=decision.to_dict(), extraction_confidence=confidence)

        if decision.outcome is ApprovalOutcome.STRAIGHT_THROUGH:
            invoice.transition(InvoiceStatus.APPROVED, now=now, reason="Auto-approved within policy.")
            invoice.approved_by.append("system:auto")
            await uow.invoices.save(invoice)
            await self._audit(uow, invoice, "invoice.auto_approved", reasons)
            log.info("invoice auto-approved", extra={"invoice_id": invoice.id,
                                                     "amount_minor": invoice.amount.minor})
            return ProcessResult(invoice.id, ProcessOutcome.AUTO_APPROVED, reasons,
                                 match_summary=invoice.match_summary, risk_flags=invoice.risk_flags,
                                 policy=decision.to_dict(), extraction_confidence=confidence)

        # Needs a human. An unclean match or a risk flag is an *exception* the
        # approver must resolve; otherwise it is a routine approval.
        needs_exception = not match_result.is_clean or risk.has_blocking or not extraction_confident
        target_status = InvoiceStatus.EXCEPTION if needs_exception else InvoiceStatus.PENDING_APPROVAL
        # One narration, used for both the invoice's decision text and the
        # approval request's reason -- the approver reads this before deciding,
        # so the two must not drift apart.
        explanation = narrate(list(decision.reasons))
        invoice.transition(target_status, now=now, reason=explanation)

        approval = await self._raise_approval(uow, invoice, decision.required_role or Role.AP_MANAGER,
                                              explanation, now)
        await uow.invoices.save(invoice)
        await self._audit(uow, invoice, "invoice.routed_for_approval", reasons)
        outcome = ProcessOutcome.EXCEPTION if needs_exception else ProcessOutcome.NEEDS_APPROVAL
        return ProcessResult(invoice.id, outcome, reasons, approval_id=approval.id if approval else None,
                             match_summary=invoice.match_summary, risk_flags=invoice.risk_flags,
                             policy=decision.to_dict(), extraction_confidence=confidence)

    # ------------------------------------------------------------------ #
    async def _resolve_vendor(self, uow: UnitOfWork, invoice: Invoice, now: datetime) -> Vendor | None:
        if invoice.vendor_id:
            return await uow.vendors.get(invoice.vendor_id, invoice.tenant_id)
        if not invoice.vendor_name_raw:
            return None
        normalized = normalize_vendor_name(invoice.vendor_name_raw)
        return await uow.vendors.find_by_normalized_name(invoice.tenant_id, normalized)

    async def _run_match(self, uow: UnitOfWork, invoice: Invoice):
        tolerance = MatchTolerance.from_settings(
            price_pct=self._settings.match_price_tolerance_pct,
            quantity_pct=self._settings.match_quantity_tolerance_pct,
            amount_major=self._settings.match_amount_tolerance_major,
            currency=invoice.currency,
        )
        po = None
        receipt = None
        if invoice.po_number:
            po = await uow.procurement.get_po_by_number(invoice.tenant_id, invoice.po_number)
            if po is not None:
                receipts = await uow.procurement.receipts_for_po(po.id, invoice.tenant_id)
                receipt = _merge_receipts(receipts)
        return match_invoice(invoice, po, receipt, tolerance=tolerance)

    async def _assess_risk(self, uow: UnitOfWork, invoice: Invoice, vendor: Vendor | None, today: date):
        priors = await uow.invoices.priors_for_duplicate_check(
            invoice.tenant_id, invoice.vendor_id, invoice.id
        )
        history = None
        if vendor is not None:
            paid_count, mean_minor, max_minor = await uow.vendors.payment_history(
                invoice.tenant_id, vendor.id
            )
            history = VendorHistory(
                is_new=paid_count == 0,
                is_active=vendor.payable,
                bank_recently_changed=vendor.recently_changed_bank,
                paid_count=paid_count, mean_amount_minor=mean_minor, max_amount_minor=max_minor,
            )
        return assess_risk(
            amount=invoice.amount, invoice_number=invoice.invoice_number,
            vendor_id=invoice.vendor_id, po_number=invoice.po_number,
            invoice_date=invoice.invoice_date,
            submitted_weekday=invoice.received_at.weekday() if invoice.received_at else None,
            priors=priors, vendor_history=history,
            duplicate_window_days=self._settings.duplicate_window_days,
        )

    async def _load_policy(self, uow: UnitOfWork, tenant_id: str, currency: str) -> SpendPolicy:
        stored = await uow.policies.get(tenant_id)
        if stored is not None:
            return stored
        # Sensible default policy when a tenant has not configured one.
        return SpendPolicy(
            tenant_id=tenant_id, currency=currency,
            approval_tiers=(
                ApprovalTier(Money.from_major("5000", currency), Role.CONTROLLER),
                ApprovalTier(Money.from_major("25000", currency), Role.ADMIN),
            ),
            require_po_at_or_above=Money.from_major("10000", currency),
            auto_approve_ceiling=Money.from_major(
                str(self._settings.auto_approve_ceiling_major), currency
            ),
        )

    async def _raise_approval(self, uow: UnitOfWork, invoice: Invoice, role: Role,
                              reason: str, now: datetime) -> ApprovalRequest | None:
        existing = await uow.approvals.pending_for_invoice(invoice.id, invoice.tenant_id)
        if existing is not None:
            return existing
        # Segregation of duties: whoever created or coded this invoice cannot
        # approve it. Encoded on the request so the rule travels with the item.
        forbidden = {who for who in (invoice.created_by, invoice.coded_by) if who}
        approval = ApprovalRequest(
            id=new_id("apr"), tenant_id=invoice.tenant_id, invoice_id=invoice.id,
            amount=invoice.amount, required_role=role, reason=reason[:2000],
            forbidden_approver_ids=frozenset(forbidden), created_at=now,
        )
        await uow.approvals.create(approval)
        await uow.jobs.enqueue(_notify_job(invoice, approval))
        return approval

    async def _audit(self, uow: UnitOfWork, invoice: Invoice, action: str, reasons: list[str]) -> None:
        await uow.audit.record(
            tenant_id=invoice.tenant_id, actor_id="system", actor_kind="agent",
            action=action, resource_type="invoice", resource_id=invoice.id,
            summary=narrate(reasons)[:2000],
            detail={"status": invoice.status.value, "amount_minor": invoice.amount.minor,
                    "risk_flags": invoice.risk_flags},
        )


def _merge_receipts(receipts: list):
    """Collapse multiple partial receipts for a PO into one cumulative view."""
    if not receipts:
        return None
    if len(receipts) == 1:
        return receipts[0]
    from ledgermind.domain.procurement.models import GoodsReceipt, GoodsReceiptLine

    totals: dict[int, float] = {}
    latest = receipts[0]
    for receipt in receipts:
        for line in receipt.lines:
            totals[line.po_line_no] = totals.get(line.po_line_no, 0.0) + line.quantity_received
    merged_lines = [
        GoodsReceiptLine(po_line_no=no, quantity_received=qty, received_date=latest.lines[0].received_date)
        for no, qty in totals.items()
    ]
    return GoodsReceipt(id=latest.id, tenant_id=latest.tenant_id,
                        receipt_number=f"{len(receipts)} receipts", po_id=latest.po_id,
                        lines=merged_lines, created_at=latest.created_at)


def _notify_job(invoice: Invoice, approval: ApprovalRequest):
    from ledgermind.domain.workflow.models import Job, JobType

    return Job(
        id=new_id("job"), tenant_id=invoice.tenant_id, job_type=JobType.NOTIFY_APPROVER,
        subject_id=approval.id, priority=50,
        payload={"invoice_id": invoice.id, "amount_minor": invoice.amount.minor,
                 "currency": invoice.amount.currency, "required_role": approval.required_role.value},
        idempotency_key=f"notify:{approval.id}",
    )

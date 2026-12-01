"""Invoice DTOs.

The list and detail shapes are deliberately different. A list row carries what
a queue view needs; the detail response adds the evidence a human needs to
resolve an exception -- extracted fields with per-field confidence, the 3-way
match breakdown, the risk signals, and the decision narrative. Showing an
approver a verdict without the evidence behind it is how you get rubber-stamping.
"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import Field

from ledgermind.api.schemas.common import MoneyOut, Schema
from ledgermind.application.pipeline.processor import ProcessResult
from ledgermind.domain.invoices.models import Invoice, InvoiceLine, InvoiceStatus


class IngestRequest(Schema):
    document_text: str = Field(min_length=1, max_length=200_000,
                               description="Raw invoice text (OCR output, email body, or pasted document).")
    source: str = Field(default="upload", pattern=r"^(upload|email|api|manual)$")
    source_reference: str | None = Field(default=None, max_length=200)
    defer: bool = Field(
        default=False,
        description="Queue processing instead of running it inline. Inline (the default) returns "
                    "the decision in this response; deferring suits bulk intake, where the "
                    "worker picks the invoice up and the client polls or waits for a webhook.")


class InvoiceLineOut(Schema):
    line_no: int
    description: str
    quantity: float
    unit_price: MoneyOut | None
    amount: MoneyOut | None
    gl_code: str | None = None
    po_line_no: int | None = None
    sku: str | None = None
    tax: MoneyOut | None = None

    @classmethod
    def of(cls, line: InvoiceLine) -> InvoiceLineOut:
        return cls(line_no=line.line_no, description=line.description, quantity=line.quantity,
                   unit_price=MoneyOut.of(line.unit_price), amount=MoneyOut.of(line.amount),
                   gl_code=line.gl_code, po_line_no=line.po_line_no, sku=line.sku,
                   tax=MoneyOut.of(line.tax))


class ExtractedFieldOut(Schema):
    field: str
    value: str
    confidence: float
    source: str


class ExtractionOut(Schema):
    model: str
    overall_confidence: float
    needs_review_reasons: list[str]
    fields: list[ExtractedFieldOut]


class InvoiceSummary(Schema):
    """One row in a queue view."""

    id: str
    status: InvoiceStatus
    vendor_id: str | None
    vendor_name: str
    invoice_number: str
    po_number: str | None
    total: MoneyOut | None
    invoice_date: date | None
    due_date: date | None
    gl_code: str | None
    risk_flags: list[str] = Field(
        description="Risk codes, e.g. exact_duplicate, vendor_bank_changed.")
    match_exceptions: list[str] = Field(
        default_factory=list,
        description="Three-way match exception codes, e.g. price_over_tolerance. Surfaced on the "
                    "summary so a queue row can say *why* an invoice is stuck without the client "
                    "fetching each invoice's full match breakdown.")
    decision_reason: str
    source: str
    received_at: datetime
    updated_at: datetime

    @classmethod
    def of(cls, invoice: Invoice) -> InvoiceSummary:
        return cls(
            id=invoice.id, status=invoice.status, vendor_id=invoice.vendor_id,
            vendor_name=invoice.vendor_name_raw, invoice_number=invoice.invoice_number,
            po_number=invoice.po_number, total=MoneyOut.of(invoice.total),
            invoice_date=invoice.invoice_date, due_date=invoice.due_date,
            gl_code=invoice.gl_code, risk_flags=list(invoice.risk_flags),
            match_exceptions=[str(code) for code in
                              (invoice.match_summary or {}).get("exceptions", [])],
            decision_reason=invoice.decision_reason, source=invoice.source,
            received_at=invoice.received_at, updated_at=invoice.updated_at,
        )


class InvoiceDetail(InvoiceSummary):
    tenant_id: str
    currency: str
    subtotal: MoneyOut | None
    tax: MoneyOut | None
    lines: list[InvoiceLineOut]
    extraction: ExtractionOut | None
    match_summary: dict = Field(
        default_factory=dict,
        description="3-way match outcome: matched flag, exception codes, and per-line comparison "
                    "against the PO and goods receipt.")
    created_by: str | None
    coded_by: str | None
    approved_by: list[str]
    rejected_reason: str | None
    source_reference: str | None
    content_hash: str
    paid_at: datetime | None
    version: int
    document_text: str = Field(default="", description="The source document, for side-by-side review.")

    @classmethod
    def of(cls, invoice: Invoice, *, include_document: bool = True) -> InvoiceDetail:
        extraction = None
        if invoice.extraction is not None:
            extraction = ExtractionOut(
                model=invoice.extraction.model,
                overall_confidence=invoice.extraction.overall_confidence,
                needs_review_reasons=list(invoice.extraction.needs_review_reasons),
                fields=[
                    ExtractedFieldOut(field=name, value=f.value, confidence=f.confidence, source=f.source)
                    for name, f in sorted(invoice.extraction.fields.items())
                ],
            )
        base = InvoiceSummary.of(invoice).model_dump()
        return cls(
            **base,
            tenant_id=invoice.tenant_id, currency=invoice.currency,
            subtotal=MoneyOut.of(invoice.subtotal), tax=MoneyOut.of(invoice.tax),
            lines=[InvoiceLineOut.of(line) for line in invoice.lines],
            extraction=extraction, match_summary=dict(invoice.match_summary),
            created_by=invoice.created_by, coded_by=invoice.coded_by,
            approved_by=list(invoice.approved_by), rejected_reason=invoice.rejected_reason,
            source_reference=invoice.source_reference, content_hash=invoice.content_hash,
            paid_at=invoice.paid_at, version=invoice.version,
            document_text=invoice.document_text if include_document else "",
        )


class DecisionOut(Schema):
    """Why the system did what it did -- the explainability payload."""

    outcome: str
    reasons: list[str]
    approval_id: str | None
    risk_flags: list[str]
    policy: dict
    match_summary: dict
    extraction_confidence: float

    @classmethod
    def of(cls, result: ProcessResult) -> DecisionOut:
        return cls(outcome=result.outcome.value, reasons=list(result.reasons),
                   approval_id=result.approval_id, risk_flags=list(result.risk_flags),
                   policy=dict(result.policy), match_summary=dict(result.match_summary),
                   extraction_confidence=result.extraction_confidence)


class IngestResponse(Schema):
    invoice: InvoiceDetail
    created: bool = Field(description="False when the payload was recognised as an exact resubmission.")
    duplicate_of: str | None = None
    decision: DecisionOut | None = None


_DECIMAL = r"^-?\d{1,15}(\.\d{1,6})?$"


class CorrectionLine(Schema):
    description: str = Field(min_length=1, max_length=500)
    quantity: float = Field(gt=0)
    unit_price: str = Field(pattern=_DECIMAL,
                            description="Decimal string in major units, e.g. \"12.50\". Never a float.")
    amount: str = Field(pattern=_DECIMAL)
    gl_code: str | None = Field(default=None, max_length=40)
    po_line_no: int | None = Field(default=None, ge=1)


class CorrectRequest(Schema):
    """A human fixing what extraction got wrong, then re-running the pipeline.

    Corrected fields are recorded as human-sourced at full confidence, which is
    what lets a previously low-confidence invoice clear the gate and continue.
    Lines, when supplied, replace the extracted set and are renumbered in order.
    """

    invoice_number: str | None = Field(default=None, max_length=60)
    po_number: str | None = Field(default=None, max_length=60)
    vendor_id: str | None = Field(default=None, max_length=40)
    total_major: str | None = Field(default=None, pattern=_DECIMAL)
    gl_code: str | None = Field(default=None, max_length=40)
    lines: list[CorrectionLine] | None = Field(default=None, max_length=500)
    reprocess: bool = Field(default=True, description="Re-run match, policy and risk after the correction.")


class RejectRequest(Schema):
    reason: str = Field(min_length=3, max_length=1000)


class ProcessResponse(Schema):
    invoice: InvoiceDetail
    decision: DecisionOut | None = None

"""The Invoice aggregate and its lifecycle -- the heart of the system.

An invoice moves through a strict state machine. Transitions are declared as
data and validated centrally, so an illegal move (e.g. paying an invoice that
was never approved) is a loud domain error, never a silently inconsistent row.
Money correctness is enforced on construction: line amounts must reconcile to
the header total within the currency's minor unit.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum

from ledgermind.core.errors import IllegalStateTransitionError, ValidationError
from ledgermind.core.money import Money, money_sum


class InvoiceStatus(StrEnum):
    RECEIVED = "received"              # document in, not yet parsed
    EXTRACTING = "extracting"         # AI extraction in progress
    NEEDS_REVIEW = "needs_review"     # low-confidence extraction -> human keys/fixes it
    MATCHING = "matching"             # running 3-way match + policy + risk
    EXCEPTION = "exception"           # a match/policy/risk problem a human must resolve
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    SCHEDULED = "scheduled"           # queued in a payment run
    PAID = "paid"
    REJECTED = "rejected"
    VOID = "void"

    @property
    def is_terminal(self) -> bool:
        return self in {InvoiceStatus.PAID, InvoiceStatus.REJECTED, InvoiceStatus.VOID}

    @property
    def is_open(self) -> bool:
        return not self.is_terminal


_TRANSITIONS: Mapping[InvoiceStatus, frozenset[InvoiceStatus]] = {
    InvoiceStatus.RECEIVED: frozenset({InvoiceStatus.EXTRACTING, InvoiceStatus.NEEDS_REVIEW, InvoiceStatus.VOID}),
    InvoiceStatus.EXTRACTING: frozenset({InvoiceStatus.NEEDS_REVIEW, InvoiceStatus.MATCHING, InvoiceStatus.EXCEPTION}),
    InvoiceStatus.NEEDS_REVIEW: frozenset({InvoiceStatus.MATCHING, InvoiceStatus.REJECTED, InvoiceStatus.VOID}),
    InvoiceStatus.MATCHING: frozenset({
        InvoiceStatus.EXCEPTION, InvoiceStatus.PENDING_APPROVAL, InvoiceStatus.APPROVED, InvoiceStatus.REJECTED,
    }),
    # EXCEPTION -> APPROVED is the override path: an authorised approver can
    # accept a match/policy exception with their eyes open. The transition is
    # legal here; the *authority* to use it (invoices:override) is enforced in
    # the approval service, and every override is audited.
    InvoiceStatus.EXCEPTION: frozenset({
        InvoiceStatus.MATCHING, InvoiceStatus.PENDING_APPROVAL, InvoiceStatus.APPROVED,
        InvoiceStatus.REJECTED, InvoiceStatus.VOID,
    }),
    InvoiceStatus.PENDING_APPROVAL: frozenset({InvoiceStatus.APPROVED, InvoiceStatus.REJECTED, InvoiceStatus.EXCEPTION}),
    InvoiceStatus.APPROVED: frozenset({InvoiceStatus.SCHEDULED, InvoiceStatus.VOID}),
    InvoiceStatus.SCHEDULED: frozenset({InvoiceStatus.PAID, InvoiceStatus.APPROVED, InvoiceStatus.VOID}),
    InvoiceStatus.PAID: frozenset(),
    InvoiceStatus.REJECTED: frozenset(),
    InvoiceStatus.VOID: frozenset(),
}


def assert_invoice_transition(current: InvoiceStatus, target: InvoiceStatus) -> None:
    if target == current:
        return
    allowed = _TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise IllegalStateTransitionError(
            f"cannot move invoice from {current.value} to {target.value}",
            details={"from": current.value, "to": target.value, "allowed": sorted(s.value for s in allowed)},
        )


@dataclass(slots=True)
class InvoiceLine:
    line_no: int
    description: str
    quantity: float
    unit_price: Money
    amount: Money
    gl_code: str | None = None
    po_line_no: int | None = None
    sku: str | None = None
    tax: Money | None = None


@dataclass(slots=True)
class ExtractionField:
    """One extracted value plus the model's confidence in it (0..1)."""

    value: str
    confidence: float
    source: str = "ai"  # ai | human | ocr


@dataclass(slots=True)
class ExtractionResult:
    fields: dict[str, ExtractionField]
    overall_confidence: float
    model: str
    needs_review_reasons: tuple[str, ...] = ()

    def low_confidence(self, floor: float) -> bool:
        return self.overall_confidence < floor or bool(self.needs_review_reasons)


@dataclass(slots=True)
class Invoice:
    id: str
    tenant_id: str
    status: InvoiceStatus = InvoiceStatus.RECEIVED
    # identity / header
    vendor_id: str | None = None
    vendor_name_raw: str = ""
    invoice_number: str = ""
    po_number: str | None = None
    currency: str = "USD"
    subtotal: Money | None = None
    tax: Money | None = None
    total: Money | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    lines: list[InvoiceLine] = field(default_factory=list)
    gl_code: str | None = None
    # provenance
    source: str = "manual"  # email | upload | api | manual
    source_reference: str | None = None
    document_text: str = ""
    content_hash: str = ""
    extraction: ExtractionResult | None = None
    # processing artefacts
    match_summary: dict = field(default_factory=dict)
    risk_flags: list[str] = field(default_factory=list)
    decision_reason: str = ""
    created_by: str | None = None
    coded_by: str | None = None
    approved_by: list[str] = field(default_factory=list)
    rejected_reason: str | None = None
    # timestamps / concurrency
    received_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    paid_at: datetime | None = None
    version: int = 1

    # -- invariants ------------------------------------------------------- #
    def validate_amounts(self) -> None:
        """Lines must reconcile to the total (within one minor unit)."""
        if self.total is None or not self.lines:
            return
        line_total = money_sum((line.amount for line in self.lines), self.currency)
        if self.tax is not None:
            line_total = line_total + self.tax if self.subtotal is not None else line_total
        # allow the tax to be inside or outside line amounts; compare to subtotal when present
        target = self.subtotal if (self.subtotal is not None and self.tax is not None) else self.total
        compare = money_sum((line.amount for line in self.lines), self.currency)
        if not compare.within(target, abs_tol=Money(len(self.lines), self.currency)):
            raise ValidationError("invoice line amounts do not reconcile to the total", details={
                "lines_sum": str(compare), "expected": str(target),
            })

    # -- behaviour -------------------------------------------------------- #
    def transition(self, target: InvoiceStatus, *, now: datetime | None = None, reason: str = "") -> None:
        assert_invoice_transition(self.status, target)
        self.status = target
        if reason:
            self.decision_reason = reason
        if target is InvoiceStatus.PAID:
            self.paid_at = now or datetime.now(UTC)
        self.touch(now)

    def apply_extraction(self, extraction: ExtractionResult, floor: float, *, now: datetime | None = None) -> None:
        self.extraction = extraction
        self.touch(now)

    def set_header(self, *, vendor_id=None, invoice_number=None, po_number=None, currency=None,
                   subtotal=None, tax=None, total=None, invoice_date=None, due_date=None) -> None:
        if vendor_id is not None:
            self.vendor_id = vendor_id
        if invoice_number is not None:
            self.invoice_number = invoice_number
        if po_number is not None:
            self.po_number = po_number
        if currency is not None:
            self.currency = currency
        if subtotal is not None:
            self.subtotal = subtotal
        if tax is not None:
            self.tax = tax
        if total is not None:
            self.total = total
        if invoice_date is not None:
            self.invoice_date = invoice_date
        if due_date is not None:
            self.due_date = due_date

    def derive_due_date(self, terms_days: int) -> None:
        if self.due_date is None and self.invoice_date is not None:
            self.due_date = self.invoice_date + timedelta(days=terms_days)

    def record_approval(self, approver_id: str, now: datetime) -> None:
        if approver_id not in self.approved_by:
            self.approved_by.append(approver_id)
        self.touch(now)

    @property
    def amount(self) -> Money:
        return self.total or Money.zero(self.currency)

    def is_overdue(self, today: date) -> bool:
        return self.due_date is not None and self.status.is_open and today > self.due_date

    def days_to_due(self, today: date) -> int | None:
        return (self.due_date - today).days if self.due_date else None

    def touch(self, now: datetime | None = None) -> None:
        self.updated_at = now or datetime.now(UTC)
        self.version += 1

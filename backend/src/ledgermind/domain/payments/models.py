"""Payments and payment runs.

Ledgermind schedules and tracks payments but does not itself move money -- in a
real deployment a payment rail (ACH/SEPA/wire provider) sits behind the
``payments`` integration. Modelling payment runs and per-invoice payment status
lets us demonstrate the full approve -> schedule -> settle lifecycle, enforce
"never pay an unapproved or on-hold invoice", and capture early-payment
discounts, without touching real funds.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum

from ledgermind.core.errors import IllegalStateTransitionError, ValidationError
from ledgermind.core.money import Money, money_sum


class PaymentStatus(StrEnum):
    SCHEDULED = "scheduled"
    SUBMITTED = "submitted"      # handed to the payment rail
    SETTLED = "settled"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in {PaymentStatus.SETTLED, PaymentStatus.CANCELLED}


_PAYMENT_TRANSITIONS = {
    PaymentStatus.SCHEDULED: frozenset({PaymentStatus.SUBMITTED, PaymentStatus.CANCELLED}),
    PaymentStatus.SUBMITTED: frozenset({PaymentStatus.SETTLED, PaymentStatus.FAILED}),
    PaymentStatus.FAILED: frozenset({PaymentStatus.SCHEDULED, PaymentStatus.CANCELLED}),
    PaymentStatus.SETTLED: frozenset(),
    PaymentStatus.CANCELLED: frozenset(),
}


class PaymentMethod(StrEnum):
    ACH = "ach"
    WIRE = "wire"
    SEPA = "sepa"
    CHECK = "check"
    CARD = "card"


@dataclass(slots=True)
class Payment:
    id: str
    tenant_id: str
    invoice_id: str
    vendor_id: str
    amount: Money
    method: PaymentMethod = PaymentMethod.ACH
    status: PaymentStatus = PaymentStatus.SCHEDULED
    scheduled_date: date | None = None
    discount_captured: Money | None = None
    run_id: str | None = None
    external_reference: str | None = None
    failure_reason: str | None = None
    idempotency_key: str = ""
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    settled_at: datetime | None = None
    version: int = 1

    def transition(self, target: PaymentStatus, now: datetime, *, reference: str | None = None, reason: str | None = None) -> None:
        if target != self.status and target not in _PAYMENT_TRANSITIONS.get(self.status, frozenset()):
            raise IllegalStateTransitionError(
                f"cannot move payment from {self.status.value} to {target.value}",
                details={"from": self.status.value, "to": target.value},
            )
        self.status = target
        if reference:
            self.external_reference = reference
        if reason:
            self.failure_reason = reason
        if target is PaymentStatus.SETTLED:
            self.settled_at = now
        self.version += 1


class PaymentRunStatus(StrEnum):
    DRAFT = "draft"
    APPROVED = "approved"
    PROCESSING = "processing"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class PaymentRun:
    id: str
    tenant_id: str
    currency: str
    method: PaymentMethod = PaymentMethod.ACH
    status: PaymentRunStatus = PaymentRunStatus.DRAFT
    payment_ids: list[str] = field(default_factory=list)
    scheduled_date: date | None = None
    created_by: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    version: int = 1

    def total(self, amounts: list[Money]) -> Money:
        if amounts and any(a.currency != self.currency for a in amounts):
            raise ValidationError("payment run mixes currencies")
        return money_sum(amounts, self.currency)

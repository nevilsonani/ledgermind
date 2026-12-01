"""Approval and payment DTOs."""

from __future__ import annotations

from datetime import date, datetime

from pydantic import Field

from ledgermind.api.schemas.common import MoneyOut, Schema
from ledgermind.application.services.approval_service import ScheduleResult
from ledgermind.domain.approvals.models import ApprovalDecision, ApprovalRequest, ApprovalStatus
from ledgermind.domain.identity.models import Principal, Role
from ledgermind.domain.payments.models import Payment, PaymentMethod, PaymentStatus


class ApprovalActionOut(Schema):
    actor_id: str
    decision: ApprovalDecision
    at: datetime
    note: str = ""


class ApprovalOut(Schema):
    id: str
    tenant_id: str
    invoice_id: str
    amount: MoneyOut
    required_role: Role
    reason: str = Field(description="Why a human was asked: which policy, match or risk rule fired.")
    status: ApprovalStatus
    assigned_to: str | None
    forbidden_approver_ids: list[str] = Field(
        description="Principals barred by segregation of duties -- typically whoever keyed or coded it.")
    actions: list[ApprovalActionOut]
    created_at: datetime
    decided_at: datetime | None
    decided_by: str | None
    version: int
    # Computed for the caller, so the UI can disable the button *and* say why.
    can_i_approve: bool | None = None
    blocked_reason: str | None = None

    @classmethod
    def of(cls, approval: ApprovalRequest, *, viewer: Principal | None = None) -> "ApprovalOut":
        can_approve: bool | None = None
        blocked: str | None = None
        if viewer is not None:
            can_approve, blocked = approval.can_approve(viewer)
        return cls(
            id=approval.id, tenant_id=approval.tenant_id, invoice_id=approval.invoice_id,
            amount=MoneyOut.of(approval.amount), required_role=approval.required_role,
            reason=approval.reason, status=approval.status, assigned_to=approval.assigned_to,
            forbidden_approver_ids=sorted(approval.forbidden_approver_ids),
            actions=[ApprovalActionOut(actor_id=a.actor_id, decision=a.decision, at=a.at, note=a.note)
                     for a in approval.actions],
            created_at=approval.created_at, decided_at=approval.decided_at,
            decided_by=approval.decided_by, version=approval.version,
            can_i_approve=can_approve, blocked_reason=blocked or None,
        )


class DecideRequest(Schema):
    approve: bool
    note: str = Field(default="", max_length=1000,
                      description="Required in spirit for a rejection or an override; stored on the audit trail.")


class PaymentOut(Schema):
    id: str
    tenant_id: str
    invoice_id: str
    vendor_id: str
    amount: MoneyOut
    method: PaymentMethod
    status: PaymentStatus
    scheduled_date: date | None
    discount_captured: MoneyOut | None
    external_reference: str | None
    failure_reason: str | None
    run_id: str | None
    created_at: datetime
    settled_at: datetime | None
    version: int

    @classmethod
    def of(cls, payment: Payment) -> "PaymentOut":
        return cls(
            id=payment.id, tenant_id=payment.tenant_id, invoice_id=payment.invoice_id,
            vendor_id=payment.vendor_id, amount=MoneyOut.of(payment.amount), method=payment.method,
            status=payment.status, scheduled_date=payment.scheduled_date,
            discount_captured=MoneyOut.of(payment.discount_captured),
            external_reference=payment.external_reference, failure_reason=payment.failure_reason,
            run_id=payment.run_id, created_at=payment.created_at,
            settled_at=payment.settled_at, version=payment.version,
        )


class SchedulePaymentRequest(Schema):
    invoice_id: str = Field(min_length=4, max_length=40)
    method: PaymentMethod = PaymentMethod.ACH
    scheduled_date: date | None = Field(
        default=None,
        description="Omit to let the scheduler choose: the due date, or the discount deadline "
                    "when an early-pay discount beats holding the cash.")


class ScheduleResponse(Schema):
    payment: PaymentOut
    created: bool = Field(description="False when an existing payment was returned for an idempotent retry.")
    discount_captured: MoneyOut | None = None

    @classmethod
    def of(cls, result: ScheduleResult) -> "ScheduleResponse":
        return cls(payment=PaymentOut.of(result.payment), created=result.created,
                   discount_captured=MoneyOut.of(result.discount_captured))

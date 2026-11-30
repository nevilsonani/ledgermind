"""Approval and payment services -- the two places money actually moves.

Both enforce their controls in the domain, not the UI:

* approving requires the right role, a sufficient personal limit, and passing
  segregation of duties (you cannot approve what you entered);
* scheduling a payment requires an approved invoice, a payable vendor, and an
  idempotency key, so a retried request can never pay twice.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.errors import (
    ConflictError,
    PolicyViolationError,
    ValidationError,
)
from ledgermind.core.ids import new_id
from ledgermind.core.logging import get_logger
from ledgermind.core.money import Money
from ledgermind.domain.approvals.models import ApprovalRequest, ApprovalStatus
from ledgermind.domain.identity.models import Principal, Scope
from ledgermind.domain.invoices.models import Invoice, InvoiceStatus
from ledgermind.domain.payments.models import Payment, PaymentMethod, PaymentStatus
from ledgermind.domain.workflow.models import Job, JobType
from ledgermind.infrastructure.db.unit_of_work import UnitOfWorkFactory

log = get_logger(__name__)


class ApprovalService:
    def __init__(self, uow_factory: UnitOfWorkFactory, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._uow = uow_factory
        self._clock = clock

    async def list_pending(self, principal: Principal, *, mine_only: bool = False) -> list[ApprovalRequest]:
        principal.require(Scope.INVOICES_READ)
        async with self._uow() as uow:
            pending = await uow.approvals.list(principal.tenant_id, status=ApprovalStatus.PENDING.value)
        if not mine_only:
            return pending
        # "Mine" = requests this principal is actually allowed to action.
        return [a for a in pending if a.can_approve(principal)[0]]

    async def decide(self, principal: Principal, approval_id: str, *, approve: bool,
                     note: str = "") -> ApprovalRequest:
        principal.require(Scope.INVOICES_APPROVE)
        now = self._clock.now()
        async with self._uow() as uow:
            approval = await uow.approvals.require(approval_id, principal.tenant_id)
            invoice = await uow.invoices.require(approval.invoice_id, principal.tenant_id)
            expected = approval.version

            if approve:
                # Approving an invoice that is sitting on a match/policy/risk
                # exception is an *override*: a higher bar than a routine
                # approval, because the system already flagged a problem.
                overriding = invoice.status is InvoiceStatus.EXCEPTION
                if overriding:
                    principal.require(Scope.INVOICES_OVERRIDE)

                # Raises SegregationOfDutiesError / ValidationError with the reason.
                approval.approve(principal, now, note)
                invoice.record_approval(principal.id, now)
                who = principal.display_name or principal.id
                if invoice.status in (InvoiceStatus.PENDING_APPROVAL, InvoiceStatus.EXCEPTION):
                    invoice.transition(
                        InvoiceStatus.APPROVED, now=now,
                        reason=(f"Exception overridden and approved by {who}." if overriding
                                else f"Approved by {who}."),
                    )
                action = "invoice.override_approve" if overriding else "invoice.approve"
            else:
                approval.reject(principal, now, note)
                invoice.rejected_reason = note or "Rejected by approver."
                invoice.transition(InvoiceStatus.REJECTED, now=now, reason=invoice.rejected_reason)
                action = "invoice.reject"

            # Optimistic concurrency: two approvers clicking at once -> one wins.
            await uow.approvals.save(approval, expected_version=expected)
            await uow.invoices.save(invoice)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action=action,
                                   resource_type="invoice", resource_id=invoice.id,
                                   summary=note[:500],
                                   detail={"approval_id": approval_id, "amount_minor": approval.amount.minor})
            log.info("approval decided", extra={"approval_id": approval_id, "approved": approve})
        return approval


@dataclass(frozen=True, slots=True)
class ScheduleResult:
    payment: Payment
    created: bool
    discount_captured: Money | None = None


class PaymentService:
    def __init__(self, uow_factory: UnitOfWorkFactory, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._uow = uow_factory
        self._clock = clock

    async def schedule(self, principal: Principal, invoice_id: str, *,
                       method: PaymentMethod = PaymentMethod.ACH,
                       scheduled_date: date | None = None,
                       idempotency_key: str | None = None) -> ScheduleResult:
        """Queue an approved invoice for payment.

        Four gates, all of which must pass: the invoice is approved, the vendor
        is payable (not on hold after a bank change), it is not already
        scheduled, and the idempotency key is unused.
        """
        principal.require(Scope.PAYMENTS_EXECUTE)
        now = self._clock.now()
        today = self._clock.today()

        async with self._uow() as uow:
            invoice = await uow.invoices.require(invoice_id, principal.tenant_id)

            # Idempotency comes first, deliberately. A retried request (lost
            # response, double-click, queue redelivery) must get the original
            # payment back, not a 409 -- and by this point the invoice is
            # already SCHEDULED, so the status gate below would reject it.
            existing = await uow.payments.for_invoice(invoice_id, principal.tenant_id)
            live = [p for p in existing if p.status is not PaymentStatus.CANCELLED]
            if live:
                return ScheduleResult(live[0], created=False)

            if invoice.status is not InvoiceStatus.APPROVED:
                raise PolicyViolationError(
                    f"only approved invoices can be paid (this one is {invoice.status.value})",
                    details={"invoice_id": invoice_id, "status": invoice.status.value},
                )
            if invoice.vendor_id is None:
                raise ValidationError("invoice has no vendor; cannot pay")

            vendor = await uow.vendors.require(invoice.vendor_id, principal.tenant_id)
            if not vendor.payable:
                raise PolicyViolationError(
                    f"vendor is {vendor.status.value}; payments are blocked"
                    + (" pending bank-change re-verification" if vendor.recently_changed_bank else ""),
                    details={"vendor_id": vendor.id, "status": vendor.status.value},
                )
            if vendor.bank is None:
                raise PolicyViolationError("vendor has no bank details on file")

            existing = await uow.payments.for_invoice(invoice_id, principal.tenant_id)
            live = [p for p in existing if p.status is not PaymentStatus.CANCELLED]
            if live:
                return ScheduleResult(live[0], created=False)

            pay_date, discount = self._choose_date(invoice, vendor, today, scheduled_date)
            amount = invoice.amount - discount if discount else invoice.amount

            payment = Payment(
                id=new_id("pay"), tenant_id=principal.tenant_id, invoice_id=invoice_id,
                vendor_id=vendor.id, amount=amount, method=method,
                scheduled_date=pay_date, discount_captured=discount,
                idempotency_key=idempotency_key or f"pay:{invoice_id}",
                created_at=now,
            )
            created = await uow.payments.create(payment)
            if created is None:
                # Idempotency key already used -> return the original payment.
                again = await uow.payments.for_invoice(invoice_id, principal.tenant_id)
                return ScheduleResult(again[0], created=False)

            invoice.transition(InvoiceStatus.SCHEDULED, now=now,
                               reason=f"Scheduled for payment on {pay_date}.")
            await uow.invoices.save(invoice)
            await uow.jobs.enqueue(Job(
                id=new_id("job"), tenant_id=principal.tenant_id, job_type=JobType.EXECUTE_PAYMENT,
                subject_id=payment.id, idempotency_key=f"execute:{payment.id}",
                payload={"invoice_id": invoice_id},
            ))
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="payment.schedule",
                                   resource_type="payment", resource_id=payment.id,
                                   summary=f"Scheduled {amount} to {vendor.name} on {pay_date}",
                                   detail={"invoice_id": invoice_id, "amount_minor": amount.minor,
                                           "discount_minor": discount.minor if discount else 0})
        return ScheduleResult(payment, created=True, discount_captured=discount)

    def _choose_date(self, invoice: Invoice, vendor, today: date,
                     requested: date | None) -> tuple[date, Money | None]:
        """Pay as late as the terms allow -- unless an early-pay discount beats it.

        Holding cash to the due date is free working capital; taking a 2/10
        discount is a ~36% annualised return. Choosing between them is one of
        the few genuinely valuable optimisations in AP.
        """
        if requested is not None:
            return requested, None
        due = invoice.due_date or (today + timedelta(days=vendor.payment_terms_days))
        if vendor.early_pay_discount_pct > 0 and vendor.early_pay_discount_days > 0 and invoice.invoice_date:
            discount_deadline = invoice.invoice_date + timedelta(days=vendor.early_pay_discount_days)
            if today <= discount_deadline:
                discount = invoice.amount.percent(vendor.early_pay_discount_pct)
                return max(today, min(discount_deadline, due)), discount
        return max(today, due), None

    async def execute(self, payment_id: str, tenant_id: str) -> Payment:
        """Hand the payment to the rail and mark it submitted.

        In this build the rail is simulated: no real funds move. A production
        deployment swaps this for the ACH/SEPA provider behind the same call,
        and the external reference it returns is stored for reconciliation.
        """
        now = self._clock.now()
        async with self._uow() as uow:
            payment = await uow.payments.get(payment_id, tenant_id)
            if payment is None:
                raise ConflictError("payment not found")
            if payment.status is not PaymentStatus.SCHEDULED:
                return payment  # already handled; executing twice is a no-op
            payment.transition(PaymentStatus.SUBMITTED, now, reference=f"SIM-{payment.id[-10:]}")
            await uow.payments.save(payment)
            await uow.audit.record(tenant_id=tenant_id, actor_id="system", actor_kind="worker",
                                   action="payment.submit", resource_type="payment",
                                   resource_id=payment.id,
                                   detail={"reference": payment.external_reference})
        return payment

    async def settle(self, payment_id: str, tenant_id: str) -> Payment:
        now = self._clock.now()
        async with self._uow() as uow:
            payment = await uow.payments.get(payment_id, tenant_id)
            if payment is None:
                raise ConflictError("payment not found")
            if payment.status is PaymentStatus.SETTLED:
                return payment
            payment.transition(PaymentStatus.SETTLED, now)
            await uow.payments.save(payment)
            invoice = await uow.invoices.get(payment.invoice_id, tenant_id)
            if invoice is not None and invoice.status is InvoiceStatus.SCHEDULED:
                invoice.transition(InvoiceStatus.PAID, now=now, reason="Payment settled.")
                await uow.invoices.save(invoice)
            await uow.audit.record(tenant_id=tenant_id, actor_id="system", actor_kind="worker",
                                   action="payment.settle", resource_type="payment",
                                   resource_id=payment.id,
                                   detail={"invoice_id": payment.invoice_id})
        return payment

    async def list(self, principal: Principal, **filters) -> list[Payment]:
        principal.require(Scope.PAYMENTS_READ)
        async with self._uow() as uow:
            return await uow.payments.list(principal.tenant_id, **filters)

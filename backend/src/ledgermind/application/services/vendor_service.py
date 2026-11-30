"""Vendor management and spend analytics.

The vendor service owns the bank-detail control: changing a vendor's bank
details puts them ON_HOLD and blocks payment until a second person verifies the
change. That one rule defeats the most common and most expensive AP fraud,
so it is enforced here rather than left to process discipline.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.errors import ConflictError, ValidationError
from ledgermind.core.ids import new_id
from ledgermind.core.logging import get_logger
from ledgermind.core.money import Money
from ledgermind.domain.identity.models import Principal, Scope
from ledgermind.domain.invoices.models import InvoiceStatus
from ledgermind.domain.vendors.models import BankAccountRef, Vendor, normalize_vendor_name
from ledgermind.infrastructure.db.unit_of_work import UnitOfWorkFactory

log = get_logger(__name__)


class VendorService:
    def __init__(self, uow_factory: UnitOfWorkFactory, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._uow = uow_factory
        self._clock = clock

    async def create(self, principal: Principal, *, name: str, email: str | None = None,
                     payment_terms_days: int = 30, default_gl_code: str | None = None,
                     early_pay_discount_pct: float = 0.0, early_pay_discount_days: int = 0,
                     account_number: str | None = None, routing_number: str | None = None) -> Vendor:
        principal.require(Scope.VENDORS_WRITE)
        now = self._clock.now()
        async with self._uow() as uow:
            normalized = normalize_vendor_name(name)
            if await uow.vendors.find_by_normalized_name(principal.tenant_id, normalized):
                # Duplicate vendor records split spend and hide duplicate invoices.
                raise ConflictError("a vendor with a very similar name already exists",
                                    details={"normalized_name": normalized})
            vendor = Vendor(
                id=new_id("ven"), tenant_id=principal.tenant_id, name=name, email=email,
                payment_terms_days=payment_terms_days, default_gl_code=default_gl_code,
                early_pay_discount_pct=early_pay_discount_pct,
                early_pay_discount_days=early_pay_discount_days, created_at=now, updated_at=now,
            )
            bank_blob = None
            if account_number and routing_number:
                vendor.set_bank(BankAccountRef.build(account_number, routing_number),
                                changed_by=principal.id, now=now)
                vendor.activate(now)
                bank_blob = f"{routing_number}/{account_number}"
            await uow.vendors.create(vendor, bank_details=bank_blob)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="vendor.create",
                                   resource_type="vendor", resource_id=vendor.id,
                                   detail={"name": name, "has_bank": bool(bank_blob)})
        return vendor

    async def update_bank(self, principal: Principal, vendor_id: str, *,
                          account_number: str, routing_number: str) -> Vendor:
        """Change bank details. A real change puts the vendor on hold."""
        principal.require(Scope.VENDORS_WRITE)
        now = self._clock.now()
        async with self._uow() as uow:
            vendor = await uow.vendors.require(vendor_id, principal.tenant_id)
            changed = vendor.set_bank(BankAccountRef.build(account_number, routing_number),
                                      changed_by=principal.id, now=now)
            await uow.vendors.save(vendor, bank_details=f"{routing_number}/{account_number}",
                                   update_bank=True)
            await uow.audit.record(
                tenant_id=principal.tenant_id, actor_id=principal.id, actor_kind=principal.kind,
                action="vendor.bank_change" if changed else "vendor.bank_set",
                resource_type="vendor", resource_id=vendor_id,
                summary=("Bank details CHANGED; vendor placed on hold pending verification."
                         if changed else "Bank details set."),
                detail={"last4": vendor.bank.last4 if vendor.bank else None},
            )
            if changed:
                log.warning("vendor bank details changed", extra={"vendor_id": vendor_id})
        return vendor

    async def verify_bank(self, principal: Principal, vendor_id: str) -> Vendor:
        """Second-person verification that releases the hold.

        Deliberately requires a *different* principal from the one who made the
        change -- a change plus self-verification is exactly the attack this
        control exists to stop.
        """
        principal.require(Scope.VENDORS_WRITE)
        now = self._clock.now()
        async with self._uow() as uow:
            vendor = await uow.vendors.require(vendor_id, principal.tenant_id)
            if not vendor.bank_change_history:
                raise ConflictError("there is no pending bank change to verify")
            last = vendor.bank_change_history[-1]
            if last.verified:
                raise ConflictError("the latest bank change is already verified")
            if last.changed_by == principal.id:
                raise ConflictError(
                    "bank changes must be verified by someone other than the person who made them",
                    details={"changed_by": last.changed_by},
                )
            vendor.verify_bank(verified_by=principal.id, now=now)
            await uow.vendors.save(vendor)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="vendor.bank_verify",
                                   resource_type="vendor", resource_id=vendor_id,
                                   summary="Bank change verified; vendor released for payment.")
        return vendor

    async def reveal_bank(self, principal: Principal, vendor_id: str) -> str | None:
        """Decrypt bank details. Privileged and always audited."""
        principal.require(Scope.VENDORS_BANK_READ)
        async with self._uow() as uow:
            details = await uow.vendors.decrypt_bank_details(vendor_id, principal.tenant_id)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="vendor.bank_reveal",
                                   resource_type="vendor", resource_id=vendor_id,
                                   summary="Decrypted bank details were viewed.")
        return details

    async def get(self, principal: Principal, vendor_id: str) -> Vendor:
        principal.require(Scope.VENDORS_READ)
        async with self._uow() as uow:
            return await uow.vendors.require(vendor_id, principal.tenant_id)

    async def list(self, principal: Principal, **filters) -> list[Vendor]:
        principal.require(Scope.VENDORS_READ)
        async with self._uow() as uow:
            return await uow.vendors.list(principal.tenant_id, **filters)


# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class DashboardSummary:
    currency: str
    invoice_counts: dict[str, int]
    open_payable_minor: int
    scheduled_minor: int
    overdue_count: int
    exceptions_count: int
    pending_approvals: int
    touchless_rate: float
    jobs: dict[str, int]
    top_gl: list[dict] = field(default_factory=list)
    cash_forecast: list[dict] = field(default_factory=list)


class AnalyticsService:
    """Read-model queries for the dashboard. No writes, no domain mutation."""

    def __init__(self, uow_factory: UnitOfWorkFactory, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._uow = uow_factory
        self._clock = clock

    async def dashboard(self, principal: Principal) -> DashboardSummary:
        principal.require(Scope.ANALYTICS_READ)
        today = self._clock.today()
        async with self._uow() as uow:
            tenant = await uow.identity.get_tenant(principal.tenant_id)
            currency = tenant.base_currency if tenant else "USD"
            counts = await uow.invoices.count_by_status(principal.tenant_id)
            totals = await uow.invoices.totals_by_status(principal.tenant_id)
            overdue = await uow.invoices.list(principal.tenant_id, overdue_before=today, limit=500)
            pending_approvals = len(await uow.approvals.list(principal.tenant_id, status="pending"))
            scheduled = await uow.payments.scheduled_total(principal.tenant_id)
            jobs = await uow.jobs.counts_by_status(principal.tenant_id)
            gl = await uow.invoices.spend_by_gl(principal.tenant_id, limit=8)
            upcoming = await uow.invoices.upcoming_due(principal.tenant_id,
                                                       through=today + timedelta(days=30))

        open_states = (InvoiceStatus.PENDING_APPROVAL.value, InvoiceStatus.APPROVED.value,
                       InvoiceStatus.EXCEPTION.value, InvoiceStatus.SCHEDULED.value)
        open_payable = sum(totals.get(s, 0) for s in open_states)

        # Touchless rate: the headline metric for an AP automation product --
        # what share of processed invoices never needed a human.
        auto = counts.get(InvoiceStatus.APPROVED.value, 0) + counts.get(InvoiceStatus.PAID.value, 0)
        handled = sum(counts.get(s, 0) for s in (
            InvoiceStatus.APPROVED.value, InvoiceStatus.PAID.value, InvoiceStatus.EXCEPTION.value,
            InvoiceStatus.PENDING_APPROVAL.value, InvoiceStatus.REJECTED.value,
            InvoiceStatus.NEEDS_REVIEW.value, InvoiceStatus.SCHEDULED.value,
        ))
        touchless = round(auto / handled, 4) if handled else 0.0

        buckets: dict[str, int] = {}
        for due, amount in upcoming:
            if due is None:
                continue
            week = (due - today).days // 7
            label = "overdue" if (due - today).days < 0 else f"week {max(0, week) + 1}"
            buckets[label] = buckets.get(label, 0) + amount

        return DashboardSummary(
            currency=currency,
            invoice_counts=counts,
            open_payable_minor=open_payable,
            scheduled_minor=scheduled,
            overdue_count=len([i for i in overdue if i.status.is_open]),
            exceptions_count=counts.get(InvoiceStatus.EXCEPTION.value, 0),
            pending_approvals=pending_approvals,
            touchless_rate=touchless,
            jobs=jobs,
            top_gl=[{"gl_code": code, "amount_minor": amount} for code, amount in gl],
            cash_forecast=[{"bucket": k, "amount_minor": v} for k, v in sorted(buckets.items())],
        )

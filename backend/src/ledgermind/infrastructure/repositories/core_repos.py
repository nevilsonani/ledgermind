"""Repositories for identity, vendors, procurement, invoices, approvals,
payments, policy, audit and integration bookkeeping.

Every tenant-scoped read takes a ``tenant_id`` and filters on it. Cross-tenant
reads return ``None`` rather than raising "forbidden", so the API cannot leak
the existence of another tenant's records through differing error codes.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import and_, desc, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ledgermind.core.context import current_context
from ledgermind.core.errors import DuplicateError, NotFoundError, OptimisticConcurrencyError
from ledgermind.core.ids import new_id
from ledgermind.core.redaction import scrub
from ledgermind.domain.approvals.models import ApprovalRequest, ApprovalStatus
from ledgermind.domain.identity.models import ApiKey, Tenant, User
from ledgermind.domain.invoices.models import Invoice, InvoiceStatus
from ledgermind.domain.payments.models import Payment, PaymentStatus
from ledgermind.domain.policy.models import SpendPolicy
from ledgermind.domain.procurement.models import GoodsReceipt, PurchaseOrder
from ledgermind.domain.vendors.models import Vendor, VendorStatus
from ledgermind.infrastructure.crypto.encryption import SecretCipher
from ledgermind.infrastructure.db import orm
from ledgermind.infrastructure.repositories import mappers as m



def _is_invoice_duplicate(exc: IntegrityError) -> bool:
    """True only when the invoice natural-key index was violated.

    Matching on the index/constraint name keeps the DuplicateError honest
    across both SQLite and PostgreSQL, whose messages differ.
    """
    message = str(getattr(exc, "orig", exc)).lower()
    return (
        "uq_invoice_vendor_number_live" in message
        or ("invoices" in message and "invoice_number" in message)
    )

# --------------------------------------------------------------------------- #
class IdentityRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create_tenant(self, tenant: Tenant) -> None:
        self._s.add(orm.TenantRow(
            id=tenant.id, name=tenant.name, slug=tenant.slug, base_currency=tenant.base_currency,
            auto_approve_ceiling_minor=tenant.auto_approve_ceiling_minor,
            is_active=tenant.is_active, created_at=tenant.created_at,
        ))
        await self._s.flush()

    async def get_tenant(self, tenant_id: str) -> Tenant | None:
        row = await self._s.get(orm.TenantRow, tenant_id)
        return m.tenant_to_domain(row) if row else None

    async def get_tenant_by_slug(self, slug: str) -> Tenant | None:
        row = (await self._s.execute(select(orm.TenantRow).where(orm.TenantRow.slug == slug))).scalar_one_or_none()
        return m.tenant_to_domain(row) if row else None

    async def create_user(self, user: User) -> None:
        row = orm.UserRow(id=user.id, tenant_id=user.tenant_id, email=user.email,
                          password_hash=user.password_hash, created_at=user.created_at)
        m.user_apply(row, user)
        self._s.add(row)
        await self._s.flush()

    async def get_user(self, user_id: str) -> User | None:
        row = await self._s.get(orm.UserRow, user_id)
        return m.user_to_domain(row) if row else None

    async def get_user_by_email(self, email: str) -> User | None:
        row = (await self._s.execute(
            select(orm.UserRow).where(orm.UserRow.email == (email or "").strip().lower())
        )).scalar_one_or_none()
        return m.user_to_domain(row) if row else None

    async def save_user(self, user: User) -> None:
        row = await self._s.get(orm.UserRow, user.id)
        if row is None:
            raise NotFoundError("user not found")
        m.user_apply(row, user)
        await self._s.flush()

    async def list_users(self, tenant_id: str) -> list[User]:
        rows = (await self._s.execute(
            select(orm.UserRow).where(orm.UserRow.tenant_id == tenant_id).order_by(orm.UserRow.created_at)
        )).scalars().all()
        return [m.user_to_domain(r) for r in rows]

    async def users_with_role_at_least(self, tenant_id: str, min_rank: int) -> list[User]:
        """Candidate approvers: anyone whose role outranks the requirement."""
        users = await self.list_users(tenant_id)
        return [u for u in users if u.is_active and u.role.rank >= min_rank]

    async def create_api_key(self, key: ApiKey) -> None:
        self._s.add(orm.ApiKeyRow(
            id=key.id, tenant_id=key.tenant_id, created_by=key.created_by, name=key.name,
            prefix=key.prefix, secret_hash=key.secret_hash, role=key.role.value,
            granted_scopes=[s.value for s in key.granted_scopes],
            expires_at=key.expires_at, created_at=key.created_at,
        ))
        await self._s.flush()

    async def get_api_key_by_prefix(self, prefix: str) -> ApiKey | None:
        row = (await self._s.execute(
            select(orm.ApiKeyRow).where(orm.ApiKeyRow.prefix == prefix)
        )).scalar_one_or_none()
        return m.apikey_to_domain(row) if row else None

    async def touch_api_key(self, key_id: str, now: datetime) -> None:
        row = await self._s.get(orm.ApiKeyRow, key_id)
        if row is not None:
            row.last_used_at = now
            await self._s.flush()

    async def revoke_api_key(self, key_id: str, tenant_id: str, now: datetime) -> bool:
        row = await self._s.get(orm.ApiKeyRow, key_id)
        if row is None or row.tenant_id != tenant_id or row.revoked_at is not None:
            return False
        row.revoked_at = now
        await self._s.flush()
        return True

    async def list_api_keys(self, tenant_id: str) -> list[ApiKey]:
        rows = (await self._s.execute(
            select(orm.ApiKeyRow).where(orm.ApiKeyRow.tenant_id == tenant_id)
        )).scalars().all()
        return [m.apikey_to_domain(r) for r in rows]


# --------------------------------------------------------------------------- #
class VendorRepository:
    def __init__(self, session: AsyncSession, cipher: SecretCipher) -> None:
        self._s = session
        self._cipher = cipher

    async def create(self, vendor: Vendor, *, bank_details: str | None = None) -> None:
        row = orm.VendorRow(id=vendor.id, tenant_id=vendor.tenant_id, name=vendor.name,
                            normalized_name=vendor.normalized_name, created_at=vendor.created_at)
        m.vendor_apply(row, vendor)
        if bank_details:
            row.encrypted_bank_details = self._cipher.encrypt(bank_details, associated=vendor.id)
        self._s.add(row)
        await self._s.flush()

    async def get(self, vendor_id: str, tenant_id: str) -> Vendor | None:
        row = await self._s.get(orm.VendorRow, vendor_id)
        if row is None or row.tenant_id != tenant_id:
            return None
        return m.vendor_to_domain(row)

    async def require(self, vendor_id: str, tenant_id: str) -> Vendor:
        vendor = await self.get(vendor_id, tenant_id)
        if vendor is None:
            raise NotFoundError("vendor not found", details={"vendor_id": vendor_id})
        return vendor

    async def save(self, vendor: Vendor, *, bank_details: str | None = None, update_bank: bool = False) -> None:
        row = await self._s.get(orm.VendorRow, vendor.id)
        if row is None:
            raise NotFoundError("vendor not found")
        m.vendor_apply(row, vendor)
        if update_bank:
            row.encrypted_bank_details = (
                self._cipher.encrypt(bank_details, associated=vendor.id) if bank_details else None
            )
        await self._s.flush()

    async def decrypt_bank_details(self, vendor_id: str, tenant_id: str) -> str | None:
        row = await self._s.get(orm.VendorRow, vendor_id)
        if row is None or row.tenant_id != tenant_id or not row.encrypted_bank_details:
            return None
        return self._cipher.decrypt(row.encrypted_bank_details, associated=vendor_id)

    async def find_by_normalized_name(self, tenant_id: str, normalized: str) -> Vendor | None:
        row = (await self._s.execute(select(orm.VendorRow).where(and_(
            orm.VendorRow.tenant_id == tenant_id, orm.VendorRow.normalized_name == normalized
        )))).scalars().first()
        return m.vendor_to_domain(row) if row else None

    async def list(self, tenant_id: str, *, status: str | None = None, search: str | None = None,
                   limit: int = 100, offset: int = 0) -> list[Vendor]:
        query = select(orm.VendorRow).where(orm.VendorRow.tenant_id == tenant_id)
        if status:
            query = query.where(orm.VendorRow.status == status)
        if search:
            like = f"%{search.lower()}%"
            query = query.where(or_(func.lower(orm.VendorRow.name).like(like),
                                    orm.VendorRow.normalized_name.like(like)))
        rows = (await self._s.execute(
            query.order_by(orm.VendorRow.name).limit(limit).offset(offset)
        )).scalars().all()
        return [m.vendor_to_domain(r) for r in rows]

    async def count(self, tenant_id: str) -> int:
        return (await self._s.execute(
            select(func.count()).select_from(orm.VendorRow).where(orm.VendorRow.tenant_id == tenant_id)
        )).scalar_one()

    async def payment_history(self, tenant_id: str, vendor_id: str) -> tuple[int, int, int]:
        """(paid_count, mean_amount_minor, max_amount_minor) for anomaly scoring."""
        row = (await self._s.execute(
            select(func.count(), func.avg(orm.InvoiceRow.total_minor), func.max(orm.InvoiceRow.total_minor))
            .where(and_(orm.InvoiceRow.tenant_id == tenant_id, orm.InvoiceRow.vendor_id == vendor_id,
                        orm.InvoiceRow.status == InvoiceStatus.PAID.value))
        )).one()
        count, mean, maximum = row
        return int(count or 0), int(mean or 0), int(maximum or 0)


# --------------------------------------------------------------------------- #
class ProcurementRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create_po(self, po: PurchaseOrder) -> None:
        self._s.add(m.po_to_row(po))
        await self._s.flush()

    async def get_po(self, po_id: str, tenant_id: str) -> PurchaseOrder | None:
        row = await self._s.get(orm.PurchaseOrderRow, po_id)
        if row is None or row.tenant_id != tenant_id:
            return None
        return m.po_to_domain(row)

    async def get_po_by_number(self, tenant_id: str, po_number: str) -> PurchaseOrder | None:
        row = (await self._s.execute(select(orm.PurchaseOrderRow).where(and_(
            orm.PurchaseOrderRow.tenant_id == tenant_id, orm.PurchaseOrderRow.po_number == po_number
        )))).scalars().first()
        return m.po_to_domain(row) if row else None

    async def save_po(self, po: PurchaseOrder) -> None:
        row = await self._s.get(orm.PurchaseOrderRow, po.id)
        if row is None:
            raise NotFoundError("purchase order not found")
        row.status = po.status.value
        row.version = po.version
        by_no = {line.line_no: line for line in po.lines}
        for line_row in row.lines:
            domain_line = by_no.get(line_row.line_no)
            if domain_line is not None:
                line_row.billed_quantity = domain_line.billed_quantity
                line_row.received_quantity = domain_line.received_quantity
        await self._s.flush()

    async def list_pos(self, tenant_id: str, *, status: str | None = None, vendor_id: str | None = None,
                       limit: int = 100, offset: int = 0) -> list[PurchaseOrder]:
        query = select(orm.PurchaseOrderRow).where(orm.PurchaseOrderRow.tenant_id == tenant_id)
        if status:
            query = query.where(orm.PurchaseOrderRow.status == status)
        if vendor_id:
            query = query.where(orm.PurchaseOrderRow.vendor_id == vendor_id)
        rows = (await self._s.execute(
            query.order_by(desc(orm.PurchaseOrderRow.created_at)).limit(limit).offset(offset)
        )).scalars().all()
        return [m.po_to_domain(r) for r in rows]

    async def add_receipt(self, receipt: GoodsReceipt) -> None:
        self._s.add(m.receipt_to_row(receipt))
        await self._s.flush()

    async def receipts_for_po(self, po_id: str, tenant_id: str) -> list[GoodsReceipt]:
        rows = (await self._s.execute(select(orm.GoodsReceiptRow).where(and_(
            orm.GoodsReceiptRow.po_id == po_id, orm.GoodsReceiptRow.tenant_id == tenant_id
        )))).scalars().all()
        return [m.receipt_to_domain(r) for r in rows]


# --------------------------------------------------------------------------- #
class InvoiceRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create(self, invoice: Invoice) -> Invoice:
        """Insert an invoice.

        A unique-constraint violation here is a *business* event -- this vendor
        already has an invoice with this number -- so it is surfaced as a
        domain ``DuplicateError``. The insert runs inside a SAVEPOINT so that
        failing it rolls back only this statement, leaving the surrounding unit
        of work usable (the caller may still want to record an audit entry or
        flag the duplicate).
        """
        row = orm.InvoiceRow(id=invoice.id, tenant_id=invoice.tenant_id, received_at=invoice.received_at)
        m.invoice_apply(row, invoice)
        try:
            async with self._s.begin_nested():
                self._s.add(row)
                await self._s.flush()
        except IntegrityError as exc:
            if not _is_invoice_duplicate(exc):
                raise
            raise DuplicateError(
                "an invoice with this number already exists for this vendor",
                details={"invoice_number": invoice.invoice_number, "vendor_id": invoice.vendor_id},
            ) from exc
        return invoice

    async def get(self, invoice_id: str, tenant_id: str) -> Invoice | None:
        row = await self._s.get(orm.InvoiceRow, invoice_id)
        if row is None or row.tenant_id != tenant_id:
            return None
        return m.invoice_to_domain(row)

    async def require(self, invoice_id: str, tenant_id: str) -> Invoice:
        invoice = await self.get(invoice_id, tenant_id)
        if invoice is None:
            raise NotFoundError("invoice not found", details={"invoice_id": invoice_id})
        return invoice

    async def save(self, invoice: Invoice, *, expected_version: int | None = None) -> None:
        row = await self._s.get(orm.InvoiceRow, invoice.id)
        if row is None:
            raise NotFoundError("invoice not found")
        if expected_version is not None and row.version != expected_version:
            raise OptimisticConcurrencyError("invoice was modified concurrently", details={
                "invoice_id": invoice.id, "expected": expected_version, "actual": row.version,
            })
        m.invoice_apply(row, invoice)
        if expected_version is not None:
            # Advance the stored version here rather than trusting the caller
            # to have mutated through a method that bumps it. A caller who
            # sets a field directly would otherwise leave the row's version
            # unchanged and silently disable the concurrency check for
            # everyone else holding that row.
            row.version = expected_version + 1
            invoice.version = row.version
        try:
            async with self._s.begin_nested():
                await self._s.flush()
        except IntegrityError as exc:
            # Only the invoice natural-key index means "duplicate invoice".
            # Any other constraint violation is a different bug and must not be
            # disguised as one -- a misleading error costs far more debugging
            # time than an unhandled one.
            if not _is_invoice_duplicate(exc):
                raise
            raise DuplicateError(
                "an invoice with this number already exists for this vendor",
                details={"invoice_number": invoice.invoice_number, "vendor_id": invoice.vendor_id},
            ) from exc

    async def find_by_content_hash(self, tenant_id: str, content_hash: str) -> Invoice | None:
        if not content_hash:
            return None
        row = (await self._s.execute(select(orm.InvoiceRow).where(and_(
            orm.InvoiceRow.tenant_id == tenant_id, orm.InvoiceRow.content_hash == content_hash
        )))).scalars().first()
        return m.invoice_to_domain(row) if row else None

    async def priors_for_duplicate_check(self, tenant_id: str, vendor_id: str | None,
                                         exclude_id: str, *, limit: int = 200) -> list:
        """Lightweight projections used by the duplicate / anomaly engine."""
        from ledgermind.domain.risk.engine import PriorInvoice

        query = select(
            orm.InvoiceRow.id, orm.InvoiceRow.invoice_number, orm.InvoiceRow.vendor_id,
            orm.InvoiceRow.total_minor, orm.InvoiceRow.currency, orm.InvoiceRow.invoice_date,
            orm.InvoiceRow.po_number, orm.InvoiceRow.status,
        ).where(and_(orm.InvoiceRow.tenant_id == tenant_id, orm.InvoiceRow.id != exclude_id))
        if vendor_id:
            query = query.where(orm.InvoiceRow.vendor_id == vendor_id)
        rows = (await self._s.execute(query.order_by(desc(orm.InvoiceRow.received_at)).limit(limit))).all()
        return [
            PriorInvoice(id=r[0], invoice_number=r[1] or "", vendor_id=r[2], amount_minor=r[3] or 0,
                         currency=r[4], invoice_date=r[5], po_number=r[6], status=r[7])
            for r in rows
        ]

    async def list(self, tenant_id: str, *, status: str | None = None, vendor_id: str | None = None,
                   search: str | None = None, overdue_before: date | None = None,
                   limit: int = 50, offset: int = 0) -> list[Invoice]:
        query = select(orm.InvoiceRow).where(orm.InvoiceRow.tenant_id == tenant_id)
        if status:
            query = query.where(orm.InvoiceRow.status == status)
        if vendor_id:
            query = query.where(orm.InvoiceRow.vendor_id == vendor_id)
        if overdue_before:
            query = query.where(and_(orm.InvoiceRow.due_date.is_not(None),
                                     orm.InvoiceRow.due_date < overdue_before))
        if search:
            like = f"%{search.lower()}%"
            query = query.where(or_(
                func.lower(orm.InvoiceRow.invoice_number).like(like),
                func.lower(orm.InvoiceRow.vendor_name_raw).like(like),
                func.lower(orm.InvoiceRow.po_number).like(like),
            ))
        rows = (await self._s.execute(
            query.order_by(desc(orm.InvoiceRow.received_at)).limit(limit).offset(offset)
        )).scalars().all()
        return [m.invoice_to_domain(r) for r in rows]

    async def count_by_status(self, tenant_id: str) -> dict[str, int]:
        rows = await self._s.execute(
            select(orm.InvoiceRow.status, func.count())
            .where(orm.InvoiceRow.tenant_id == tenant_id).group_by(orm.InvoiceRow.status)
        )
        return {status: count for status, count in rows.all()}

    async def totals_by_status(self, tenant_id: str) -> dict[str, int]:
        rows = await self._s.execute(
            select(orm.InvoiceRow.status, func.coalesce(func.sum(orm.InvoiceRow.total_minor), 0))
            .where(orm.InvoiceRow.tenant_id == tenant_id).group_by(orm.InvoiceRow.status)
        )
        return {status: int(total or 0) for status, total in rows.all()}

    async def upcoming_due(self, tenant_id: str, *, through: date, limit: int = 500) -> list[tuple[date, int]]:
        """(due_date, amount_minor) for approved/scheduled invoices -- cash forecast input."""
        rows = (await self._s.execute(
            select(orm.InvoiceRow.due_date, orm.InvoiceRow.total_minor).where(and_(
                orm.InvoiceRow.tenant_id == tenant_id,
                orm.InvoiceRow.due_date.is_not(None),
                orm.InvoiceRow.due_date <= through,
                orm.InvoiceRow.status.in_([InvoiceStatus.APPROVED.value, InvoiceStatus.SCHEDULED.value,
                                           InvoiceStatus.PENDING_APPROVAL.value]),
            )).limit(limit)
        )).all()
        return [(r[0], int(r[1] or 0)) for r in rows]

    async def spend_by_gl(self, tenant_id: str, *, limit: int = 20) -> list[tuple[str, int]]:
        rows = (await self._s.execute(
            select(orm.InvoiceLineRow.gl_code, func.coalesce(func.sum(orm.InvoiceLineRow.amount_minor), 0))
            .join(orm.InvoiceRow, orm.InvoiceRow.id == orm.InvoiceLineRow.invoice_id)
            .where(orm.InvoiceRow.tenant_id == tenant_id)
            .group_by(orm.InvoiceLineRow.gl_code)
            .order_by(desc(func.sum(orm.InvoiceLineRow.amount_minor))).limit(limit)
        )).all()
        return [(r[0] or "unassigned", int(r[1] or 0)) for r in rows]


# --------------------------------------------------------------------------- #
class ApprovalRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create(self, approval: ApprovalRequest) -> None:
        row = orm.ApprovalRow(id=approval.id, created_at=approval.created_at)
        m.approval_apply(row, approval)
        self._s.add(row)
        await self._s.flush()

    async def get(self, approval_id: str, tenant_id: str) -> ApprovalRequest | None:
        row = await self._s.get(orm.ApprovalRow, approval_id)
        if row is None or row.tenant_id != tenant_id:
            return None
        return m.approval_to_domain(row)

    async def require(self, approval_id: str, tenant_id: str) -> ApprovalRequest:
        approval = await self.get(approval_id, tenant_id)
        if approval is None:
            raise NotFoundError("approval request not found")
        return approval

    async def save(self, approval: ApprovalRequest, *, expected_version: int | None = None) -> None:
        row = await self._s.get(orm.ApprovalRow, approval.id)
        if row is None:
            raise NotFoundError("approval request not found")
        if expected_version is not None and row.version != expected_version:
            raise OptimisticConcurrencyError("approval was decided concurrently",
                                             details={"approval_id": approval.id,
                                                       "expected": expected_version,
                                                       "actual": row.version})
        m.approval_apply(row, approval)
        if expected_version is not None:
            # See InvoiceRepository.save: the version is advanced here so the
            # guard holds even if the caller mutated the aggregate directly.
            row.version = expected_version + 1
            approval.version = row.version
        await self._s.flush()

    async def pending_for_invoice(self, invoice_id: str, tenant_id: str) -> ApprovalRequest | None:
        row = (await self._s.execute(select(orm.ApprovalRow).where(and_(
            orm.ApprovalRow.invoice_id == invoice_id, orm.ApprovalRow.tenant_id == tenant_id,
            orm.ApprovalRow.status.in_([ApprovalStatus.PENDING.value, ApprovalStatus.ESCALATED.value]),
        )))).scalars().first()
        return m.approval_to_domain(row) if row else None

    async def list(self, tenant_id: str, *, status: str | None = "pending",
                   assigned_to: str | None = None, limit: int = 100) -> list[ApprovalRequest]:
        query = select(orm.ApprovalRow).where(orm.ApprovalRow.tenant_id == tenant_id)
        if status:
            query = query.where(orm.ApprovalRow.status == status)
        if assigned_to:
            query = query.where(orm.ApprovalRow.assigned_to == assigned_to)
        rows = (await self._s.execute(
            query.order_by(desc(orm.ApprovalRow.created_at)).limit(limit)
        )).scalars().all()
        return [m.approval_to_domain(r) for r in rows]


# --------------------------------------------------------------------------- #
class PaymentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create(self, payment: Payment) -> Payment | None:
        """Insert a payment; returns None if the idempotency key already exists.

        That unique constraint is the last line of defence against paying the
        same invoice twice when a request is retried.
        """
        row = orm.PaymentRow(id=payment.id, created_at=payment.created_at)
        m.payment_apply(row, payment)
        self._s.add(row)
        try:
            await self._s.flush()
        except IntegrityError:
            await self._s.rollback()
            return None
        return payment

    async def get(self, payment_id: str, tenant_id: str) -> Payment | None:
        row = await self._s.get(orm.PaymentRow, payment_id)
        if row is None or row.tenant_id != tenant_id:
            return None
        return m.payment_to_domain(row)

    async def save(self, payment: Payment) -> None:
        row = await self._s.get(orm.PaymentRow, payment.id)
        if row is None:
            raise NotFoundError("payment not found")
        m.payment_apply(row, payment)
        await self._s.flush()

    async def for_invoice(self, invoice_id: str, tenant_id: str) -> list[Payment]:
        rows = (await self._s.execute(select(orm.PaymentRow).where(and_(
            orm.PaymentRow.invoice_id == invoice_id, orm.PaymentRow.tenant_id == tenant_id
        )))).scalars().all()
        return [m.payment_to_domain(r) for r in rows]

    async def list(self, tenant_id: str, *, status: str | None = None, limit: int = 100) -> list[Payment]:
        query = select(orm.PaymentRow).where(orm.PaymentRow.tenant_id == tenant_id)
        if status:
            query = query.where(orm.PaymentRow.status == status)
        rows = (await self._s.execute(
            query.order_by(desc(orm.PaymentRow.created_at)).limit(limit)
        )).scalars().all()
        return [m.payment_to_domain(r) for r in rows]

    async def scheduled_total(self, tenant_id: str) -> int:
        return int((await self._s.execute(
            select(func.coalesce(func.sum(orm.PaymentRow.amount_minor), 0)).where(and_(
                orm.PaymentRow.tenant_id == tenant_id,
                orm.PaymentRow.status.in_([PaymentStatus.SCHEDULED.value, PaymentStatus.SUBMITTED.value]),
            ))
        )).scalar_one() or 0)


# --------------------------------------------------------------------------- #
class PolicyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, tenant_id: str) -> SpendPolicy | None:
        row = await self._s.get(orm.PolicyRow, tenant_id)
        return m.policy_to_domain(row) if row else None

    async def upsert(self, policy: SpendPolicy) -> None:
        row = await self._s.get(orm.PolicyRow, policy.tenant_id)
        if row is None:
            row = orm.PolicyRow(tenant_id=policy.tenant_id)
            m.policy_apply(row, policy)
            self._s.add(row)
        else:
            m.policy_apply(row, policy)
            row.version += 1
        await self._s.flush()


# --------------------------------------------------------------------------- #
class AuditRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def record(self, *, tenant_id: str, actor_id: str, actor_kind: str, action: str,
                     resource_type: str, resource_id: str, summary: str = "",
                     detail: dict | None = None) -> None:
        ctx = current_context()
        self._s.add(orm.AuditEventRow(
            id=new_id("aud"), tenant_id=tenant_id, actor_id=actor_id, actor_kind=actor_kind,
            action=action, resource_type=resource_type, resource_id=resource_id,
            correlation_id=ctx.correlation_id, summary=summary[:2000], detail=scrub(detail or {}),
        ))
        await self._s.flush()

    async def list(self, tenant_id: str, *, action: str | None = None, resource_id: str | None = None,
                   limit: int = 100, offset: int = 0) -> list[dict]:
        query = select(orm.AuditEventRow).where(orm.AuditEventRow.tenant_id == tenant_id)
        if action:
            query = query.where(orm.AuditEventRow.action == action)
        if resource_id:
            query = query.where(orm.AuditEventRow.resource_id == resource_id)
        rows = (await self._s.execute(
            query.order_by(desc(orm.AuditEventRow.created_at)).limit(limit).offset(offset)
        )).scalars().all()
        return [{
            "id": r.id, "actor_id": r.actor_id, "actor_kind": r.actor_kind, "action": r.action,
            "resource_type": r.resource_type, "resource_id": r.resource_id,
            "correlation_id": r.correlation_id, "summary": r.summary, "detail": r.detail,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        } for r in rows]


# --------------------------------------------------------------------------- #
class IdempotencyRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def claim(self, key: str, tenant_id: str, resource_id: str) -> bool:
        """Insert-or-fail; True means this caller won the race for the key."""
        try:
            async with self._s.begin_nested():
                self._s.add(orm.IdempotencyRow(key=f"{tenant_id}:{key}", tenant_id=tenant_id,
                                               resource_id=resource_id))
                await self._s.flush()
        except IntegrityError:
            return False
        return True

    async def resolve(self, key: str, tenant_id: str) -> str | None:
        row = await self._s.get(orm.IdempotencyRow, f"{tenant_id}:{key}")
        return row.resource_id if row else None


class InboundEventRepository:
    """Dedup log so a replayed provider webhook is processed exactly once."""

    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def claim(self, tenant_id: str, source: str, external_id: str) -> bool:
        try:
            async with self._s.begin_nested():
                self._s.add(orm.InboundEventRow(id=new_id("inev"), tenant_id=tenant_id,
                                                source=source, external_id=external_id))
                await self._s.flush()
        except IntegrityError:
            return False
        return True

    async def resolve(self, tenant_id: str, source: str, external_id: str) -> str | None:
        row = (await self._s.execute(select(orm.InboundEventRow).where(and_(
            orm.InboundEventRow.tenant_id == tenant_id, orm.InboundEventRow.source == source,
            orm.InboundEventRow.external_id == external_id,
        )))).scalars().first()
        return row.result_resource_id if row else None

    async def attach_result(self, tenant_id: str, source: str, external_id: str, resource_id: str) -> None:
        row = (await self._s.execute(select(orm.InboundEventRow).where(and_(
            orm.InboundEventRow.tenant_id == tenant_id, orm.InboundEventRow.source == source,
            orm.InboundEventRow.external_id == external_id,
        )))).scalars().first()
        if row is not None:
            row.result_resource_id = resource_id
            await self._s.flush()

"""ORM schema.

Persistence models kept separate from the domain aggregates; repositories
translate between them. Design notes that matter for an AP system:

* **Money is stored as integer minor units plus a currency column**, never a
  float, matching ``core.money.Money`` exactly.
* **Invoice and PO lines are real tables**, not JSON blobs, because spend
  analytics, GL reporting and open-PO queries all need to filter and aggregate
  by line.
* **Multi-tenancy** is a ``tenant_id`` on every tenant-scoped table with a
  composite index leading on it, so the common query shape is index-covered and
  a missing tenant filter is a visibly wrong query.
* **Natural-key uniqueness** is enforced in the database, not just in code:
  ``(tenant_id, vendor_id, invoice_number)`` is unique, which makes duplicate
  invoice entry impossible at the storage layer even under a race.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ledgermind.infrastructure.db.base import Base


def _now() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------- #
# Identity & tenancy
# --------------------------------------------------------------------------- #
class TenantRow(Base):
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(60), unique=True)
    base_currency: Mapped[str] = mapped_column(String(3), default="USD")
    auto_approve_ceiling_minor: Mapped[int] = mapped_column(BigInteger, default=100_000)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class UserRow(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("tenant_id", "email", name="uq_user_tenant_email"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), ForeignKey("tenants.id"), index=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    password_hash: Mapped[str] = mapped_column(String(200))
    display_name: Mapped[str] = mapped_column(String(200), default="")
    role: Mapped[str] = mapped_column(String(30), default="viewer")
    approval_limit_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    password_changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    token_version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ApiKeyRow(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), ForeignKey("tenants.id"), index=True)
    created_by: Mapped[str] = mapped_column(String(40))
    name: Mapped[str] = mapped_column(String(120))
    prefix: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    secret_hash: Mapped[str] = mapped_column(String(128), index=True)
    role: Mapped[str] = mapped_column(String(30), default="viewer")
    granted_scopes: Mapped[list] = mapped_column(default=list)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


# --------------------------------------------------------------------------- #
# Vendors
# --------------------------------------------------------------------------- #
class VendorRow(Base):
    __tablename__ = "vendors"
    __table_args__ = (
        Index("ix_vendors_tenant_status", "tenant_id", "status"),
        Index("ix_vendors_tenant_norm", "tenant_id", "normalized_name"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(300))
    normalized_name: Mapped[str] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    risk: Mapped[str] = mapped_column(String(10), default="low")
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    tax_id_last4: Mapped[str | None] = mapped_column(String(8), nullable=True)
    default_currency: Mapped[str] = mapped_column(String(3), default="USD")
    default_gl_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    payment_terms_days: Mapped[int] = mapped_column(Integer, default=30)
    early_pay_discount_pct: Mapped[float] = mapped_column(Float, default=0.0)
    early_pay_discount_days: Mapped[int] = mapped_column(Integer, default=0)
    # Non-secret bank descriptor; the account/routing ciphertext is separate.
    bank_last4: Mapped[str | None] = mapped_column(String(8), nullable=True)
    bank_fingerprint: Mapped[str | None] = mapped_column(String(80), nullable=True)
    bank_currency: Mapped[str] = mapped_column(String(3), default="USD")
    bank_country: Mapped[str] = mapped_column(String(2), default="US")
    bank_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    encrypted_bank_details: Mapped[str | None] = mapped_column(Text, nullable=True)
    bank_change_history: Mapped[list] = mapped_column(default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    version: Mapped[int] = mapped_column(Integer, default=1)


# --------------------------------------------------------------------------- #
# Procurement
# --------------------------------------------------------------------------- #
class PurchaseOrderRow(Base):
    __tablename__ = "purchase_orders"
    __table_args__ = (
        UniqueConstraint("tenant_id", "po_number", name="uq_po_tenant_number"),
        Index("ix_po_tenant_vendor", "tenant_id", "vendor_id"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), ForeignKey("tenants.id"), index=True)
    po_number: Mapped[str] = mapped_column(String(60), index=True)
    vendor_id: Mapped[str] = mapped_column(String(40), ForeignKey("vendors.id"), index=True)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    status: Mapped[str] = mapped_column(String(30), default="open")
    requires_receipt: Mapped[bool] = mapped_column(Boolean, default=True)
    buyer_id: Mapped[str | None] = mapped_column(String(40), nullable=True)
    ordered_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    version: Mapped[int] = mapped_column(Integer, default=1)

    lines: Mapped[list["PurchaseOrderLineRow"]] = relationship(
        back_populates="purchase_order", cascade="all, delete-orphan", lazy="selectin",
        order_by="PurchaseOrderLineRow.line_no",
    )


class PurchaseOrderLineRow(Base):
    __tablename__ = "po_lines"
    __table_args__ = (UniqueConstraint("po_id", "line_no", name="uq_po_line"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    po_id: Mapped[str] = mapped_column(String(40), ForeignKey("purchase_orders.id", ondelete="CASCADE"), index=True)
    line_no: Mapped[int] = mapped_column(Integer)
    description: Mapped[str] = mapped_column(String(500))
    sku: Mapped[str | None] = mapped_column(String(80), nullable=True)
    quantity: Mapped[float] = mapped_column(Float)
    unit_price_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    gl_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    billed_quantity: Mapped[float] = mapped_column(Float, default=0.0)
    received_quantity: Mapped[float] = mapped_column(Float, default=0.0)

    purchase_order: Mapped[PurchaseOrderRow] = relationship(back_populates="lines")


class GoodsReceiptRow(Base):
    __tablename__ = "goods_receipts"
    __table_args__ = (Index("ix_receipt_tenant_po", "tenant_id", "po_id"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), ForeignKey("tenants.id"), index=True)
    receipt_number: Mapped[str] = mapped_column(String(60))
    po_id: Mapped[str] = mapped_column(String(40), ForeignKey("purchase_orders.id"), index=True)
    lines: Mapped[list] = mapped_column(default=list)  # [{po_line_no, quantity_received, received_date}]
    received_by: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


# --------------------------------------------------------------------------- #
# Invoices
# --------------------------------------------------------------------------- #
class InvoiceRow(Base):
    __tablename__ = "invoices"
    __table_args__ = (
        # Database-level duplicate prevention: a vendor cannot have two *live*
        # invoices with the same number, even under a concurrent race.
        #
        # Deliberately a PARTIAL unique index excluding rejected/void rows: a
        # duplicate submission must still be *recorded* (so the attempt is
        # auditable and visible in the UI) without being able to collide with
        # the original. Uniqueness is a property of payable invoices, not of
        # every row that was ever received.
        Index(
            "uq_invoice_vendor_number_live",
            "tenant_id", "vendor_id", "invoice_number",
            unique=True,
            sqlite_where=text("status NOT IN ('rejected','void')"),
            postgresql_where=text("status NOT IN ('rejected','void')"),
        ),
        Index("ix_invoices_tenant_status", "tenant_id", "status"),
        Index("ix_invoices_tenant_due", "tenant_id", "due_date"),
        Index("ix_invoices_tenant_vendor", "tenant_id", "vendor_id"),
        Index("ix_invoices_content_hash", "tenant_id", "content_hash"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), ForeignKey("tenants.id"), index=True)
    status: Mapped[str] = mapped_column(String(30), default="received")
    vendor_id: Mapped[str | None] = mapped_column(String(40), ForeignKey("vendors.id"), nullable=True, index=True)
    vendor_name_raw: Mapped[str] = mapped_column(String(300), default="")
    invoice_number: Mapped[str] = mapped_column(String(80), default="")
    po_number: Mapped[str | None] = mapped_column(String(60), nullable=True, index=True)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    subtotal_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    tax_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    invoice_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    gl_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    source: Mapped[str] = mapped_column(String(20), default="manual")
    source_reference: Mapped[str | None] = mapped_column(String(200), nullable=True)
    document_text: Mapped[str] = mapped_column(Text, default="")
    # Covered by the composite ix_invoices_content_hash below; a second
    # single-column index would be redundant (and collide on name).
    content_hash: Mapped[str] = mapped_column(String(64), default="")
    extraction: Mapped[dict | None] = mapped_column(nullable=True)
    match_summary: Mapped[dict] = mapped_column(default=dict)
    risk_flags: Mapped[list] = mapped_column(default=list)
    policy_decision: Mapped[dict] = mapped_column(default=dict)
    decision_reason: Mapped[str] = mapped_column(Text, default="")
    created_by: Mapped[str | None] = mapped_column(String(40), nullable=True)
    coded_by: Mapped[str | None] = mapped_column(String(40), nullable=True)
    approved_by: Mapped[list] = mapped_column(default=list)
    rejected_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)

    lines: Mapped[list["InvoiceLineRow"]] = relationship(
        back_populates="invoice", cascade="all, delete-orphan", lazy="selectin",
        order_by="InvoiceLineRow.line_no",
    )


class InvoiceLineRow(Base):
    __tablename__ = "invoice_lines"
    __table_args__ = (
        UniqueConstraint("invoice_id", "line_no", name="uq_invoice_line"),
        Index("ix_invoice_lines_gl", "gl_code"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    invoice_id: Mapped[str] = mapped_column(String(40), ForeignKey("invoices.id", ondelete="CASCADE"), index=True)
    line_no: Mapped[int] = mapped_column(Integer)
    description: Mapped[str] = mapped_column(String(500))
    quantity: Mapped[float] = mapped_column(Float)
    unit_price_minor: Mapped[int] = mapped_column(BigInteger)
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    tax_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    gl_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    po_line_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sku: Mapped[str | None] = mapped_column(String(80), nullable=True)

    invoice: Mapped[InvoiceRow] = relationship(back_populates="lines")


# --------------------------------------------------------------------------- #
# Approvals & payments
# --------------------------------------------------------------------------- #
class ApprovalRow(Base):
    __tablename__ = "approvals"
    __table_args__ = (Index("ix_approvals_tenant_status", "tenant_id", "status"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), ForeignKey("tenants.id"), index=True)
    invoice_id: Mapped[str] = mapped_column(String(40), ForeignKey("invoices.id"), index=True)
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    required_role: Mapped[str] = mapped_column(String(30))
    reason: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="pending")
    forbidden_approver_ids: Mapped[list] = mapped_column(default=list)
    actions: Mapped[list] = mapped_column(default=list)
    assigned_to: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    decided_by: Mapped[str | None] = mapped_column(String(40), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    version: Mapped[int] = mapped_column(Integer, default=1)


class PaymentRow(Base):
    __tablename__ = "payments"
    __table_args__ = (
        # One payment per invoice per idempotency key: the storage-level guard
        # against double payment on a retried request.
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_payment_idempotency"),
        Index("ix_payments_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), ForeignKey("tenants.id"), index=True)
    invoice_id: Mapped[str] = mapped_column(String(40), ForeignKey("invoices.id"), index=True)
    vendor_id: Mapped[str] = mapped_column(String(40), ForeignKey("vendors.id"), index=True)
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    method: Mapped[str] = mapped_column(String(20), default="ach")
    status: Mapped[str] = mapped_column(String(20), default="scheduled")
    scheduled_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    discount_captured_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    run_id: Mapped[str | None] = mapped_column(String(40), nullable=True, index=True)
    external_reference: Mapped[str | None] = mapped_column(String(120), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(120), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)


class PaymentRunRow(Base):
    __tablename__ = "payment_runs"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), ForeignKey("tenants.id"), index=True)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    method: Mapped[str] = mapped_column(String(20), default="ach")
    status: Mapped[str] = mapped_column(String(20), default="draft")
    scheduled_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(40), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    version: Mapped[int] = mapped_column(Integer, default=1)


# --------------------------------------------------------------------------- #
# Policy, jobs, audit, integrations
# --------------------------------------------------------------------------- #
class PolicyRow(Base):
    __tablename__ = "policies"

    tenant_id: Mapped[str] = mapped_column(String(40), ForeignKey("tenants.id"), primary_key=True)
    currency: Mapped[str] = mapped_column(String(3), default="USD")
    approval_tiers: Mapped[list] = mapped_column(default=list)
    require_po_at_or_above_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    blocked_gl_codes: Mapped[list] = mapped_column(default=list)
    require_approved_vendor: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_approve_ceiling_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    allow_straight_through: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    version: Mapped[int] = mapped_column(Integer, default=1)


class JobRow(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        # The worker's hot path: next runnable job, highest priority first.
        Index("ix_jobs_claim", "status", "available_at", "priority"),
        Index("ix_jobs_subject", "subject_id"),
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_job_idempotency"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), index=True)
    job_type: Mapped[str] = mapped_column(String(40))
    subject_id: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    priority: Mapped[int] = mapped_column(Integer, default=100)
    lease_owner: Mapped[str | None] = mapped_column(String(60), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(60), nullable=True)
    payload: Mapped[dict] = mapped_column(default=dict)
    idempotency_key: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class AuditEventRow(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_tenant_created", "tenant_id", "created_at"),
        Index("ix_audit_resource", "resource_type", "resource_id"),
    )

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), index=True)
    actor_id: Mapped[str] = mapped_column(String(60))
    actor_kind: Mapped[str] = mapped_column(String(20))
    action: Mapped[str] = mapped_column(String(80), index=True)
    resource_type: Mapped[str] = mapped_column(String(40))
    resource_id: Mapped[str] = mapped_column(String(40))
    correlation_id: Mapped[str] = mapped_column(String(60), index=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    detail: Mapped[dict] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class IntegrationRow(Base):
    __tablename__ = "integrations"
    __table_args__ = (UniqueConstraint("tenant_id", "kind", name="uq_integration_tenant_kind"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), ForeignKey("tenants.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))  # slack | email_intake | accounting | webhook
    status: Mapped[str] = mapped_column(String(20), default="disconnected")
    config: Mapped[dict] = mapped_column(default=dict)
    encrypted_credentials: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_sync_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class WebhookDeliveryRow(Base):
    __tablename__ = "webhook_deliveries"
    __table_args__ = (Index("ix_webhook_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), index=True)
    event_type: Mapped[str] = mapped_column(String(60))
    target_url: Mapped[str] = mapped_column(String(2048))
    payload: Mapped[dict] = mapped_column(default=dict)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    response_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class InboundEventRow(Base):
    """Dedup log for inbound webhooks -- the same provider event is processed once."""

    __tablename__ = "inbound_events"
    __table_args__ = (UniqueConstraint("tenant_id", "source", "external_id", name="uq_inbound_event"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), index=True)
    source: Mapped[str] = mapped_column(String(40))
    external_id: Mapped[str] = mapped_column(String(200))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    result_resource_id: Mapped[str | None] = mapped_column(String(40), nullable=True)


class AgentRunRow(Base):
    """Every NL-copilot invocation: what was asked, what it did, what it cost."""

    __tablename__ = "agent_runs"
    __table_args__ = (Index("ix_agent_tenant_created", "tenant_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), index=True)
    actor_id: Mapped[str] = mapped_column(String(40))
    prompt: Mapped[str] = mapped_column(Text)
    intent: Mapped[str | None] = mapped_column(String(60), nullable=True)
    tool_calls: Mapped[list] = mapped_column(default=list)
    outcome: Mapped[str] = mapped_column(String(30), default="completed")
    response: Mapped[str] = mapped_column(Text, default="")
    requires_approval: Mapped[bool] = mapped_column(Boolean, default=False)
    cost_micros: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class IdempotencyRow(Base):
    __tablename__ = "idempotency_keys"

    key: Mapped[str] = mapped_column(String(140), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(40), index=True)
    resource_id: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

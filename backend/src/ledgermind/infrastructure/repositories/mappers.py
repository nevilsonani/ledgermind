"""Pure translation between ORM rows and domain aggregates.

Free functions, so they are trivially unit-testable and neither side gains a
dependency on the other. Money crosses the boundary as (minor, currency) pairs
and is reassembled into :class:`Money` on the domain side -- the integer never
becomes a float in transit.
"""

from __future__ import annotations

from datetime import UTC, datetime

from ledgermind.core.ids import new_id
from ledgermind.core.money import Money
from ledgermind.domain.approvals.models import (
    ApprovalAction,
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStatus,
)
from ledgermind.domain.identity.models import ApiKey, Role, Scope, Tenant, User
from ledgermind.domain.invoices.models import (
    ExtractionField,
    ExtractionResult,
    Invoice,
    InvoiceLine,
    InvoiceStatus,
)
from ledgermind.domain.payments.models import Payment, PaymentMethod, PaymentStatus
from ledgermind.domain.policy.models import ApprovalTier, SpendPolicy
from ledgermind.domain.procurement.models import (
    GoodsReceipt,
    GoodsReceiptLine,
    PurchaseOrder,
    PurchaseOrderLine,
    PurchaseOrderStatus,
)
from ledgermind.domain.vendors.models import (
    BankAccountRef,
    BankChangeEvent,
    Vendor,
    VendorRisk,
    VendorStatus,
)
from ledgermind.domain.workflow.models import Job, JobStatus, JobType
from ledgermind.infrastructure.db import orm


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _money(minor: int | None, currency: str) -> Money | None:
    return Money(minor, currency) if minor is not None else None


# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #
def tenant_to_domain(row: orm.TenantRow) -> Tenant:
    return Tenant(id=row.id, name=row.name, slug=row.slug, base_currency=row.base_currency,
                  is_active=row.is_active, auto_approve_ceiling_minor=row.auto_approve_ceiling_minor,
                  created_at=_aware(row.created_at))


def user_to_domain(row: orm.UserRow) -> User:
    return User(id=row.id, tenant_id=row.tenant_id, email=row.email, password_hash=row.password_hash,
                display_name=row.display_name, role=Role(row.role),
                approval_limit_minor=row.approval_limit_minor, is_active=row.is_active,
                failed_logins=row.failed_logins, locked_until=_aware(row.locked_until),
                last_login_at=_aware(row.last_login_at), password_changed_at=_aware(row.password_changed_at),
                token_version=row.token_version, created_at=_aware(row.created_at))


def user_apply(row: orm.UserRow, user: User) -> None:
    row.email = user.email
    row.password_hash = user.password_hash
    row.display_name = user.display_name
    row.role = user.role.value
    row.approval_limit_minor = user.approval_limit_minor
    row.is_active = user.is_active
    row.failed_logins = user.failed_logins
    row.locked_until = user.locked_until
    row.last_login_at = user.last_login_at
    row.password_changed_at = user.password_changed_at
    row.token_version = user.token_version


def _valid_scope(value: str) -> bool:
    try:
        Scope(value)
        return True
    except ValueError:
        return False


def apikey_to_domain(row: orm.ApiKeyRow) -> ApiKey:
    return ApiKey(id=row.id, tenant_id=row.tenant_id, created_by=row.created_by, name=row.name,
                  prefix=row.prefix, secret_hash=row.secret_hash, role=Role(row.role),
                  granted_scopes=frozenset(Scope(s) for s in (row.granted_scopes or []) if _valid_scope(s)),
                  expires_at=_aware(row.expires_at), last_used_at=_aware(row.last_used_at),
                  revoked_at=_aware(row.revoked_at), created_at=_aware(row.created_at))


# --------------------------------------------------------------------------- #
# Vendors
# --------------------------------------------------------------------------- #
def vendor_to_domain(row: orm.VendorRow) -> Vendor:
    bank = None
    if row.bank_fingerprint:
        bank = BankAccountRef(last4=row.bank_last4 or "", fingerprint=row.bank_fingerprint,
                              currency=row.bank_currency, country=row.bank_country,
                              updated_at=_aware(row.bank_updated_at) or datetime.now(UTC))
    history = [
        BankChangeEvent(at=datetime.fromisoformat(e["at"]), old_last4=e.get("old_last4"),
                        new_last4=e["new_last4"], changed_by=e["changed_by"],
                        verified=e.get("verified", False), verified_by=e.get("verified_by"))
        for e in (row.bank_change_history or [])
    ]
    return Vendor(id=row.id, tenant_id=row.tenant_id, name=row.name, normalized_name=row.normalized_name,
                  status=VendorStatus(row.status), risk=VendorRisk(row.risk),
                  tax_id_last4=row.tax_id_last4, default_currency=row.default_currency,
                  default_gl_code=row.default_gl_code, payment_terms_days=row.payment_terms_days,
                  early_pay_discount_pct=row.early_pay_discount_pct,
                  early_pay_discount_days=row.early_pay_discount_days,
                  bank=bank, bank_change_history=history, email=row.email,
                  created_at=_aware(row.created_at), updated_at=_aware(row.updated_at), version=row.version)


def vendor_apply(row: orm.VendorRow, vendor: Vendor) -> None:
    row.tenant_id = vendor.tenant_id
    row.name = vendor.name
    row.normalized_name = vendor.normalized_name
    row.status = vendor.status.value
    row.risk = vendor.risk.value
    row.email = vendor.email
    row.tax_id_last4 = vendor.tax_id_last4
    row.default_currency = vendor.default_currency
    row.default_gl_code = vendor.default_gl_code
    row.payment_terms_days = vendor.payment_terms_days
    row.early_pay_discount_pct = vendor.early_pay_discount_pct
    row.early_pay_discount_days = vendor.early_pay_discount_days
    if vendor.bank:
        row.bank_last4 = vendor.bank.last4
        row.bank_fingerprint = vendor.bank.fingerprint
        row.bank_currency = vendor.bank.currency
        row.bank_country = vendor.bank.country
        row.bank_updated_at = vendor.bank.updated_at
    row.bank_change_history = [
        {"at": e.at.isoformat(), "old_last4": e.old_last4, "new_last4": e.new_last4,
         "changed_by": e.changed_by, "verified": e.verified, "verified_by": e.verified_by}
        for e in vendor.bank_change_history
    ]
    row.updated_at = vendor.updated_at
    row.version = vendor.version


# --------------------------------------------------------------------------- #
# Procurement
# --------------------------------------------------------------------------- #
def po_to_domain(row: orm.PurchaseOrderRow) -> PurchaseOrder:
    lines = [
        PurchaseOrderLine(line_no=line.line_no, description=line.description, sku=line.sku, quantity=line.quantity,
                          unit_price=Money(line.unit_price_minor, line.currency), gl_code=line.gl_code,
                          billed_quantity=line.billed_quantity, received_quantity=line.received_quantity)
        for line in row.lines
    ]
    return PurchaseOrder(id=row.id, tenant_id=row.tenant_id, po_number=row.po_number, vendor_id=row.vendor_id,
                         currency=row.currency, lines=lines, status=PurchaseOrderStatus(row.status),
                         requires_receipt=row.requires_receipt, buyer_id=row.buyer_id,
                         ordered_date=row.ordered_date, created_at=_aware(row.created_at), version=row.version)


def po_to_row(po: PurchaseOrder) -> orm.PurchaseOrderRow:
    row = orm.PurchaseOrderRow(
        id=po.id, tenant_id=po.tenant_id, po_number=po.po_number, vendor_id=po.vendor_id,
        currency=po.currency, status=po.status.value, requires_receipt=po.requires_receipt,
        buyer_id=po.buyer_id, ordered_date=po.ordered_date, created_at=po.created_at, version=po.version,
    )
    row.lines = [
        orm.PurchaseOrderLineRow(
            id=new_id("pol"), line_no=line.line_no, description=line.description, sku=line.sku,
            quantity=line.quantity, unit_price_minor=line.unit_price.minor, currency=line.unit_price.currency,
            gl_code=line.gl_code, billed_quantity=line.billed_quantity, received_quantity=line.received_quantity,
        )
        for line in po.lines
    ]
    return row


def receipt_to_domain(row: orm.GoodsReceiptRow) -> GoodsReceipt:
    from datetime import date as _date

    lines = [
        GoodsReceiptLine(po_line_no=line["po_line_no"], quantity_received=line["quantity_received"],
                         received_date=_date.fromisoformat(line["received_date"]))
        for line in (row.lines or [])
    ]
    return GoodsReceipt(id=row.id, tenant_id=row.tenant_id, receipt_number=row.receipt_number,
                        po_id=row.po_id, lines=lines, received_by=row.received_by,
                        created_at=_aware(row.created_at))


def receipt_to_row(receipt: GoodsReceipt) -> orm.GoodsReceiptRow:
    return orm.GoodsReceiptRow(
        id=receipt.id, tenant_id=receipt.tenant_id, receipt_number=receipt.receipt_number,
        po_id=receipt.po_id, received_by=receipt.received_by, created_at=receipt.created_at,
        lines=[{"po_line_no": line.po_line_no, "quantity_received": line.quantity_received,
                "received_date": line.received_date.isoformat()} for line in receipt.lines],
    )


# --------------------------------------------------------------------------- #
# Invoices
# --------------------------------------------------------------------------- #
def _extraction_to_dict(e: ExtractionResult | None) -> dict | None:
    if e is None:
        return None
    return {
        "fields": {k: {"value": f.value, "confidence": f.confidence, "source": f.source} for k, f in e.fields.items()},
        "overall_confidence": e.overall_confidence,
        "model": e.model,
        "needs_review_reasons": list(e.needs_review_reasons),
    }


def _extraction_from_dict(d: dict | None) -> ExtractionResult | None:
    if not d:
        return None
    return ExtractionResult(
        fields={k: ExtractionField(value=v["value"], confidence=v["confidence"], source=v.get("source", "ai"))
                for k, v in (d.get("fields") or {}).items()},
        overall_confidence=d.get("overall_confidence", 0.0),
        model=d.get("model", "unknown"),
        needs_review_reasons=tuple(d.get("needs_review_reasons", [])),
    )


def invoice_to_domain(row: orm.InvoiceRow) -> Invoice:
    lines = [
        InvoiceLine(line_no=line.line_no, description=line.description, quantity=line.quantity,
                    unit_price=Money(line.unit_price_minor, line.currency),
                    amount=Money(line.amount_minor, line.currency), gl_code=line.gl_code,
                    po_line_no=line.po_line_no, sku=line.sku,
                    tax=_money(line.tax_minor, line.currency))
        for line in row.lines
    ]
    return Invoice(
        id=row.id, tenant_id=row.tenant_id, status=InvoiceStatus(row.status), vendor_id=row.vendor_id,
        vendor_name_raw=row.vendor_name_raw, invoice_number=row.invoice_number, po_number=row.po_number,
        currency=row.currency, subtotal=_money(row.subtotal_minor, row.currency),
        tax=_money(row.tax_minor, row.currency), total=_money(row.total_minor, row.currency),
        invoice_date=row.invoice_date, due_date=row.due_date, lines=lines, gl_code=row.gl_code,
        source=row.source, source_reference=row.source_reference, document_text=row.document_text,
        content_hash=row.content_hash, extraction=_extraction_from_dict(row.extraction),
        match_summary=dict(row.match_summary or {}), risk_flags=list(row.risk_flags or []),
        decision_reason=row.decision_reason, created_by=row.created_by, coded_by=row.coded_by,
        approved_by=list(row.approved_by or []), rejected_reason=row.rejected_reason,
        received_at=_aware(row.received_at), updated_at=_aware(row.updated_at),
        paid_at=_aware(row.paid_at), version=row.version,
    )


def invoice_apply(row: orm.InvoiceRow, invoice: Invoice) -> None:
    row.tenant_id = invoice.tenant_id
    row.status = invoice.status.value
    row.vendor_id = invoice.vendor_id
    row.vendor_name_raw = invoice.vendor_name_raw
    row.invoice_number = invoice.invoice_number
    row.po_number = invoice.po_number
    row.currency = invoice.currency
    row.subtotal_minor = invoice.subtotal.minor if invoice.subtotal else None
    row.tax_minor = invoice.tax.minor if invoice.tax else None
    row.total_minor = invoice.total.minor if invoice.total else None
    row.invoice_date = invoice.invoice_date
    row.due_date = invoice.due_date
    row.gl_code = invoice.gl_code
    row.source = invoice.source
    row.source_reference = invoice.source_reference
    row.document_text = invoice.document_text
    row.content_hash = invoice.content_hash
    row.extraction = _extraction_to_dict(invoice.extraction)
    row.match_summary = dict(invoice.match_summary)
    row.risk_flags = list(invoice.risk_flags)
    row.decision_reason = invoice.decision_reason
    row.created_by = invoice.created_by
    row.coded_by = invoice.coded_by
    row.approved_by = list(invoice.approved_by)
    row.rejected_reason = invoice.rejected_reason
    row.updated_at = invoice.updated_at
    row.paid_at = invoice.paid_at
    row.version = invoice.version
    # Sync lines *in place*, keyed by line_no.
    #
    # Deliberately not clear()-then-append: SQLAlchemy orders INSERTs before
    # DELETEs within a flush, so recreating the rows violates the
    # (invoice_id, line_no) unique constraint on any re-save. Updating matched
    # rows, inserting new ones and orphaning the rest is both correct and
    # cheaper (no churn on unchanged lines).
    existing = {line_row.line_no: line_row for line_row in row.lines}
    seen: set[int] = set()
    for line in invoice.lines:
        seen.add(line.line_no)
        line_row = existing.get(line.line_no)
        if line_row is None:
            line_row = orm.InvoiceLineRow(id=new_id("invl"), line_no=line.line_no)
            row.lines.append(line_row)
        line_row.description = line.description
        line_row.quantity = line.quantity
        line_row.unit_price_minor = line.unit_price.minor
        line_row.amount_minor = line.amount.minor
        line_row.tax_minor = line.tax.minor if line.tax else None
        line_row.currency = line.amount.currency
        line_row.gl_code = line.gl_code
        line_row.po_line_no = line.po_line_no
        line_row.sku = line.sku
    for line_no, line_row in existing.items():
        if line_no not in seen:
            row.lines.remove(line_row)  # delete-orphan cascade removes it


# --------------------------------------------------------------------------- #
# Approvals / payments / policy / jobs
# --------------------------------------------------------------------------- #
def approval_to_domain(row: orm.ApprovalRow) -> ApprovalRequest:
    return ApprovalRequest(
        id=row.id, tenant_id=row.tenant_id, invoice_id=row.invoice_id,
        amount=Money(row.amount_minor, row.currency), required_role=Role(row.required_role),
        reason=row.reason, status=ApprovalStatus(row.status),
        forbidden_approver_ids=frozenset(row.forbidden_approver_ids or []),
        actions=[ApprovalAction(actor_id=a["actor_id"], decision=ApprovalDecision(a["decision"]),
                                at=datetime.fromisoformat(a["at"]), note=a.get("note", ""))
                 for a in (row.actions or [])],
        assigned_to=row.assigned_to, created_at=_aware(row.created_at),
        decided_at=_aware(row.decided_at), decided_by=row.decided_by, version=row.version,
    )


def approval_apply(row: orm.ApprovalRow, approval: ApprovalRequest) -> None:
    row.tenant_id = approval.tenant_id
    row.invoice_id = approval.invoice_id
    row.amount_minor = approval.amount.minor
    row.currency = approval.amount.currency
    row.required_role = approval.required_role.value
    row.reason = approval.reason
    row.status = approval.status.value
    row.forbidden_approver_ids = sorted(approval.forbidden_approver_ids)
    row.actions = [{"actor_id": a.actor_id, "decision": a.decision.value, "at": a.at.isoformat(), "note": a.note}
                   for a in approval.actions]
    row.assigned_to = approval.assigned_to
    row.decided_at = approval.decided_at
    row.decided_by = approval.decided_by
    row.version = approval.version


def payment_to_domain(row: orm.PaymentRow) -> Payment:
    return Payment(
        id=row.id, tenant_id=row.tenant_id, invoice_id=row.invoice_id, vendor_id=row.vendor_id,
        amount=Money(row.amount_minor, row.currency), method=PaymentMethod(row.method),
        status=PaymentStatus(row.status), scheduled_date=row.scheduled_date,
        discount_captured=_money(row.discount_captured_minor, row.currency),
        run_id=row.run_id, external_reference=row.external_reference,
        failure_reason=row.failure_reason, idempotency_key=row.idempotency_key,
        created_at=_aware(row.created_at), settled_at=_aware(row.settled_at), version=row.version,
    )


def payment_apply(row: orm.PaymentRow, payment: Payment) -> None:
    row.tenant_id = payment.tenant_id
    row.invoice_id = payment.invoice_id
    row.vendor_id = payment.vendor_id
    row.amount_minor = payment.amount.minor
    row.currency = payment.amount.currency
    row.method = payment.method.value
    row.status = payment.status.value
    row.scheduled_date = payment.scheduled_date
    row.discount_captured_minor = payment.discount_captured.minor if payment.discount_captured else None
    row.run_id = payment.run_id
    row.external_reference = payment.external_reference
    row.failure_reason = payment.failure_reason
    row.idempotency_key = payment.idempotency_key
    row.settled_at = payment.settled_at
    row.version = payment.version


def policy_to_domain(row: orm.PolicyRow) -> SpendPolicy:
    return SpendPolicy(
        tenant_id=row.tenant_id, currency=row.currency,
        approval_tiers=tuple(
            ApprovalTier(min_amount=Money(t["min_amount_minor"], row.currency), role=Role(t["role"]))
            for t in (row.approval_tiers or [])
        ),
        require_po_at_or_above=_money(row.require_po_at_or_above_minor, row.currency),
        blocked_gl_codes=frozenset(row.blocked_gl_codes or []),
        require_approved_vendor=row.require_approved_vendor,
        auto_approve_ceiling=_money(row.auto_approve_ceiling_minor, row.currency),
        allow_straight_through=row.allow_straight_through,
    )


def policy_apply(row: orm.PolicyRow, policy: SpendPolicy) -> None:
    row.currency = policy.currency
    row.approval_tiers = [{"min_amount_minor": t.min_amount.minor, "role": t.role.value}
                          for t in policy.approval_tiers]
    row.require_po_at_or_above_minor = policy.require_po_at_or_above.minor if policy.require_po_at_or_above else None
    row.blocked_gl_codes = sorted(policy.blocked_gl_codes)
    row.require_approved_vendor = policy.require_approved_vendor
    row.auto_approve_ceiling_minor = policy.auto_approve_ceiling.minor if policy.auto_approve_ceiling else None
    row.allow_straight_through = policy.allow_straight_through
    row.updated_at = datetime.now(UTC)


def job_to_domain(row: orm.JobRow) -> Job:
    return Job(
        id=row.id, tenant_id=row.tenant_id, job_type=JobType(row.job_type), subject_id=row.subject_id,
        status=JobStatus(row.status), attempts=row.attempts, max_attempts=row.max_attempts,
        priority=row.priority, lease_owner=row.lease_owner, lease_expires_at=_aware(row.lease_expires_at),
        available_at=_aware(row.available_at), last_error=row.last_error, last_error_code=row.last_error_code,
        payload=dict(row.payload or {}), idempotency_key=row.idempotency_key,
        created_at=_aware(row.created_at), updated_at=_aware(row.updated_at),
    )


def job_apply(row: orm.JobRow, job: Job) -> None:
    row.status = job.status.value
    row.attempts = job.attempts
    row.priority = job.priority
    row.lease_owner = job.lease_owner
    row.lease_expires_at = job.lease_expires_at
    row.available_at = job.available_at
    row.last_error = job.last_error
    row.last_error_code = job.last_error_code
    row.payload = dict(job.payload)
    row.updated_at = job.updated_at

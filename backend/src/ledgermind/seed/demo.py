"""Demo data: a realistic AP workspace in one command.

Creates a tenant, a team spanning the roles that matter for segregation of
duties, vendors with terms and bank details, open purchase orders with goods
receipts, and a batch of invoice documents chosen to exercise every branch of
the pipeline -- clean, over-ceiling, price-creep, duplicate, unknown-PO and
low-confidence.
"""

from __future__ import annotations

from datetime import date, timedelta

from ledgermind.application.container import Container
from ledgermind.core.config import Settings
from ledgermind.core.ids import new_id
from ledgermind.core.logging import get_logger
from ledgermind.core.money import Money
from ledgermind.domain.identity.models import Role
from ledgermind.domain.payments.models import PaymentMethod
from ledgermind.domain.procurement.models import (
    GoodsReceipt,
    GoodsReceiptLine,
    PurchaseOrder,
    PurchaseOrderLine,
)

log = get_logger(__name__)

DEMO_SLUG = "acme-ap"
OWNER_EMAIL = "controller@acme.example"
CLERK_EMAIL = "clerk@acme.example"
APPROVER_EMAIL = "approver@acme.example"
DEMO_PASSWORD = "Gl4cier-Rhythm-Vault-2026"  # dev only; printed by the seeder


def invoice_doc(*, vendor: str, number: str, po: str | None, lines: list[tuple[str, int, str, str]],
                total: str, invoice_date: str = "2026-01-14", terms: int = 30,
                include_header: bool = True) -> str:
    rows = "\n".join(f"{desc:<36}{qty:>5}      {unit:>9}    {amount:>11}" for desc, qty, unit, amount in lines)
    po_line = f"Purchase Order #: {po}\n" if po else ""
    header = f"Remit To: {vendor}\n\n" if include_header else f"{vendor}\n\n"
    return f"""{header}INVOICE

Invoice Number: {number}
Invoice Date: {invoice_date}
{po_line}Terms: Net {terms}

Bill To: Acme Corp, Accounts Payable

Description                           Qty      Unit Price        Amount
{rows}

                                            Total Due:       ${total}
"""


async def seed(settings: Settings, *, container: Container | None = None) -> dict:
    """Load the demo workspace. Idempotent: safe to run against a seeded database.

    A caller that already has a container passes it in -- tests do, so the
    seeder shares their connection pool rather than opening a second one
    against the same SQLite file and fighting it for the write lock.
    """
    owned = container is None
    container = container or Container.build(settings)
    try:
        if settings.uses_sqlite:
            await container.database.create_all()

        auth = container.auth_service
        async with container.uow_factory() as uow:
            existing = await uow.identity.get_tenant_by_slug(DEMO_SLUG)

        if existing is None:
            tenant, owner = await auth.register_tenant(
                company_name="Acme Corp", slug=DEMO_SLUG, email=OWNER_EMAIL,
                password=DEMO_PASSWORD, display_name="Dana Controller",
            )
        else:
            tenant = existing
            async with container.uow_factory() as uow:
                owner = await uow.identity.get_user_by_email(OWNER_EMAIL)

        principal = owner.to_principal()

        # A team with distinct duties: the clerk enters, the approver approves.
        async with container.uow_factory() as uow:
            team = {u.email for u in await uow.identity.list_users(tenant.id)}
        if CLERK_EMAIL not in team:
            await auth.invite_user(principal, email=CLERK_EMAIL, password=DEMO_PASSWORD,
                                   role=Role.AP_CLERK, display_name="Sam Clerk")
        if APPROVER_EMAIL not in team:
            await auth.invite_user(principal, email=APPROVER_EMAIL, password=DEMO_PASSWORD,
                                   role=Role.AP_MANAGER, display_name="Alex Approver",
                                   approval_limit_minor=2_000_000)  # $20,000

        minted = await auth.create_api_key(principal, name="demo-key", role=Role.AP_MANAGER)

        # ---- vendors ---------------------------------------------------- #
        async with container.uow_factory() as uow:
            have = {v.normalized_name for v in await uow.vendors.list(tenant.id, limit=100)}

        vendors: dict[str, str] = {}
        specs = [
            ("Northwind Industrial Supply Co.", "6000", 30, 2.0, 10, "123456789012", "021000021"),
            ("Contoso Logistics Ltd", "6200", 45, 0.0, 0, "987654321098", "026009593"),
            ("Fabrikam Cloud Services", "6400", 30, 0.0, 0, "555000111222", "011401533"),
            ("Tailspin Facilities", "6600", 15, 0.0, 0, None, None),  # no bank -> not payable
        ]
        from ledgermind.domain.vendors.models import normalize_vendor_name

        for name, gl, terms, disc_pct, disc_days, acct, routing in specs:
            if normalize_vendor_name(name) in have:
                async with container.uow_factory() as uow:
                    found = await uow.vendors.find_by_normalized_name(tenant.id, normalize_vendor_name(name))
                vendors[name] = found.id
                continue
            vendor = await container.vendor_service.create(
                principal, name=name, email=f"ar@{name.split()[0].lower()}.example",
                payment_terms_days=terms, default_gl_code=gl,
                early_pay_discount_pct=disc_pct, early_pay_discount_days=disc_days,
                account_number=acct, routing_number=routing,
            )
            vendors[name] = vendor.id

        # ---- purchase orders + receipts ---------------------------------- #
        async with container.uow_factory() as uow:
            if await uow.procurement.get_po_by_number(tenant.id, "PO-88213") is None:
                po = PurchaseOrder(
                    id=new_id("po"), tenant_id=tenant.id, po_number="PO-88213",
                    vendor_id=vendors["Northwind Industrial Supply Co."], currency="USD",
                    ordered_date=date(2026, 1, 2),
                    lines=[
                        PurchaseOrderLine(1, "Stainless bolts M8 x 40mm", "NW-BOLT-M8", 500, Money.from_major("1.20")),
                        PurchaseOrderLine(2, "Hex nuts M8", "NW-NUT-M8", 500, Money.from_major("0.35")),
                    ],
                )
                await uow.procurement.create_po(po)
                await uow.procurement.add_receipt(GoodsReceipt(
                    id=new_id("gr"), tenant_id=tenant.id, receipt_number="GR-5521", po_id=po.id,
                    lines=[GoodsReceiptLine(1, 500.0, date(2026, 1, 10)),
                           GoodsReceiptLine(2, 500.0, date(2026, 1, 10))],
                ))
            if await uow.procurement.get_po_by_number(tenant.id, "PO-88900") is None:
                po2 = PurchaseOrder(
                    id=new_id("po"), tenant_id=tenant.id, po_number="PO-88900",
                    vendor_id=vendors["Contoso Logistics Ltd"], currency="USD",
                    requires_receipt=False, ordered_date=date(2026, 1, 5),
                    lines=[PurchaseOrderLine(1, "Freight services January", "CL-FRT", 1, Money.from_major("4200.00"))],
                )
                await uow.procurement.create_po(po2)

        # ---- invoices that exercise every branch -------------------------- #
        docs = [
            # clean, within ceiling, matched PO + receipt -> auto-approved
            invoice_doc(vendor="Northwind Industrial Supply Co.", number="INV-2026-00417",
                        po="PO-88213",
                        lines=[("Stainless bolts M8 x 40mm", 500, "1.20", "600.00")],
                        total="600.00"),
            # price creep: billed 1.80 vs PO 1.20 -> match exception
            invoice_doc(vendor="Northwind Industrial Supply Co.", number="INV-2026-00418",
                        po="PO-88213",
                        lines=[("Hex nuts M8", 500, "0.70", "350.00")],
                        total="350.00"),
            # two-way match (no receipt required), above ceiling -> needs approval
            invoice_doc(vendor="Contoso Logistics Ltd", number="CL-99120", po="PO-88900",
                        lines=[("Freight services January", 1, "4200.00", "4200.00")],
                        total="4200.00", terms=45),
            # no PO, above ceiling -> needs approval
            invoice_doc(vendor="Fabrikam Cloud Services", number="FAB-2026-0042", po=None,
                        lines=[("Platform subscription Q1", 1, "2750.00", "2750.00")],
                        total="2750.00"),
            # vendor with no bank details -> blocked by policy at payment time
            invoice_doc(vendor="Tailspin Facilities", number="TS-5512", po=None,
                        lines=[("Office cleaning January", 1, "480.00", "480.00")],
                        total="480.00"),
            # exact duplicate of the first -> rejected
            invoice_doc(vendor="Northwind Industrial Supply Co.", number="INV-2026-00417",
                        po="PO-88213",
                        lines=[("Stainless bolts M8 x 40mm", 500, "1.20", "600.00")],
                        total="600.00", invoice_date="2026-01-20"),
            # barely parseable -> low confidence, needs human review
            "Scanned document. Illegible. Amount possibly 1,240 maybe. Ref 99",
        ]

        created = 0
        for text in docs:
            result = await container.invoice_service.ingest(
                principal, document_text=text, source="email",
                source_reference=f"seed-{created}", process_now=True,
            )
            if result.created:
                created += 1

        async with container.uow_factory() as uow:
            counts = await uow.invoices.count_by_status(tenant.id)
            approvals = len(await uow.approvals.list(tenant.id, status="pending"))

        return {
            "tenant_id": tenant.id,
            "slug": DEMO_SLUG,
            "login": {"email": OWNER_EMAIL, "password": DEMO_PASSWORD},
            "other_users": [
                {"email": CLERK_EMAIL, "role": "ap_clerk"},
                {"email": APPROVER_EMAIL, "role": "ap_manager", "approval_limit": "$20,000"},
            ],
            "api_key": minted.secret,
            "invoices_created": created,
            "invoice_status_counts": counts,
            "pending_approvals": approvals,
            "vendors": len(vendors),
            "note": "All users share the same demo password. Use the API key via X-API-Key.",
        }
    finally:
        if owned:
            await container.aclose()

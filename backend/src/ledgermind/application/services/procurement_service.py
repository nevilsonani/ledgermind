"""Purchase orders and goods receipts.

The three-way match is only as good as the data it matches against, so this is
where the commitments and the deliveries get recorded. Two rules are enforced
here rather than left to the caller:

* a PO belongs to a known vendor, in that vendor's tenant -- a PO pointing at
  nothing would silently make every invoice against it a "no PO" exception;
* a receipt belongs to an existing PO and references real PO lines, because a
  receipt for a line nobody ordered is how over-delivery gets paid for.
"""

from __future__ import annotations

from datetime import date

from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.errors import ConflictError, NotFoundError, ValidationError
from ledgermind.core.ids import new_id
from ledgermind.core.logging import get_logger
from ledgermind.core.money import Money
from ledgermind.domain.identity.models import Principal, Scope
from ledgermind.domain.procurement.models import (
    GoodsReceipt,
    GoodsReceiptLine,
    PurchaseOrder,
    PurchaseOrderLine,
)
from ledgermind.infrastructure.db.unit_of_work import UnitOfWorkFactory

log = get_logger(__name__)


class ProcurementService:
    def __init__(self, uow_factory: UnitOfWorkFactory, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._uow = uow_factory
        self._clock = clock

    async def create_po(self, principal: Principal, *, po_number: str, vendor_id: str,
                        lines: list[dict], currency: str = "USD",
                        requires_receipt: bool = True,
                        ordered_date: date | None = None) -> PurchaseOrder:
        principal.require(Scope.PO_WRITE)
        if not lines:
            raise ValidationError("a purchase order needs at least one line")

        now = self._clock.now()
        async with self._uow() as uow:
            vendor = await uow.vendors.require(vendor_id, principal.tenant_id)
            if await uow.procurement.get_po_by_number(principal.tenant_id, po_number):
                raise ConflictError("a purchase order with that number already exists",
                                    details={"po_number": po_number})

            po = PurchaseOrder(
                id=new_id("po"), tenant_id=principal.tenant_id, po_number=po_number,
                vendor_id=vendor.id, currency=currency, requires_receipt=requires_receipt,
                buyer_id=principal.id, ordered_date=ordered_date or self._clock.today(),
                created_at=now,
                lines=[
                    PurchaseOrderLine(
                        line_no=index,
                        description=str(raw.get("description", ""))[:500],
                        sku=raw.get("sku"),
                        quantity=float(raw.get("quantity", 0) or 0),
                        unit_price=Money.from_major(str(raw.get("unit_price", "0")), currency),
                        gl_code=raw.get("gl_code") or vendor.default_gl_code,
                    )
                    for index, raw in enumerate(lines, start=1)
                ],
            )
            await uow.procurement.create_po(po)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="po.create",
                                   resource_type="purchase_order", resource_id=po.id,
                                   summary=f"PO {po_number} for {vendor.name}: {po.total}",
                                   detail={"po_number": po_number, "vendor_id": vendor.id,
                                           "total_minor": po.total.minor,
                                           "lines": len(po.lines)})
        log.info("purchase order created", extra={"po_id": po.id, "po_number": po_number})
        return po

    async def receive(self, principal: Principal, po_id: str, *, receipt_number: str,
                      lines: list[dict], received_date: date | None = None) -> GoodsReceipt:
        """Record a delivery against a purchase order.

        Receipts are what turn a two-way match into a three-way one. A line
        that is not on the PO is rejected: accepting it would let the match
        engine reconcile an invoice against goods nobody ordered.
        """
        principal.require(Scope.PO_WRITE)
        if not lines:
            raise ValidationError("a goods receipt needs at least one line")

        when = received_date or self._clock.today()
        async with self._uow() as uow:
            po = await uow.procurement.get_po(po_id, principal.tenant_id)
            if po is None:
                raise NotFoundError("purchase order not found", details={"po_id": po_id})

            known = {line.line_no for line in po.lines}
            receipt_lines: list[GoodsReceiptLine] = []
            for raw in lines:
                line_no = int(raw.get("po_line_no", 0) or 0)
                if line_no not in known:
                    raise ValidationError(
                        f"PO line {line_no} does not exist on {po.po_number}",
                        details={"po_number": po.po_number, "lines": sorted(known)})
                quantity = float(raw.get("quantity_received", 0) or 0)
                if quantity <= 0:
                    raise ValidationError("received quantity must be positive")
                receipt_lines.append(GoodsReceiptLine(po_line_no=line_no,
                                                      quantity_received=quantity,
                                                      received_date=when))

            receipt = GoodsReceipt(
                id=new_id("gr"), tenant_id=principal.tenant_id,
                receipt_number=receipt_number, po_id=po.id, lines=receipt_lines,
                received_by=principal.id, created_at=self._clock.now(),
            )
            await uow.procurement.add_receipt(receipt)
            await uow.audit.record(tenant_id=principal.tenant_id, actor_id=principal.id,
                                   actor_kind=principal.kind, action="po.receive",
                                   resource_type="goods_receipt", resource_id=receipt.id,
                                   summary=f"Receipt {receipt_number} against {po.po_number}",
                                   detail={"po_id": po.id, "lines": len(receipt_lines)})
        log.info("goods receipt recorded", extra={"receipt_id": receipt.id, "po_id": po.id})
        return receipt

    async def get(self, principal: Principal, po_id: str) -> PurchaseOrder:
        principal.require(Scope.PO_READ)
        async with self._uow() as uow:
            po = await uow.procurement.get_po(po_id, principal.tenant_id)
        if po is None:
            raise NotFoundError("purchase order not found", details={"po_id": po_id})
        return po

    async def list(self, principal: Principal, **filters) -> list[PurchaseOrder]:
        principal.require(Scope.PO_READ)
        async with self._uow() as uow:
            return await uow.procurement.list_pos(principal.tenant_id, **filters)

    async def receipts(self, principal: Principal, po_id: str) -> list[GoodsReceipt]:
        principal.require(Scope.PO_READ)
        async with self._uow() as uow:
            await self.get(principal, po_id)  # 404s before leaking an empty list
            return await uow.procurement.receipts_for_po(po_id, principal.tenant_id)

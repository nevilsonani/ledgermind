"""Purchase order and goods receipt DTOs."""

from __future__ import annotations

from datetime import date, datetime

from pydantic import Field

from ledgermind.api.schemas.common import MoneyOut, Schema
from ledgermind.domain.procurement.models import (
    GoodsReceipt,
    PurchaseOrder,
    PurchaseOrderStatus,
)

_DECIMAL = r"^\d{1,15}(\.\d{1,6})?$"


class PurchaseOrderLineIn(Schema):
    description: str = Field(min_length=1, max_length=500)
    quantity: float = Field(gt=0)
    unit_price: str = Field(pattern=_DECIMAL,
                            description="Decimal string in major units, e.g. \"1.20\".")
    sku: str | None = Field(default=None, max_length=80)
    gl_code: str | None = Field(default=None, max_length=40)


class CreatePurchaseOrderRequest(Schema):
    po_number: str = Field(min_length=1, max_length=60)
    vendor_id: str = Field(min_length=4, max_length=40)
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    requires_receipt: bool = Field(
        default=True,
        description="False for services, where there is nothing to receive -- the invoice is "
                    "then matched two-way against the PO alone.")
    ordered_date: date | None = None
    lines: list[PurchaseOrderLineIn] = Field(min_length=1, max_length=500)


class PurchaseOrderLineOut(Schema):
    line_no: int
    description: str
    sku: str | None
    quantity: float
    unit_price: MoneyOut
    amount: MoneyOut
    gl_code: str | None
    billed_quantity: float
    received_quantity: float
    open_quantity: float = Field(description="Ordered minus billed; what is still claimable.")


class PurchaseOrderOut(Schema):
    id: str
    tenant_id: str
    po_number: str
    vendor_id: str
    currency: str
    status: PurchaseOrderStatus
    requires_receipt: bool
    total: MoneyOut
    buyer_id: str | None
    ordered_date: date | None
    created_at: datetime
    version: int
    lines: list[PurchaseOrderLineOut]

    @classmethod
    def of(cls, po: PurchaseOrder) -> PurchaseOrderOut:
        return cls(
            id=po.id, tenant_id=po.tenant_id, po_number=po.po_number, vendor_id=po.vendor_id,
            currency=po.currency, status=po.status, requires_receipt=po.requires_receipt,
            total=MoneyOut.of(po.total), buyer_id=po.buyer_id, ordered_date=po.ordered_date,
            created_at=po.created_at, version=po.version,
            lines=[
                PurchaseOrderLineOut(
                    line_no=line.line_no, description=line.description, sku=line.sku,
                    quantity=line.quantity, unit_price=MoneyOut.of(line.unit_price),
                    amount=MoneyOut.of(line.amount), gl_code=line.gl_code,
                    billed_quantity=line.billed_quantity,
                    received_quantity=line.received_quantity,
                    open_quantity=line.open_quantity(),
                )
                for line in po.lines
            ],
        )


class ReceiptLineIn(Schema):
    po_line_no: int = Field(ge=1)
    quantity_received: float = Field(gt=0)


class CreateReceiptRequest(Schema):
    receipt_number: str = Field(min_length=1, max_length=60)
    received_date: date | None = None
    lines: list[ReceiptLineIn] = Field(min_length=1, max_length=500)


class ReceiptLineOut(Schema):
    po_line_no: int
    quantity_received: float
    received_date: date


class GoodsReceiptOut(Schema):
    id: str
    tenant_id: str
    receipt_number: str
    po_id: str
    received_by: str | None
    created_at: datetime
    lines: list[ReceiptLineOut]

    @classmethod
    def of(cls, receipt: GoodsReceipt) -> GoodsReceiptOut:
        return cls(
            id=receipt.id, tenant_id=receipt.tenant_id, receipt_number=receipt.receipt_number,
            po_id=receipt.po_id, received_by=receipt.received_by, created_at=receipt.created_at,
            lines=[ReceiptLineOut(po_line_no=line.po_line_no,
                                  quantity_received=line.quantity_received,
                                  received_date=line.received_date)
                   for line in receipt.lines],
        )

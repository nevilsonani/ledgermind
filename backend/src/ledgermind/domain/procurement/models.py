"""Purchase orders and goods receipts -- the other two legs of the three-way match.

A three-way match compares the **invoice** against what was **ordered** (the PO)
and what was **received** (the goods receipt). Modelling POs and receipts with
per-line quantities and amounts is what lets the match engine catch
over-billing, short shipments, and price creep -- the errors a human eyeballing a
PDF misses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from enum import StrEnum

from ledgermind.core.errors import ValidationError
from ledgermind.core.money import Money, money_sum


class PurchaseOrderStatus(StrEnum):
    OPEN = "open"
    PARTIALLY_RECEIVED = "partially_received"
    RECEIVED = "received"
    CLOSED = "closed"
    CANCELLED = "cancelled"


@dataclass(slots=True)
class PurchaseOrderLine:
    line_no: int
    description: str
    sku: str | None
    quantity: float
    unit_price: Money
    gl_code: str | None = None

    @property
    def amount(self) -> Money:
        return self.unit_price * self.quantity

    # quantities already billed / received against this line
    billed_quantity: float = 0.0
    received_quantity: float = 0.0

    def open_quantity(self) -> float:
        return max(0.0, self.quantity - self.billed_quantity)


@dataclass(slots=True)
class PurchaseOrder:
    id: str
    tenant_id: str
    po_number: str
    vendor_id: str
    currency: str
    lines: list[PurchaseOrderLine]
    status: PurchaseOrderStatus = PurchaseOrderStatus.OPEN
    requires_receipt: bool = True  # if False, a 2-way (PO<->invoice) match is used
    buyer_id: str | None = None
    ordered_date: date | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    version: int = 1

    def __post_init__(self) -> None:
        if not self.po_number.strip():
            raise ValidationError("po_number is required")
        if not self.lines:
            raise ValidationError("a purchase order needs at least one line")
        for line in self.lines:
            if line.unit_price.currency != self.currency:
                raise ValidationError(f"PO line {line.line_no} currency != PO currency")

    @property
    def total(self) -> Money:
        return money_sum((line.amount for line in self.lines), self.currency)

    def line_by_no(self, line_no: int) -> PurchaseOrderLine | None:
        return next((line for line in self.lines if line.line_no == line_no), None)

    def apply_billing(self, line_no: int, quantity: float) -> None:
        line = self.line_by_no(line_no)
        if line is not None:
            line.billed_quantity += quantity
            self._recompute_status()

    def _recompute_status(self) -> None:
        if self.status in (PurchaseOrderStatus.CANCELLED, PurchaseOrderStatus.CLOSED):
            return
        fully_billed = all(line.billed_quantity >= line.quantity - 1e-9 for line in self.lines)
        self.status = PurchaseOrderStatus.RECEIVED if fully_billed else PurchaseOrderStatus.PARTIALLY_RECEIVED \
            if any(line.billed_quantity > 0 for line in self.lines) else PurchaseOrderStatus.OPEN


@dataclass(slots=True)
class GoodsReceiptLine:
    po_line_no: int
    quantity_received: float
    received_date: date


@dataclass(slots=True)
class GoodsReceipt:
    id: str
    tenant_id: str
    receipt_number: str
    po_id: str
    lines: list[GoodsReceiptLine]
    received_by: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def received_quantity(self, po_line_no: int) -> float:
        return sum(line.quantity_received for line in self.lines if line.po_line_no == po_line_no)

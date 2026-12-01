"""Purchase orders and goods receipts -- the data the three-way match needs.

Without these, an invoice can only ever be matched two-way or not at all, so
this is what makes the strongest AP control usable: the commitment (PO) and the
delivery (receipt) are recorded independently of the invoice, by different
people, before the invoice arrives.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from ledgermind.api.dependencies import ContainerDep, PaginationDep, requires
from ledgermind.api.schemas.common import Page
from ledgermind.api.schemas.procurement import (
    CreatePurchaseOrderRequest,
    CreateReceiptRequest,
    GoodsReceiptOut,
    PurchaseOrderOut,
)
from ledgermind.domain.identity.models import Principal, Scope
from ledgermind.domain.procurement.models import PurchaseOrderStatus

router = APIRouter(prefix="/purchase-orders", tags=["procurement"])


@router.post("", response_model=PurchaseOrderOut, status_code=status.HTTP_201_CREATED,
             summary="Record a purchase order")
async def create_purchase_order(
    body: CreatePurchaseOrderRequest, container: ContainerDep,
    principal: Principal = Depends(requires(Scope.PO_WRITE)),
) -> PurchaseOrderOut:
    po = await container.procurement_service.create_po(
        principal, po_number=body.po_number, vendor_id=body.vendor_id,
        lines=[line.model_dump() for line in body.lines], currency=body.currency,
        requires_receipt=body.requires_receipt, ordered_date=body.ordered_date)
    return PurchaseOrderOut.of(po)


@router.get("", response_model=Page[PurchaseOrderOut], summary="List purchase orders")
async def list_purchase_orders(
    container: ContainerDep,
    page: PaginationDep,
    principal: Principal = Depends(requires(Scope.PO_READ)),
    status_filter: Annotated[PurchaseOrderStatus | None, Query(alias="status")] = None,
    vendor_id: Annotated[str | None, Query(max_length=40)] = None,
) -> Page[PurchaseOrderOut]:
    orders = await container.procurement_service.list(
        principal, status=status_filter.value if status_filter else None,
        vendor_id=vendor_id, limit=page.limit, offset=page.offset)
    return Page.of([PurchaseOrderOut.of(po) for po in orders],
                   limit=page.limit, offset=page.offset)


@router.get("/{po_id}", response_model=PurchaseOrderOut, summary="Get a purchase order")
async def get_purchase_order(
    po_id: str, container: ContainerDep,
    principal: Principal = Depends(requires(Scope.PO_READ)),
) -> PurchaseOrderOut:
    return PurchaseOrderOut.of(await container.procurement_service.get(principal, po_id))


@router.post("/{po_id}/receipts", response_model=GoodsReceiptOut,
             status_code=status.HTTP_201_CREATED, summary="Record a delivery against a PO")
async def create_receipt(
    po_id: str, body: CreateReceiptRequest, container: ContainerDep,
    principal: Principal = Depends(requires(Scope.PO_WRITE)),
) -> GoodsReceiptOut:
    receipt = await container.procurement_service.receive(
        principal, po_id, receipt_number=body.receipt_number,
        lines=[line.model_dump() for line in body.lines],
        received_date=body.received_date)
    return GoodsReceiptOut.of(receipt)


@router.get("/{po_id}/receipts", response_model=list[GoodsReceiptOut],
            summary="List deliveries against a PO")
async def list_receipts(
    po_id: str, container: ContainerDep,
    principal: Principal = Depends(requires(Scope.PO_READ)),
) -> list[GoodsReceiptOut]:
    return [GoodsReceiptOut.of(r)
            for r in await container.procurement_service.receipts(principal, po_id)]

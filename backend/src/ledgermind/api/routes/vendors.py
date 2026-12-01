"""Vendor master data, including the bank-change control path."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from ledgermind.api.dependencies import ContainerDep, PaginationDep, requires
from ledgermind.api.schemas.common import Page
from ledgermind.api.schemas.vendors import (
    CreateVendorRequest,
    RevealedBankOut,
    UpdateBankRequest,
    VendorOut,
)
from ledgermind.domain.identity.models import Principal, Scope
from ledgermind.domain.vendors.models import VendorStatus

router = APIRouter(prefix="/vendors", tags=["vendors"])


@router.post("", response_model=VendorOut, status_code=status.HTTP_201_CREATED,
             summary="Create a vendor")
async def create_vendor(body: CreateVendorRequest, container: ContainerDep,
                        principal: Principal = Depends(requires(Scope.VENDORS_WRITE))) -> VendorOut:
    vendor = await container.vendor_service.create(
        principal, name=body.name, email=body.email,
        payment_terms_days=body.payment_terms_days, default_gl_code=body.default_gl_code,
        early_pay_discount_pct=body.early_pay_discount_pct,
        early_pay_discount_days=body.early_pay_discount_days,
        account_number=body.account_number, routing_number=body.routing_number)
    return VendorOut.of(vendor)


@router.get("", response_model=Page[VendorOut], summary="List or search vendors")
async def list_vendors(
    container: ContainerDep,
    page: PaginationDep,
    principal: Principal = Depends(requires(Scope.VENDORS_READ)),
    status_filter: Annotated[VendorStatus | None, Query(alias="status")] = None,
    search: Annotated[str | None, Query(max_length=120)] = None,
) -> Page[VendorOut]:
    vendors = await container.vendor_service.list(
        principal, status=status_filter.value if status_filter else None,
        search=search, limit=page.limit, offset=page.offset)
    return Page.of([VendorOut.of(v) for v in vendors], limit=page.limit, offset=page.offset)


@router.get("/{vendor_id}", response_model=VendorOut, summary="Get a vendor")
async def get_vendor(vendor_id: str, container: ContainerDep,
                     principal: Principal = Depends(requires(Scope.VENDORS_READ))) -> VendorOut:
    return VendorOut.of(await container.vendor_service.get(principal, vendor_id))


@router.put("/{vendor_id}/bank", response_model=VendorOut,
            summary="Change bank details (puts the vendor on hold)")
async def update_bank(vendor_id: str, body: UpdateBankRequest, container: ContainerDep,
                      principal: Principal = Depends(requires(Scope.VENDORS_WRITE))) -> VendorOut:
    """Vendor bank-detail changes are the classic payment-fraud vector.

    A real change sets the vendor to ON_HOLD, which blocks every payment until
    an independent principal verifies it, and is appended to the vendor's bank
    change history. The new details are encrypted before they touch the disk.
    """
    vendor = await container.vendor_service.update_bank(
        principal, vendor_id, account_number=body.account_number,
        routing_number=body.routing_number)
    return VendorOut.of(vendor)


@router.post("/{vendor_id}/bank/verify", response_model=VendorOut,
             summary="Verify a bank change and release the hold")
async def verify_bank(vendor_id: str, container: ContainerDep,
                      principal: Principal = Depends(requires(Scope.VENDORS_WRITE))) -> VendorOut:
    return VendorOut.of(await container.vendor_service.verify_bank(principal, vendor_id))


@router.get("/{vendor_id}/bank/reveal", response_model=RevealedBankOut,
            summary="Decrypt bank details (audited)")
async def reveal_bank(vendor_id: str, container: ContainerDep,
                      principal: Principal = Depends(requires(Scope.VENDORS_BANK_READ))) -> RevealedBankOut:
    """Separate endpoint, separate scope, and its own audit record.

    Bank details are deliberately absent from the vendor read model, so seeing
    them is always an explicit, attributable act rather than a side effect of
    loading a page.
    """
    details = await container.vendor_service.reveal_bank(principal, vendor_id)
    return RevealedBankOut(vendor_id=vendor_id, details=details)

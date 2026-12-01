"""The human-in-the-loop queue.

An approval response tells the caller not just what is pending but whether
*they* may action it and, if not, why -- so the UI can grey the button out and
explain the segregation-of-duties or limit rule instead of letting the user
click and receive a 403.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from ledgermind.api.dependencies import ContainerDep, PaginationDep, requires
from ledgermind.api.schemas.common import Page
from ledgermind.api.schemas.workflow import ApprovalOut, DecideRequest
from ledgermind.domain.identity.models import Principal, Scope

router = APIRouter(prefix="/approvals", tags=["approvals"])


@router.get("", response_model=Page[ApprovalOut], summary="List pending approvals")
async def list_approvals(
    container: ContainerDep,
    page: PaginationDep,
    principal: Principal = Depends(requires(Scope.INVOICES_READ)),
    mine_only: Annotated[bool, Query(description="Only requests this caller is allowed to action.")] = False,
) -> Page[ApprovalOut]:
    approvals = await container.approval_service.list_pending(principal, mine_only=mine_only)
    window = approvals[page.offset:page.offset + page.limit]
    return Page.of([ApprovalOut.of(a, viewer=principal) for a in window],
                   limit=page.limit, offset=page.offset)


@router.post("/{approval_id}/decide", response_model=ApprovalOut,
             summary="Approve or reject an invoice")
async def decide(approval_id: str, body: DecideRequest, container: ContainerDep,
                 principal: Principal = Depends(requires(Scope.INVOICES_APPROVE))) -> ApprovalOut:
    """Four independent checks stand between this call and an approval.

    The scope above is only the first. The domain then enforces that the
    approver outranks the required role, that the amount is within their
    personal limit, and that they are not barred by segregation of duties.
    Approving an invoice that is sitting on an exception additionally requires
    ``invoices:override`` and is audited under its own action name.
    """
    approval = await container.approval_service.decide(
        principal, approval_id, approve=body.approve, note=body.note)
    return ApprovalOut.of(approval, viewer=principal)

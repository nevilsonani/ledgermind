"""Payment scheduling -- the only endpoint that commits to moving money."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from ledgermind.api.dependencies import ContainerDep, IdempotencyDep, PaginationDep, requires
from ledgermind.api.schemas.common import Page
from ledgermind.api.schemas.workflow import PaymentOut, SchedulePaymentRequest, ScheduleResponse
from ledgermind.domain.identity.models import Principal, Scope
from ledgermind.domain.payments.models import PaymentStatus

router = APIRouter(prefix="/payments", tags=["payments"])


@router.post("", response_model=ScheduleResponse, status_code=status.HTTP_201_CREATED,
             summary="Schedule an approved invoice for payment")
async def schedule_payment(body: SchedulePaymentRequest, container: ContainerDep,
                           idempotency_key: IdempotencyDep,
                           principal: Principal = Depends(requires(Scope.PAYMENTS_EXECUTE))) -> ScheduleResponse:
    """Idempotent by construction.

    A repeat of this request -- a double-click, a retried webhook, a client
    that lost the response -- returns the existing payment with
    ``created: false`` rather than scheduling a second one. The guard is a
    unique idempotency key in the database, not an in-memory set, so it holds
    across replicas and restarts.
    """
    result = await container.payment_service.schedule(
        principal, body.invoice_id, method=body.method,
        scheduled_date=body.scheduled_date, idempotency_key=idempotency_key)
    return ScheduleResponse.of(result)


@router.get("", response_model=Page[PaymentOut], summary="List payments")
async def list_payments(
    container: ContainerDep,
    page: PaginationDep,
    principal: Principal = Depends(requires(Scope.PAYMENTS_READ)),
    status_filter: Annotated[PaymentStatus | None, Query(alias="status")] = None,
) -> Page[PaymentOut]:
    payments = await container.payment_service.list(
        principal, status=status_filter.value if status_filter else None, limit=page.limit)
    window = payments[page.offset:page.offset + page.limit]
    return Page.of([PaymentOut.of(p) for p in window], limit=page.limit, offset=page.offset)

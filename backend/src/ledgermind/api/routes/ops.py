"""Dashboard, audit log, worker control and integration status."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from ledgermind.api.dependencies import ContainerDep, PaginationDep, requires
from ledgermind.api.schemas.common import Page
from ledgermind.api.schemas.ops import (
    AuditEventOut,
    DashboardOut,
    IntegrationStatusOut,
    TickResponse,
    VerifyIntegrationResponse,
)
from ledgermind.core.errors import PermissionDeniedError, ValidationError
from ledgermind.domain.identity.models import Principal, Role, Scope

router = APIRouter(tags=["operations"])

_VERIFIABLE = ("slack", "accounting")


@router.get("/dashboard", response_model=DashboardOut, summary="Workspace KPIs")
async def dashboard(container: ContainerDep,
                    principal: Principal = Depends(requires(Scope.ANALYTICS_READ))) -> DashboardOut:
    return DashboardOut.of(await container.analytics_service.dashboard(principal))


@router.get("/audit", response_model=Page[AuditEventOut], summary="Query the audit log")
async def audit_log(
    container: ContainerDep,
    page: PaginationDep,
    principal: Principal = Depends(requires(Scope.AUDIT_READ)),
    action: Annotated[str | None, Query(max_length=80, description="Exact action name, e.g. invoice.approve.")] = None,
    resource_id: Annotated[str | None, Query(max_length=40)] = None,
) -> Page[AuditEventOut]:
    """Append-only, tenant-scoped, and readable only with ``audit:read``.

    Payloads are scrubbed on write, so secrets and bank details never reach
    this table in the first place -- redaction at the boundary beats trying to
    filter them out of a report later.
    """
    async with container.uow_factory() as uow:
        events = await uow.audit.list(principal.tenant_id, action=action,
                                      resource_id=resource_id,
                                      limit=page.limit, offset=page.offset)
    return Page.of([AuditEventOut(**e) for e in events], limit=page.limit, offset=page.offset)


@router.get("/integrations", response_model=list[IntegrationStatusOut],
            summary="What is actually configured")
async def integrations(container: ContainerDep,
                       principal: Principal = Depends(requires(Scope.INTEGRATIONS_READ))
                       ) -> list[IntegrationStatusOut]:
    """Reports configuration honestly, including when nothing is configured.

    ``configured: false`` means no credentials are present and the integration
    will refuse to claim success. ``mode: sandbox`` means outbound calls are
    served by an in-process mock and never leave the machine.
    """
    return [IntegrationStatusOut(**row) for row in container.integrations.status()]


@router.post("/integrations/{kind}/verify", response_model=VerifyIntegrationResponse,
             summary="Prove an integration really works")
async def verify_integration(kind: str, container: ContainerDep,
                             principal: Principal = Depends(requires(Scope.INTEGRATIONS_MANAGE))
                             ) -> VerifyIntegrationResponse:
    """Makes a real call with the configured credentials and reports the result.

    This is the only thing that justifies saying an integration "works".
    Without credentials it returns ``ok: false`` with the reason, rather than
    a green tick.
    """
    if kind not in _VERIFIABLE:
        raise ValidationError(f"unknown integration '{kind}'",
                              details={"supported": list(_VERIFIABLE)})
    result = await container.integrations.verify(kind)
    return VerifyIntegrationResponse(kind=kind, ok=result.ok, status_code=result.status_code,
                                     detail=result.detail, sandbox=result.sandbox)


@router.post("/jobs/tick", response_model=TickResponse,
             summary="Drain the job queue once (admin / test harness)")
async def tick(container: ContainerDep,
               batch: Annotated[int, Query(ge=1, le=100)] = 10,
               principal: Principal = Depends(requires(Scope.ORG_WRITE))) -> TickResponse:
    """A manual kick for the background queue.

    Production runs a dedicated worker process; this exists so an operator can
    drain a backlog without shelling into a box, and so tests can advance the
    queue deterministically instead of sleeping. Restricted to admins.
    """
    if principal.role.rank < Role.ADMIN.rank:
        raise PermissionDeniedError("only an admin or owner may drive the worker manually",
                                    details={"role": principal.role.value})
    return TickResponse.of(await container.dispatcher.tick(batch=batch))

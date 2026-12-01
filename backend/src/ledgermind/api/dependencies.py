"""FastAPI dependencies: container access, authentication, authorisation, paging.

Authentication accepts two credentials and nothing else:

* ``Authorization: Bearer <jwt>`` -- an interactive user session.
* ``X-API-Key: lk_<prefix>_<secret>`` -- a service integration.

Both resolve to the same :class:`Principal`, so every downstream service applies
identical scope, tenant and approval-limit checks regardless of how the caller
arrived. The route layer never decides *whether* an action is allowed; it only
declares which scopes a route needs, and the domain enforces the rest.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Annotated

from fastapi import Depends, Header, Query, Request

from ledgermind.application.container import Container
from ledgermind.core.config import Settings
from ledgermind.core.context import bind_context
from ledgermind.core.errors import AuthenticationError
from ledgermind.domain.identity.models import Principal, Scope


def get_container(request: Request) -> Container:
    container: Container | None = getattr(request.app.state, "container", None)
    if container is None:  # pragma: no cover - app factory always sets it
        raise RuntimeError("application container is not initialised")
    return container


ContainerDep = Annotated[Container, Depends(get_container)]


def get_settings(container: ContainerDep) -> Settings:
    return container.settings


SettingsDep = Annotated[Settings, Depends(get_settings)]


async def current_principal(
    request: Request,
    container: ContainerDep,
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
) -> AsyncIterator[Principal]:
    """Resolve the caller, or raise 401.

    Both branches raise the same class of error with a non-specific message:
    a caller must not be able to distinguish "no such user" from "revoked key"
    from "expired token", since that difference is an enumeration oracle.
    """
    auth = container.auth_service
    principal: Principal | None = None

    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise AuthenticationError("malformed Authorization header; expected 'Bearer <token>'")
        principal = await auth.principal_from_access_token(token.strip())
    elif x_api_key:
        principal = await auth.principal_from_api_key(x_api_key.strip())

    if principal is None:
        raise AuthenticationError("authentication required")

    # Re-bind the ambient context now that we know who is calling, so every
    # log line and audit row written downstream is attributable. The binding is
    # released when the request ends, which is why this is a generator.
    request.state.principal = principal
    with bind_context(tenant_id=principal.tenant_id, actor_id=principal.id,
                      actor_kind=principal.kind, actor_label=principal.display_name):
        yield principal


PrincipalDep = Annotated[Principal, Depends(current_principal)]


def requires(*scopes: Scope) -> Callable[..., Principal]:
    """Declare the scopes a route needs.

    This is a *first* gate, not the only one: services re-check their own
    scopes, and the domain additionally enforces approval limits and
    segregation of duties. Defence in depth is deliberate -- a route wired with
    the wrong dependency must not become a privilege escalation.
    """

    async def _dependency(principal: PrincipalDep) -> Principal:
        principal.require(*scopes)
        return principal

    return _dependency


class Pagination:
    """Offset paging. Bounded, so a client cannot ask for the whole table."""

    def __init__(
        self,
        limit: Annotated[int, Query(ge=1, le=200, description="Page size (max 200).")] = 50,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> None:
        self.limit = limit
        self.offset = offset


PaginationDep = Annotated[Pagination, Depends(Pagination)]


def idempotency_key(
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=200)] = None,
) -> str | None:
    """Optional client-supplied key for money-moving POSTs.

    Absent, the payment service derives one from the invoice id, which already
    makes scheduling idempotent per invoice. A client key additionally makes a
    *retry of the same request* safe when the response was lost in flight.
    """
    return idempotency_key.strip() if idempotency_key else None


IdempotencyDep = Annotated[str | None, Depends(idempotency_key)]

"""Correlation and access logging.

Every request gets a correlation id -- reused from the inbound
``X-Correlation-ID`` when a caller supplies one, so a trace survives across
service hops -- bound into the ambient context for the request's lifetime and
echoed on the response. One invoice's journey across the API, the queue and
several workers is reconstructable from that single id.
"""

from __future__ import annotations

import time

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from ledgermind.core.context import bind_context
from ledgermind.core.ids import new_id
from ledgermind.core.logging import get_logger

log = get_logger("ledgermind.access")

CORRELATION_HEADER = "X-Correlation-ID"
_MAX_INBOUND_ID = 120


class CorrelationMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        inbound = (request.headers.get(CORRELATION_HEADER) or "").strip()
        # An attacker-controlled header ends up in every log line, so it is
        # length-capped and restricted to id-safe characters before use.
        correlation_id = inbound[:_MAX_INBOUND_ID] if _is_safe(inbound) else new_id("corr")

        route = f"{request.method} {request.url.path}"
        started = time.perf_counter()
        with bind_context(correlation_id=correlation_id, route=route,
                          client_ip=_client_ip(request)):
            request.state.correlation_id = correlation_id
            try:
                response = await call_next(request)
            except Exception:
                # The error middleware converts this into an envelope; here we
                # only need the access line to show the request did not succeed.
                log.exception("request failed", extra={
                    "route": route, "duration_ms": _elapsed_ms(started)})
                raise
            response.headers[CORRELATION_HEADER] = correlation_id
            principal = getattr(request.state, "principal", None)
            log.info("request", extra={
                "route": route,
                "status": response.status_code,
                "duration_ms": _elapsed_ms(started),
                "actor_id": getattr(principal, "id", None),
                "tenant_id": getattr(principal, "tenant_id", None),
            })
            return response


def _is_safe(value: str) -> bool:
    return bool(value) and all(c.isalnum() or c in "-_:." for c in value)


def _client_ip(request: Request) -> str | None:
    # X-Forwarded-For is only meaningful behind a proxy that sets it; the
    # left-most entry is the original client when the chain is trusted.
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return request.client.host if request.client else None


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)

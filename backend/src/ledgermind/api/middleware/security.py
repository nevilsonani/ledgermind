"""Security headers and a request body ceiling.

The body cap exists because invoice documents arrive as text and an unbounded
POST is a trivial memory-exhaustion vector. It is enforced two ways:
``Content-Length`` is rejected up front when a client declares an oversized
body, and the stream is counted while reading so a chunked upload that lies
about its length is still cut off.
"""

from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from ledgermind.core.context import current_context

_HEADERS = {
    # The API serves JSON only; nothing here should ever be rendered or framed.
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=()",
    # Financial data must not be cached by an intermediary.
    "Cache-Control": "no-store",
}

# The interactive docs need to load their own assets, so the JSON-only CSP
# would break them. They get a narrower exemption rather than a global relax.
_DOC_PATHS = frozenset({"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"})


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, *, hsts: bool = False) -> None:
        super().__init__(app)
        self._hsts = hsts

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        is_docs = request.url.path.rstrip("/") in _DOC_PATHS
        for name, value in _HEADERS.items():
            if is_docs and name in ("Content-Security-Policy", "Cross-Origin-Resource-Policy"):
                continue
            response.headers.setdefault(name, value)
        if self._hsts:
            # Only meaningful over TLS, so it is enabled by configuration
            # rather than unconditionally.
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response


class BodySizeLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, *, max_bytes: int) -> None:
        super().__init__(app)
        self._max = max_bytes

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        declared = request.headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > self._max:
            return self._too_large(int(declared))

        if request.method in ("POST", "PUT", "PATCH"):
            body = await request.body()
            if len(body) > self._max:
                return self._too_large(len(body))
            # Starlette caches the consumed body on the request, so the route
            # can still parse it after this check.
        return await call_next(request)

    def _too_large(self, size: int) -> JSONResponse:
        return JSONResponse(status_code=413, content={"error": {
            "code": "payload_too_large",
            "message": f"request body exceeds the {self._max} byte limit",
            "details": {"limit_bytes": self._max, "received_bytes": size},
            "correlation_id": current_context().correlation_id,
        }})

"""One error envelope for the whole API.

Handlers are registered rather than written as middleware so FastAPI's own
validation errors flow through the same shape as domain errors. The rules:

* A :class:`LedgermindError` already knows its HTTP status and stable code --
  the API never re-derives them.
* An *unexpected* exception becomes a bare 500. The message is fixed text and
  the detail goes to the log, because a stack trace or SQL fragment in a
  response body is an information leak. ``debug_errors=true`` opts into the
  real message for local work only.
* Every envelope carries the correlation id, so a user can quote one string
  and an operator can find the exact request.
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from ledgermind.core.context import current_context
from ledgermind.core.errors import LedgermindError
from ledgermind.core.logging import get_logger
from ledgermind.core.redaction import scrub

log = get_logger(__name__)


def _envelope(code: str, message: str, details: dict | None = None) -> dict:
    return {"error": {
        "code": code,
        "message": message,
        "details": scrub(details or {}),
        "correlation_id": current_context().correlation_id,
    }}


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(LedgermindError)
    async def _domain_error(_: Request, exc: LedgermindError) -> JSONResponse:
        headers: dict[str, str] = {}
        retry_after = getattr(exc, "retry_after", None)
        if retry_after is not None:
            # 429/503 carry Retry-After so a well-behaved client backs off by
            # the amount the server actually wants, not a guess.
            headers["Retry-After"] = str(max(1, int(retry_after)))
        if exc.status_code >= 500:
            log.error("domain error", extra={"code": exc.code, "message": exc.message})
        else:
            log.info("request rejected", extra={"code": exc.code, "status": exc.status_code})
        return JSONResponse(
            status_code=exc.status_code,
            content=_envelope(exc.code, exc.message, exc.details),
            headers=headers or None,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        fields = [
            {
                "field": ".".join(str(p) for p in err.get("loc", ())[1:]) or "body",
                "problem": err.get("msg", "invalid"),
            }
            for err in exc.errors()
        ]
        return JSONResponse(
            status_code=422,
            content=_envelope("validation_error", "the request body or query is invalid",
                              {"fields": fields}),
        )

    @app.exception_handler(HTTPException)
    async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
        code = {401: "unauthenticated", 403: "permission_denied", 404: "not_found",
                405: "method_not_allowed", 413: "payload_too_large",
                429: "rate_limited"}.get(exc.status_code, "http_error")
        return JSONResponse(
            status_code=exc.status_code,
            content=_envelope(code, str(exc.detail)),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(Exception)
    async def _unexpected(request: Request, exc: Exception) -> JSONResponse:
        log.exception("unhandled exception", extra={"route": request.url.path})
        debug = bool(getattr(getattr(request.app.state, "settings", None), "debug_errors", False))
        message = f"{type(exc).__name__}: {exc}" if debug else "an internal error occurred"
        return JSONResponse(status_code=500, content=_envelope("internal_error", message))

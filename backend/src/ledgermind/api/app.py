"""Application factory.

``create_app`` takes a ``Settings`` and returns a fully wired FastAPI app.
Nothing is read from the environment at import time, so a test can build an
app against an in-memory database with the offline AI provider in one line,
and production differs only by the settings passed in.

Middleware order matters and is deliberate. Starlette runs the outermost
listed middleware first on the way in and last on the way out, so:

    Correlation -> Security headers -> CORS -> Body limit -> Rate limit -> routes

Correlation is outermost so every later layer, including a 429 or a 413, logs
and returns the same correlation id. The rate limiter sits innermost of the
guards so a throttled request has already been size-checked and cannot be used
to smuggle a large body past the cap.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator

from fastapi import APIRouter, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ledgermind import __version__
from ledgermind.api.middleware.context import CorrelationMiddleware
from ledgermind.api.middleware.errors import register_error_handlers
from ledgermind.api.middleware.ratelimit import RateLimitMiddleware
from ledgermind.api.middleware.security import BodySizeLimitMiddleware, SecurityHeadersMiddleware
from ledgermind.api.routes import (
    agent,
    approvals,
    auth,
    invoices,
    ops,
    payments,
    procurement,
    system,
    vendors,
    webhooks,
)
from ledgermind.application.container import Container
from ledgermind.core.config import Settings, get_settings
from ledgermind.core.logging import get_logger

log = get_logger(__name__)

API_PREFIX = "/api/v1"

DESCRIPTION = """
Ledgermind is an autonomous accounts-payable platform. Invoices arrive by
email, upload or API; AI agents extract the fields, reconcile them against the
purchase order and goods receipt, evaluate spend policy, score duplicate and
fraud risk, and then either clear the invoice for payment or route it to the
right human with the evidence attached.

**Every automated decision is explainable and audited.** Responses carry the
reasons behind a verdict, not just the verdict.

### Authentication
* `Authorization: Bearer <access_token>` -- interactive sessions, from `/auth/login`.
* `X-API-Key: <key>` -- service integrations, from `/auth/api-keys`.

### Conventions
* Money is integer **minor units** plus a currency. Never a float.
* Errors share one envelope with a stable `code` and the request's `correlation_id`.
* Money-moving `POST`s accept an `Idempotency-Key` header and are safe to retry.
"""

TAGS = [
    {"name": "system", "description": "Liveness and readiness probes."},
    {"name": "auth", "description": "Sessions, workspace members and API keys."},
    {"name": "invoices", "description": "Intake, queues, correction and reprocessing."},
    {"name": "vendors", "description": "Vendor master data and the bank-change control path."},
    {"name": "procurement", "description": "Purchase orders and goods receipts -- the three-way match inputs."},
    {"name": "approvals", "description": "The human-in-the-loop queue."},
    {"name": "payments", "description": "Scheduling approved invoices for payment."},
    {"name": "agent", "description": "The natural-language AP copilot and its tools."},
    {"name": "operations", "description": "Dashboard, audit log, workers and integrations."},
    {"name": "webhooks", "description": "Signed inbound callbacks. Unauthenticated, verified."},
]


def create_app(settings: Settings | None = None, *, container: Container | None = None) -> FastAPI:
    settings = settings or (container.settings if container else get_settings())
    owns_container = container is None

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.container = container or Container.build(settings)
        app.state.settings = settings
        worker = None
        if settings.embed_worker:
            # Running the queue inside the API process is the right default for
            # a single-node deployment and for local development: no second
            # process to start, and the dispatcher is the same code a dedicated
            # worker runs. Scale out by setting embed_worker=false and running
            # `ledgermind worker`.
            worker = app.state.container.worker()
            worker.start_background()
            log.info("embedded worker started")
        try:
            yield
        finally:
            if worker is not None:
                await worker.stop_background()
            if owns_container:
                await app.state.container.aclose()

    app = FastAPI(
        title="Ledgermind API",
        version=__version__,
        description=DESCRIPTION,
        openapi_tags=TAGS,
        lifespan=lifespan,
        root_path=settings.root_path,
        docs_url="/docs",
        redoc_url="/redoc",
        # The default 422 model is replaced by the shared error envelope.
        responses={422: {"description": "Validation error"}},
    )
    app.state.settings = settings
    if container is not None:
        app.state.container = container

    _install_middleware(app, settings)
    register_error_handlers(app)

    app.include_router(system.router)

    api = APIRouter(prefix=API_PREFIX)
    api.include_router(auth.router)
    api.include_router(invoices.router)
    api.include_router(vendors.router)
    api.include_router(procurement.router)
    api.include_router(approvals.router)
    api.include_router(payments.router)
    api.include_router(agent.router)
    api.include_router(ops.router)
    api.include_router(webhooks.router)
    app.include_router(api)

    return app


def _install_middleware(app: FastAPI, settings: Settings) -> None:
    # Added in reverse: the last `add_middleware` call ends up outermost.
    app.add_middleware(
        RateLimitMiddleware,
        rate_per_minute=settings.api_rate_limit_per_minute,
        burst=settings.api_burst,
        auth_rate_per_minute=settings.auth_rate_limit_per_minute,
    )
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=settings.max_request_bytes)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        # Credentials are sent as headers, not cookies, so the browser never
        # needs to attach them automatically -- and a wildcard origin with
        # credentials is a configuration a browser rightly refuses.
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key",
                       "Idempotency-Key", "X-Correlation-ID"],
        expose_headers=["X-Correlation-ID", "Retry-After"],
        max_age=600,
    )
    if settings.trusted_hosts and "*" not in settings.trusted_hosts:
        # Blocks Host-header injection, which otherwise poisons absolute URLs
        # and password-reset links.
        app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.trusted_hosts)
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.is_production)
    app.add_middleware(CorrelationMiddleware)


# Uvicorn's `--factory` flag calls this.
def app_factory() -> FastAPI:  # pragma: no cover - entrypoint shim
    return create_app()

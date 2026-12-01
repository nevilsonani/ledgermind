"""Health, readiness and version. Unauthenticated by design.

``/health`` answers "is this process alive" and must never touch a dependency:
a liveness probe that fails because the database is slow gets the container
killed when the correct response is to wait. ``/ready`` is the one that checks
dependencies, and it is what a load balancer should gate traffic on.
"""

from __future__ import annotations

from fastapi import APIRouter
from sqlalchemy import text

from ledgermind import __version__
from ledgermind.api.dependencies import ContainerDep
from ledgermind.api.schemas.ops import HealthOut, ReadinessOut

router = APIRouter(tags=["system"])


@router.get("/health", response_model=HealthOut, summary="Liveness probe")
async def health(container: ContainerDep) -> HealthOut:
    return HealthOut(status="ok", service=container.settings.service_name,
                     version=__version__, environment=container.settings.environment)


@router.get("/ready", response_model=ReadinessOut, summary="Readiness probe")
async def ready(container: ContainerDep) -> ReadinessOut:
    settings = container.settings
    problems: list[str] = list(settings.validate_for_runtime())

    database = "ok"
    try:
        async with container.database.session() as session:
            await session.execute(text("SELECT 1"))
    except Exception as exc:  # the probe reports, it does not raise
        database = "unavailable"
        problems.append(f"database: {type(exc).__name__}")

    return ReadinessOut(
        status="ok" if database == "ok" and not problems else "degraded",
        database=database,
        ai_provider=settings.ai_provider,
        integration_mode="sandbox" if settings.integration_sandbox else "live",
        problems=problems,
    )

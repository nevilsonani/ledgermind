"""Shared fixtures.

Every test gets its own SQLite file, created fresh and deleted afterwards.
Function-scoped rather than session-scoped on purpose: these tests assert on
absolute counts (how many exceptions, how many audit rows), and a shared
database makes those assertions depend on execution order, which is how a
suite becomes flaky and then ignored.

Tests run against the real stack -- real database, real crypto, real pipeline,
real HTTP app. Nothing is mocked except time, and only where a test needs to
control it. The offline AI provider is deterministic, so "no mocks" costs
nothing in reproducibility.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from ledgermind.api.app import create_app
from ledgermind.application.container import Container
from ledgermind.core.config import Settings, settings_for_tests
from ledgermind.domain.identity.models import Principal, Role, Scope
from ledgermind.infrastructure.db.base import Database

TMP = Path(__file__).parent / "_tmp"


@pytest.fixture
def db_path() -> AsyncIterator[Path]:
    TMP.mkdir(exist_ok=True)
    path = TMP / f"test_{uuid.uuid4().hex[:12]}.db"
    yield path
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            try:
                candidate.unlink()
            except PermissionError:  # pragma: no cover - Windows file locks
                pass


@pytest.fixture
def settings(db_path: Path) -> Settings:
    return settings_for_tests(
        database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        log_level="CRITICAL",
        embed_worker=False,
        # Generous limits: the suite makes hundreds of calls in seconds and is
        # not what the rate limiter exists to protect against.
        api_rate_limit_per_minute=100_000,
        api_burst=50_000,
        auth_rate_limit_per_minute=10_000,
    )


@pytest.fixture
async def database(settings: Settings) -> AsyncIterator[Database]:
    db = Database(settings)
    await db.create_all()
    yield db
    await db.dispose()


@pytest.fixture
async def container(settings: Settings, database: Database) -> AsyncIterator[Container]:
    built = Container.build(settings)
    yield built
    await built.aclose()


@pytest.fixture
async def seeded(container: Container) -> dict:
    """A workspace with users, vendors, POs and seven processed invoices."""
    from ledgermind.seed.demo import seed

    return await seed(container.settings, container=container)


@pytest.fixture
async def workspace(container: Container, seeded: dict) -> dict:
    """The seeded principals, resolved and ready to act."""
    from ledgermind.seed.demo import APPROVER_EMAIL, CLERK_EMAIL, OWNER_EMAIL

    async with container.uow_factory() as uow:
        controller = await uow.identity.get_user_by_email(OWNER_EMAIL)
        clerk = await uow.identity.get_user_by_email(CLERK_EMAIL)
        approver = await uow.identity.get_user_by_email(APPROVER_EMAIL)
        tenant = await uow.identity.get_tenant(controller.tenant_id)
    return {
        "tenant": tenant,
        "controller": controller.to_principal(),
        "clerk": clerk.to_principal(),
        "approver": approver.to_principal(),
        "users": {"controller": controller, "clerk": clerk, "approver": approver},
        "report": seeded,
    }


@pytest.fixture
async def client(settings: Settings, container: Container) -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client bound to the real ASGI app.

    The lifespan context is entered explicitly: ``ASGITransport`` does not run
    startup events, and without it the container is never attached to the app.
    """
    app = create_app(settings, container=container)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as http:
            yield http


@pytest.fixture
async def auth(client: httpx.AsyncClient, workspace: dict) -> dict[str, dict[str, str]]:
    """Bearer headers for each seeded role."""
    from ledgermind.seed.demo import APPROVER_EMAIL, CLERK_EMAIL, DEMO_PASSWORD, OWNER_EMAIL

    headers: dict[str, dict[str, str]] = {}
    for name, email in (("controller", OWNER_EMAIL), ("clerk", CLERK_EMAIL),
                        ("approver", APPROVER_EMAIL)):
        response = await client.post("/api/v1/auth/login",
                                     json={"email": email, "password": DEMO_PASSWORD})
        assert response.status_code == 200, response.text
        headers[name] = {"Authorization": f"Bearer {response.json()['access_token']}"}
    return headers


# -- helpers available to every test ---------------------------------------- #
def make_principal(tenant_id: str = "ten_test", *, role: Role = Role.CONTROLLER,
                   actor_id: str = "usr_test", scopes: frozenset[Scope] | None = None,
                   limit_minor: int | None = None) -> Principal:
    return Principal(id=actor_id, tenant_id=tenant_id, kind="user", role=role,
                     email=f"{actor_id}@test.example", display_name=actor_id,
                     granted_scopes=scopes or frozenset(),
                     approval_limit_minor=limit_minor)


def invoice_document(*, number: str = "INV-1001", po: str | None = "PO-1001",
                     vendor: str = "ACME OFFICE SUPPLY", total: str = "960.00",
                     lines: list[tuple[str, int, str, str]] | None = None,
                     invoice_date: str = "2026-11-02") -> str:
    """Build a realistic invoice document for the extractor to parse."""
    rows = lines or [("Ergonomic chair", 4, "180.00", "720.00"),
                     ("Desk lamp", 10, "24.00", "240.00")]
    body = "\n".join(f"{desc:<24}{qty:>4}{unit:>12}{amount:>12}" for desc, qty, unit, amount in rows)
    po_line = f"PO Number: {po}\n" if po else ""
    return (
        f"{vendor}\n"
        f"Invoice Number: {number}\n"
        f"Invoice Date: {invoice_date}\n"
        f"{po_line}"
        "Bill To: Acme Corp\n\n"
        "Description               Qty  Unit Price      Amount\n"
        f"{body}\n\n"
        f"Subtotal: {total}\n"
        "Tax: 0.00\n"
        f"Total Due: {total}\n"
    )


class FrozenClock:
    """A clock a test can advance, for lease expiry and discount windows."""

    def __init__(self, at: datetime | None = None) -> None:
        self._now = at or datetime(2026, 11, 2, 9, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def today(self):
        return self._now.date()

    def advance(self, **delta) -> None:
        self._now += timedelta(**delta)


@pytest.fixture
def frozen_clock() -> FrozenClock:
    return FrozenClock()


def pytest_configure(config: pytest.Config) -> None:
    # Keep a developer's real .env out of the test run: a test that silently
    # pointed at a production database would be a disaster, and one that
    # inherited a live API key would make the suite non-deterministic.
    for name in list(os.environ):
        if name.startswith("LEDGERMIND_"):
            os.environ.pop(name, None)

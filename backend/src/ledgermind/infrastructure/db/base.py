"""Async engine, session factory and declarative base.

SQLite (aiosqlite) for dev/test and PostgreSQL (asyncpg) for production, from
one set of models. The dialect-specific details live here so nothing above the
repository layer knows which database it is talking to:

* SQLite needs ``PRAGMA foreign_keys=ON`` per connection (it is off by default,
  which would silently disable every referential guarantee this schema relies
  on) and does not accept a pool size.
* Managed Postgres (Neon/Supabase) sits behind PgBouncer in transaction mode,
  which breaks asyncpg's prepared-statement cache -- so caching is disabled and
  statement names are made unique per connection.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import JSON

from ledgermind.core.config import Settings


class Base(DeclarativeBase):
    type_annotation_map = {dict: JSON, list: JSON}


def _is_sqlite(url: str) -> bool:
    return url.startswith("sqlite")


def create_engine(settings: Settings) -> AsyncEngine:
    url = settings.database_url
    if _is_sqlite(url):
        engine = create_async_engine(
            url, echo=settings.db_echo, future=True,
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(engine.sync_engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover - driver glue
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=5000")
            cursor.close()
            # Hand transaction control to SQLAlchemy. pysqlite (and aiosqlite
            # on top of it) otherwise opens transactions implicitly and, in
            # particular, does *not* emit BEGIN before a SAVEPOINT -- so the
            # savepoints this codebase relies on for insert-or-fail would run
            # outside any transaction and survive a rollback of the enclosing
            # unit of work. An approval that failed half way would leave the
            # invoice updated and the audit row missing.
            dbapi_connection.isolation_level = None

        @event.listens_for(engine.sync_engine, "begin")
        def _sqlite_explicit_begin(connection):  # pragma: no cover - driver glue
            # IMMEDIATE, not plain BEGIN. A deferred transaction takes the
            # write lock at its first write, and if another writer holds it by
            # then SQLite returns SQLITE_BUSY straight away rather than
            # honouring busy_timeout -- so concurrent workers claiming jobs
            # would fail mid-transaction instead of queueing politely.
            connection.exec_driver_sql("BEGIN IMMEDIATE")

        return engine

    from uuid import uuid4

    connect_args: dict = {
        "ssl": "prefer",                 # TLS when the server wants it, plaintext locally
        "statement_cache_size": 0,       # PgBouncer transaction pooling safety
        "prepared_statement_name_func": lambda: f"__lm_{uuid4().hex}__",
        "server_settings": {"application_name": settings.service_name},
    }
    return create_async_engine(
        url, echo=settings.db_echo, future=True,
        pool_size=settings.db_pool_size, max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout, pool_pre_ping=True, pool_recycle=300,
        connect_args=connect_args,
    )


class Database:
    """Owns the engine and session factory for the process."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._engine = create_engine(settings)
        self._sessionmaker = async_sessionmaker(
            self._engine, expire_on_commit=False, autoflush=False, class_=AsyncSession
        )

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """A session scoped to one unit of work: commit on success, roll back on error."""
        session = self._sessionmaker()
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()

    @staticmethod
    def _load_models() -> None:
        # Importing the ORM module registers every table on Base.metadata.
        # Function-scoped to avoid a circular import (orm imports Base) and so
        # create_all works from any entrypoint without the caller remembering.
        from ledgermind.infrastructure.db import orm  # noqa: F401

    async def create_all(self) -> None:
        self._load_models()
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    async def drop_all(self) -> None:
        self._load_models()
        async with self._engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)

    async def dispose(self) -> None:
        await self._engine.dispose()

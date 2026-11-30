"""The durable job queue -- crash-safety for the invoice pipeline.

Claiming a job must be atomic under concurrency: two workers polling must never
run the same extraction twice (which would double-create invoices or payments).
The database is the lock:

* **PostgreSQL** -- ``SELECT ... FOR UPDATE SKIP LOCKED`` lets N workers claim N
  distinct jobs in parallel with no contention; the standard SQL-queue pattern.
* **SQLite** (dev/test, single writer) -- a guarded ``UPDATE ... WHERE status =
  'pending'`` with an affected-row check gives the same at-most-once guarantee.

Lease recovery is the other half: a worker can die holding a lease. The reaper
returns expired leases to the pool, bounded by ``max_attempts`` so a job that
poisons its worker eventually dead-letters instead of looping forever.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import and_, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.logging import get_logger
from ledgermind.domain.workflow.models import Job, JobStatus, JobType
from ledgermind.infrastructure.db import orm
from ledgermind.infrastructure.repositories.mappers import job_apply, job_to_domain

log = get_logger(__name__)


class JobRepository:
    def __init__(self, session: AsyncSession, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._session = session
        self._clock = clock
        self._dialect = session.bind.dialect.name if session.bind else "sqlite"

    async def enqueue(self, job: Job) -> Job | None:
        """Insert a job. Returns None if an identical idempotency key already exists.

        Deduplicating at insert time is what stops a retried webhook from
        queueing the same invoice twice.
        """
        row = orm.JobRow(
            id=job.id, tenant_id=job.tenant_id, job_type=job.job_type.value, subject_id=job.subject_id,
            status=job.status.value, attempts=job.attempts, max_attempts=job.max_attempts,
            priority=job.priority, available_at=job.available_at, payload=dict(job.payload),
            idempotency_key=job.idempotency_key, created_at=job.created_at, updated_at=job.updated_at,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(row)
                await self._session.flush()
        except IntegrityError:
            return None
        return job

    async def claim_one(self, owner: str, lease_seconds: int, *, job_types: list[JobType] | None = None) -> Job | None:
        now = self._clock.now()
        if self._dialect == "postgresql":
            return await self._claim_postgres(owner, lease_seconds, now, job_types)
        return await self._claim_sqlite(owner, lease_seconds, now, job_types)

    def _runnable(self, now: datetime, job_types: list[JobType] | None):
        conditions = [orm.JobRow.status == JobStatus.PENDING.value, orm.JobRow.available_at <= now]
        if job_types:
            conditions.append(orm.JobRow.job_type.in_([t.value for t in job_types]))
        return and_(*conditions)

    async def _claim_postgres(self, owner, lease_seconds, now, job_types) -> Job | None:  # pragma: no cover - needs PG
        subq = (
            select(orm.JobRow.id)
            .where(self._runnable(now, job_types))
            .order_by(orm.JobRow.priority.asc(), orm.JobRow.available_at.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        job_id = (await self._session.execute(subq)).scalar_one_or_none()
        if job_id is None:
            return None
        row = await self._session.get(orm.JobRow, job_id)
        job = job_to_domain(row)
        job.lease(owner, now, lease_seconds)
        job_apply(row, job)
        await self._session.flush()
        return job

    async def _claim_sqlite(self, owner, lease_seconds, now, job_types) -> Job | None:
        row = (await self._session.execute(
            select(orm.JobRow).where(self._runnable(now, job_types))
            .order_by(orm.JobRow.priority.asc(), orm.JobRow.available_at.asc()).limit(1)
        )).scalar_one_or_none()
        if row is None:
            return None
        job = job_to_domain(row)
        job.lease(owner, now, lease_seconds)
        # The WHERE on the prior status is the concurrency gate: if another
        # writer claimed it first, rowcount is 0 and we report "nothing to do".
        result = await self._session.execute(
            update(orm.JobRow)
            .where(and_(orm.JobRow.id == row.id, orm.JobRow.status == JobStatus.PENDING.value))
            .values(status=job.status.value, lease_owner=owner,
                    lease_expires_at=job.lease_expires_at, attempts=job.attempts, updated_at=now)
        )
        if result.rowcount != 1:
            return None
        await self._session.flush()
        return job

    async def get(self, job_id: str) -> Job | None:
        row = await self._session.get(orm.JobRow, job_id)
        return job_to_domain(row) if row else None

    async def save(self, job: Job) -> None:
        row = await self._session.get(orm.JobRow, job.id)
        if row is None:
            raise KeyError(f"job {job.id} not found")
        job_apply(row, job)
        await self._session.flush()

    async def heartbeat(self, job_id: str, owner: str, lease_seconds: int) -> bool:
        now = self._clock.now()
        result = await self._session.execute(
            update(orm.JobRow)
            .where(and_(orm.JobRow.id == job_id, orm.JobRow.lease_owner == owner))
            .values(lease_expires_at=now + timedelta(seconds=lease_seconds), updated_at=now)
        )
        await self._session.flush()
        return result.rowcount == 1

    async def reclaim_expired(self, *, limit: int = 100) -> int:
        """Return expired leases to the pending pool, or dead-letter them."""
        now = self._clock.now()
        rows = (await self._session.execute(
            select(orm.JobRow).where(and_(
                orm.JobRow.status == JobStatus.LEASED.value,
                orm.JobRow.lease_expires_at.is_not(None),
                orm.JobRow.lease_expires_at <= now,
            )).limit(limit)
        )).scalars().all()
        reclaimed = 0
        for row in rows:
            job = job_to_domain(row)
            if job.attempts >= job.max_attempts:
                job.fail(now, "lease expired after final attempt", code="job_lease_lost")
            else:
                job.reclaim(now)
            job_apply(row, job)
            reclaimed += 1
        if reclaimed:
            await self._session.flush()
            log.info("reclaimed expired job leases", extra={"count": reclaimed})
        return reclaimed

    async def counts_by_status(self, tenant_id: str | None = None) -> dict[str, int]:
        query = select(orm.JobRow.status, func.count()).group_by(orm.JobRow.status)
        if tenant_id:
            query = query.where(orm.JobRow.tenant_id == tenant_id)
        rows = await self._session.execute(query)
        return {status: count for status, count in rows.all()}

    async def pending_count(self, tenant_id: str | None = None) -> int:
        query = select(func.count()).select_from(orm.JobRow).where(
            orm.JobRow.status.in_([JobStatus.PENDING.value, JobStatus.LEASED.value])
        )
        if tenant_id:
            query = query.where(orm.JobRow.tenant_id == tenant_id)
        return (await self._session.execute(query)).scalar_one() or 0

    async def dead_letters(self, tenant_id: str, *, limit: int = 100) -> list[Job]:
        rows = (await self._session.execute(
            select(orm.JobRow).where(and_(
                orm.JobRow.tenant_id == tenant_id, orm.JobRow.status == JobStatus.DEAD_LETTER.value
            )).order_by(orm.JobRow.updated_at.desc()).limit(limit)
        )).scalars().all()
        return [job_to_domain(r) for r in rows]

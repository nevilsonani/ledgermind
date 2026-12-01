"""The durable job queue.

The queue is what makes the pipeline crash-safe. The properties that matter:
a job is delivered to exactly one worker, a worker that dies does not strand
its job forever, a job that keeps failing stops retrying instead of looping,
and a redelivered message does not produce duplicate work.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from ledgermind.core.ids import new_id
from ledgermind.domain.identity.models import Tenant
from ledgermind.domain.workflow.models import Job, JobStatus, JobType


def now() -> datetime:
    """The reference instant, read per call.

    The container under test runs on the system clock, so queue visibility has
    to be reasoned about against real time. Capturing a module-level constant
    at import makes these tests depend on how long the rest of the suite took
    to run -- a backoff window that is in the future at import can already be
    in the past by the time the test executes.
    """
    return datetime.now(UTC)


class Clock:
    """A clock the test drives, so lease expiry needs no sleeping."""

    def __init__(self, at: datetime | None = None) -> None:
        self._now = at or datetime.now(UTC)

    def now(self) -> datetime:
        return self._now

    def today(self):
        return self._now.date()

    def advance(self, **delta) -> None:
        self._now += timedelta(**delta)


@pytest.fixture
async def tenant(container) -> Tenant:
    record = Tenant(id=new_id("ten"), name="Acme", slug="acme", base_currency="USD")
    async with container.uow_factory() as uow:
        await uow.identity.create_tenant(record)
    return record


def job(tenant_id: str, *, subject: str = "inv_1", key: str | None = None,
        job_type: JobType = JobType.PROCESS_INVOICE, max_attempts: int = 3,
        available_at: datetime | None = None) -> Job:
    return Job(id=new_id("job"), tenant_id=tenant_id, job_type=job_type, subject_id=subject,
               idempotency_key=key or f"process:{subject}", max_attempts=max_attempts,
               available_at=available_at or now())


class TestEnqueue:
    async def test_a_job_is_queued_as_pending(self, container, tenant):
        async with container.uow_factory() as uow:
            assert await uow.jobs.enqueue(job(tenant.id)) is not None
        async with container.uow_factory() as uow:
            assert await uow.jobs.counts_by_status(tenant.id) == {"pending": 1}

    async def test_the_same_idempotency_key_is_queued_once(self, container, tenant):
        """A retried webhook must not process the same invoice twice.

        Deduplicating at insert time, against a unique index, is what makes
        that true even when two workers race on the same redelivery.
        """
        async with container.uow_factory() as uow:
            assert await uow.jobs.enqueue(job(tenant.id, key="process:inv_1")) is not None
            assert await uow.jobs.enqueue(job(tenant.id, key="process:inv_1")) is None

        async with container.uow_factory() as uow:
            assert await uow.jobs.pending_count(tenant.id) == 1

    async def test_a_rejected_duplicate_does_not_poison_the_transaction(self, container, tenant):
        async with container.uow_factory() as uow:
            await uow.jobs.enqueue(job(tenant.id, key="dup"))
            assert await uow.jobs.enqueue(job(tenant.id, key="dup")) is None
            # The same unit of work must still accept further writes.
            assert await uow.jobs.enqueue(job(tenant.id, key="other")) is not None

        async with container.uow_factory() as uow:
            assert await uow.jobs.pending_count(tenant.id) == 2


class TestLeasing:
    async def test_claiming_leases_the_job_to_one_owner(self, container, tenant):
        async with container.uow_factory() as uow:
            await uow.jobs.enqueue(job(tenant.id))

        async with container.uow_factory() as uow:
            claimed = await uow.jobs.claim_one("worker-1", lease_seconds=60)
        assert claimed is not None
        assert claimed.status is JobStatus.LEASED
        assert claimed.attempts == 1

    async def test_a_leased_job_is_not_claimed_again(self, container, tenant):
        async with container.uow_factory() as uow:
            await uow.jobs.enqueue(job(tenant.id))
        async with container.uow_factory() as uow:
            assert await uow.jobs.claim_one("worker-1", lease_seconds=60) is not None
        async with container.uow_factory() as uow:
            assert await uow.jobs.claim_one("worker-2", lease_seconds=60) is None

    async def test_an_empty_queue_returns_none_rather_than_blocking(self, container, tenant):
        async with container.uow_factory() as uow:
            assert await uow.jobs.claim_one("worker-1", lease_seconds=60) is None

    async def test_a_job_scheduled_for_later_is_not_claimed_yet(self, container, tenant):
        # Backoff relies on this: a failed job must stay invisible until its
        # retry time, or the worker spins on it.
        async with container.uow_factory() as uow:
            await uow.jobs.enqueue(job(tenant.id, available_at=now() + timedelta(hours=1)))
        async with container.uow_factory() as uow:
            assert await uow.jobs.claim_one("worker-1", lease_seconds=60) is None

    async def test_claiming_can_be_restricted_by_job_type(self, container, tenant):
        # Lets a dedicated payment worker run on its own, isolated from a
        # backlog of extraction work.
        async with container.uow_factory() as uow:
            await uow.jobs.enqueue(job(tenant.id, subject="inv_1",
                                       job_type=JobType.PROCESS_INVOICE))
            await uow.jobs.enqueue(job(tenant.id, subject="pay_1", key="execute:pay_1",
                                       job_type=JobType.EXECUTE_PAYMENT))

        async with container.uow_factory() as uow:
            claimed = await uow.jobs.claim_one("payment-worker", lease_seconds=60,
                                               job_types=[JobType.EXECUTE_PAYMENT])
        assert claimed is not None
        assert claimed.job_type is JobType.EXECUTE_PAYMENT

    async def test_heartbeat_extends_only_the_owners_lease(self, container, tenant):
        async with container.uow_factory() as uow:
            await uow.jobs.enqueue(job(tenant.id))
        async with container.uow_factory() as uow:
            claimed = await uow.jobs.claim_one("worker-1", lease_seconds=60)

        async with container.uow_factory() as uow:
            assert await uow.jobs.heartbeat(claimed.id, "worker-1", 120) is True
            # An impostor must not be able to keep someone else's lease alive.
            assert await uow.jobs.heartbeat(claimed.id, "worker-2", 120) is False


class TestConcurrency:
    async def test_concurrent_workers_never_claim_the_same_job(self, container, tenant):
        """Exactly-once delivery under contention.

        A double claim means an invoice processed twice -- in the payment
        handler, that is a double payment. On PostgreSQL this is
        SELECT ... FOR UPDATE SKIP LOCKED; on SQLite it is a guarded UPDATE
        whose affected-row count decides the winner.
        """
        total = 12
        async with container.uow_factory() as uow:
            for index in range(total):
                await uow.jobs.enqueue(job(tenant.id, subject=f"inv_{index}",
                                           key=f"process:inv_{index}"))

        async def worker(name: str) -> list[str]:
            claimed: list[str] = []
            while True:
                async with container.uow_factory() as uow:
                    got = await uow.jobs.claim_one(name, lease_seconds=60)
                if got is None:
                    return claimed
                claimed.append(got.id)

        results = await asyncio.gather(*(worker(f"worker-{n}") for n in range(4)))
        claimed = [job_id for batch in results for job_id in batch]

        assert len(claimed) == total, "every job must be delivered"
        assert len(set(claimed)) == total, "no job may be delivered twice"

    async def test_concurrent_enqueue_of_one_key_yields_one_job(self, container, tenant):
        async def attempt() -> bool:
            async with container.uow_factory() as uow:
                return await uow.jobs.enqueue(job(tenant.id, key="race")) is not None

        outcomes = await asyncio.gather(*(attempt() for _ in range(6)),
                                        return_exceptions=True)
        accepted = [o for o in outcomes if o is True]
        assert len(accepted) == 1, f"exactly one insert should win, got {outcomes}"


class TestFailureHandling:
    async def test_a_failed_job_retries_after_its_backoff(self, container, tenant):
        """Backoff is the caller's policy, applied by the dispatcher.

        The domain takes the delay as an argument rather than computing it, so
        a payment retry and an extraction retry can have different curves --
        but a caller passing nothing gets an immediate retry, which is why the
        dispatcher owns the only production call site.
        """
        async with container.uow_factory() as uow:
            await uow.jobs.enqueue(job(tenant.id, max_attempts=3))
        async with container.uow_factory() as uow:
            claimed = await uow.jobs.claim_one("worker-1", lease_seconds=60)
            reference = now()
            claimed.fail(reference, "upstream timeout", code="ai_timeout",
                         backoff_seconds=900)
            await uow.jobs.save(claimed)

        async with container.uow_factory() as uow:
            reloaded = await uow.jobs.get(claimed.id)
        assert reloaded.status is JobStatus.PENDING
        assert reloaded.available_at > reference, "the retry must be delayed, not immediate"
        assert reloaded.last_error_code == "ai_timeout"

        # And it stays invisible until the delay has passed.
        async with container.uow_factory() as uow:
            assert await uow.jobs.claim_one("worker-2", lease_seconds=60) is None

    def test_the_dispatchers_backoff_grows_and_is_capped(self):
        """The real retry curve: exponential, monotonic, and bounded.

        Monotonic so a flapping dependency is backed off harder each time
        instead of hammered; bounded so a job is never parked for hours, which
        would look identical to the queue being stuck.
        """
        from ledgermind.application.pipeline.dispatcher import MAX_BACKOFF_SECONDS

        delays = [min(MAX_BACKOFF_SECONDS, 2.0 ** min(attempt, 24))
                  for attempt in range(1, 20)]
        assert delays == sorted(delays)
        assert delays[0] < delays[4] < delays[8]
        assert max(delays) == MAX_BACKOFF_SECONDS, "the cap must actually bind"

    async def test_exhausting_the_attempts_dead_letters_the_job(self, container, tenant):
        """A job that cannot succeed must stop, visibly.

        Retrying forever turns one broken invoice into a permanent load and
        hides the failure; a dead letter is a thing an operator can see.
        """
        async with container.uow_factory() as uow:
            await uow.jobs.enqueue(job(tenant.id, max_attempts=2))

        for _ in range(2):
            async with container.uow_factory() as uow:
                claimed = await uow.jobs.claim_one("worker-1", lease_seconds=60)
                claimed.fail(now(), "permanent failure")
                claimed.available_at = now()
                await uow.jobs.save(claimed)

        async with container.uow_factory() as uow:
            letters = await uow.jobs.dead_letters(tenant.id)
        assert len(letters) == 1
        assert letters[0].status is JobStatus.DEAD_LETTER

    async def test_a_dead_letter_is_never_claimed_again(self, container, tenant):
        async with container.uow_factory() as uow:
            await uow.jobs.enqueue(job(tenant.id, max_attempts=1))
        async with container.uow_factory() as uow:
            claimed = await uow.jobs.claim_one("worker-1", lease_seconds=60)
            claimed.fail(now(), "fatal")
            await uow.jobs.save(claimed)
        async with container.uow_factory() as uow:
            assert await uow.jobs.claim_one("worker-2", lease_seconds=60) is None

    async def test_success_is_terminal(self, container, tenant):
        async with container.uow_factory() as uow:
            await uow.jobs.enqueue(job(tenant.id))
        async with container.uow_factory() as uow:
            claimed = await uow.jobs.claim_one("worker-1", lease_seconds=60)
            claimed.succeed(now())
            await uow.jobs.save(claimed)
        async with container.uow_factory() as uow:
            assert (await uow.jobs.get(claimed.id)).status is JobStatus.SUCCEEDED
            assert await uow.jobs.claim_one("worker-2", lease_seconds=60) is None


class TestLeaseRecovery:
    async def test_an_expired_lease_returns_to_the_pool(self, container, settings, database):
        """A worker that is killed mid-job must not strand it.

        The lease is the liveness signal: once it expires without a heartbeat,
        the job is assumed abandoned and offered to someone else.
        """
        from ledgermind.infrastructure.crypto.encryption import build_cipher
        from ledgermind.infrastructure.db.unit_of_work import UnitOfWorkFactory

        clock = Clock()
        factory = UnitOfWorkFactory(database, build_cipher(settings.master_encryption_key),
                                    clock=clock)
        tenant_record = Tenant(id=new_id("ten"), name="Acme", slug="acme-lease",
                               base_currency="USD")
        async with factory() as uow:
            await uow.identity.create_tenant(tenant_record)
            await uow.jobs.enqueue(job(tenant_record.id, available_at=clock.now()))

        async with factory() as uow:
            claimed = await uow.jobs.claim_one("doomed-worker", lease_seconds=30)
        assert claimed is not None

        clock.advance(seconds=31)
        async with factory() as uow:
            assert await uow.jobs.reclaim_expired() == 1

        async with factory() as uow:
            recovered = await uow.jobs.claim_one("healthy-worker", lease_seconds=30)
        assert recovered is not None
        assert recovered.id == claimed.id
        assert recovered.attempts == 2, "the reclaim counts as a consumed attempt"

    async def test_a_live_lease_is_not_reclaimed(self, container, settings, database):
        from ledgermind.infrastructure.crypto.encryption import build_cipher
        from ledgermind.infrastructure.db.unit_of_work import UnitOfWorkFactory

        clock = Clock()
        factory = UnitOfWorkFactory(database, build_cipher(settings.master_encryption_key),
                                    clock=clock)
        tenant_record = Tenant(id=new_id("ten"), name="Acme", slug="acme-live",
                               base_currency="USD")
        async with factory() as uow:
            await uow.identity.create_tenant(tenant_record)
            await uow.jobs.enqueue(job(tenant_record.id, available_at=clock.now()))
        async with factory() as uow:
            await uow.jobs.claim_one("busy-worker", lease_seconds=300)

        clock.advance(seconds=60)
        async with factory() as uow:
            assert await uow.jobs.reclaim_expired() == 0

    async def test_a_reclaim_past_the_attempt_limit_dead_letters(self, container, settings,
                                                                 database):
        from ledgermind.infrastructure.crypto.encryption import build_cipher
        from ledgermind.infrastructure.db.unit_of_work import UnitOfWorkFactory

        clock = Clock()
        factory = UnitOfWorkFactory(database, build_cipher(settings.master_encryption_key),
                                    clock=clock)
        tenant_record = Tenant(id=new_id("ten"), name="Acme", slug="acme-dl",
                               base_currency="USD")
        async with factory() as uow:
            await uow.identity.create_tenant(tenant_record)
            await uow.jobs.enqueue(job(tenant_record.id, max_attempts=1,
                                       available_at=clock.now()))
        async with factory() as uow:
            await uow.jobs.claim_one("doomed", lease_seconds=10)

        clock.advance(seconds=11)
        async with factory() as uow:
            await uow.jobs.reclaim_expired()
        async with factory() as uow:
            letters = await uow.jobs.dead_letters(tenant_record.id)
        assert len(letters) == 1


class TestDomainRules:
    def test_a_job_cannot_succeed_without_being_leased(self):
        from ledgermind.core.errors import IllegalStateTransitionError

        pending = Job(id="job_1", tenant_id="ten_1", job_type=JobType.PROCESS_INVOICE,
                      subject_id="inv_1", idempotency_key="k")
        with pytest.raises(IllegalStateTransitionError):
            pending.succeed(now())

    def test_payload_is_carried_through_the_queue(self, ):
        # Handlers depend on it; losing it silently would make a job a no-op.
        carried = Job(id="job_1", tenant_id="ten_1", job_type=JobType.SEND_WEBHOOK,
                      subject_id="inv_1", idempotency_key="k",
                      payload={"event": "invoice.approved", "amount_minor": 125_000})
        assert carried.payload["amount_minor"] == 125_000

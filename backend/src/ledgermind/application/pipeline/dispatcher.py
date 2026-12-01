"""Job dispatcher: claims jobs from the durable queue and runs their handlers.

Each job type maps to one handler. The dispatcher owns the failure policy so
individual handlers stay simple:

* a handler raising a **retryable** error -> the job goes back to the queue with
  exponential backoff;
* a **non-retryable** error (bad data, policy violation) -> fail fast toward the
  dead-letter queue rather than burning retries on something that cannot
  succeed;
* exhausting ``max_attempts`` -> dead-letter, visible to operators, never
  silently dropped.

Nothing here holds authoritative state: a worker can die mid-job and another
picks it up when the lease expires.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from ledgermind.application.pipeline.processor import InvoiceProcessor
from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.config import Settings
from ledgermind.core.context import worker_context
from ledgermind.core.errors import LedgermindError
from ledgermind.core.ids import new_id
from ledgermind.core.logging import get_logger
from ledgermind.domain.workflow.models import Job, JobType
from ledgermind.infrastructure.db.unit_of_work import UnitOfWorkFactory

log = get_logger(__name__)

# A retry delayed longer than this is effectively parked: an operator
# watching a backlog drain needs it to keep moving.
MAX_BACKOFF_SECONDS = 300.0


@dataclass(slots=True)
class TickReport:
    claimed: int = 0
    succeeded: int = 0
    failed: int = 0
    reclaimed: int = 0

    @property
    def did_work(self) -> bool:
        return self.claimed > 0 or self.reclaimed > 0


class JobDispatcher:
    def __init__(self, uow_factory: UnitOfWorkFactory, processor: InvoiceProcessor,
                 settings: Settings, *, clock: Clock = SYSTEM_CLOCK,
                 payment_service=None, integrations=None) -> None:
        self._uow = uow_factory
        self._processor = processor
        self._settings = settings
        self._clock = clock
        self._payments = payment_service
        self._integrations = integrations

    async def tick(self, *, batch: int = 8) -> TickReport:
        report = TickReport()
        async with self._uow() as uow:
            report.reclaimed = await uow.jobs.reclaim_expired()

        owner = new_id("wkr")
        for _ in range(batch):
            job = await self._claim(owner)
            if job is None:
                break
            report.claimed += 1
            ok = await self._run(job, owner)
            if ok:
                report.succeeded += 1
            else:
                report.failed += 1
        return report

    async def _claim(self, owner: str) -> Job | None:
        async with self._uow() as uow:
            return await uow.jobs.claim_one(owner, self._settings.job_lease_seconds)

    async def _run(self, job: Job, owner: str) -> bool:
        now = self._clock.now()
        with worker_context(correlation_id=f"job:{job.id}", tenant_id=job.tenant_id):
            try:
                await self._handle(job)
            except LedgermindError as exc:
                await self._fail(job, now, f"{exc.code}: {exc.message}", exc.code, retryable=exc.retryable)
                return False
            except Exception as exc:  # noqa: BLE001 - a handler bug must not kill the worker
                log.exception("job handler crashed", extra={"job_id": job.id, "job_type": job.job_type.value})
                await self._fail(job, now, str(exc)[:500], "internal_error", retryable=True)
                return False

            async with self._uow() as uow:
                fresh = await uow.jobs.get(job.id)
                if fresh is not None and fresh.lease_owner == owner:
                    fresh.succeed(self._clock.now())
                    await uow.jobs.save(fresh)
            return True

    async def _fail(self, job: Job, now, message: str, code: str, *, retryable: bool) -> None:
        async with self._uow() as uow:
            fresh = await uow.jobs.get(job.id)
            if fresh is None:
                return
            if not retryable:
                # Don't waste attempts on something that cannot succeed.
                fresh.attempts = fresh.max_attempts
            # Exponential backoff, capped at five minutes. The exponent is
            # clamped only to keep 2**n finite for an absurd attempt count --
            # high enough that MAX_BACKOFF, not the clamp, is what actually
            # bounds the delay.
            backoff = min(MAX_BACKOFF_SECONDS, 2.0 ** min(fresh.attempts, 24))
            fresh.fail(now, message, code=code, backoff_seconds=backoff)
            await uow.jobs.save(fresh)
        log.warning("job failed", extra={"job_id": job.id, "job_type": job.job_type.value,
                                         "code": code, "retryable": retryable})

    # ------------------------------------------------------------------ #
    async def _handle(self, job: Job) -> None:
        if job.job_type is JobType.PROCESS_INVOICE:
            await self._process_invoice(job)
        elif job.job_type is JobType.EXECUTE_PAYMENT:
            await self._execute_payment(job)
        elif job.job_type is JobType.NOTIFY_APPROVER:
            await self._notify(job)
        elif job.job_type in (JobType.SEND_WEBHOOK, JobType.SYNC_ACCOUNTING):
            await self._integration_job(job)
        else:  # pragma: no cover - enum is exhaustive
            raise LedgermindError(f"no handler for job type {job.job_type.value}")

    async def _process_invoice(self, job: Job) -> None:
        async with self._uow() as uow:
            invoice = await uow.invoices.get(job.subject_id, job.tenant_id)
            if invoice is None or invoice.status.is_terminal:
                return
            result = await self._processor.process(uow, invoice)
            log.info("invoice processed", extra={"invoice_id": invoice.id,
                                                 "outcome": result.outcome.value})

    async def _execute_payment(self, job: Job) -> None:
        if self._payments is None:
            return
        payment = await self._payments.execute(job.subject_id, job.tenant_id)
        # The simulated rail settles immediately; a real one would settle on a
        # provider webhook instead.
        if self._settings.integration_sandbox:
            await self._payments.settle(payment.id, job.tenant_id)

    async def _notify(self, job: Job) -> None:
        if self._integrations is None:
            return
        await self._integrations.notify_approver(job.tenant_id, job.subject_id, job.payload)

    async def _integration_job(self, job: Job) -> None:
        if self._integrations is None:
            return
        if job.job_type is JobType.SEND_WEBHOOK:
            await self._integrations.deliver_webhook(job.tenant_id, job.payload)
        else:
            await self._integrations.sync_accounting(job.tenant_id, job.subject_id, job.payload)


class WorkerRunner:
    """Drives the dispatcher on an interval; embeddable or standalone."""

    def __init__(self, dispatcher: JobDispatcher, settings: Settings) -> None:
        self._dispatcher = dispatcher
        self._interval = settings.worker_poll_interval_seconds
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._idle = 0.0

    def request_stop(self) -> None:
        self._stop.set()

    async def run_forever(self) -> None:
        log.info("worker started", extra={"interval": self._interval})
        while not self._stop.is_set():
            try:
                report = await self._dispatcher.tick()
                # Back off when idle so a quiet deployment is not a busy loop,
                # but react immediately once work appears.
                self._idle = 0.0 if report.did_work else min(self._idle + self._interval, 5.0)
            except Exception:  # noqa: BLE001 - never die on one bad tick
                log.exception("worker tick failed")
                self._idle = min(self._idle + 1.0, 10.0)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval + self._idle)
            except (TimeoutError, asyncio.TimeoutError):
                continue
        log.info("worker stopped")

    def start_background(self) -> asyncio.Task:
        self._task = asyncio.create_task(self.run_forever(), name="ledgermind-worker")
        return self._task

    async def stop_background(self) -> None:
        self.request_stop()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=15.0)
            except (TimeoutError, asyncio.TimeoutError):
                self._task.cancel()

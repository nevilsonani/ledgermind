"""Durable jobs and the audit event -- the spine of the event-driven pipeline.

The invoice pipeline is a chain of durable steps (extract -> match -> assess ->
decide -> ...). Each step is a leasable ``Job`` so the whole thing is crash-safe:
if a worker dies mid-extraction, the lease expires and another worker retries.
The ``AuditEvent`` is the append-only record of everything that happened,
including every automated decision, which is what makes the system defensible to
a financial auditor.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from ledgermind.core.errors import IllegalStateTransitionError


class JobType(StrEnum):
    EXTRACT_INVOICE = "extract_invoice"
    PROCESS_INVOICE = "process_invoice"      # match + policy + risk + decide
    SYNC_ACCOUNTING = "sync_accounting"
    SEND_WEBHOOK = "send_webhook"
    EXECUTE_PAYMENT = "execute_payment"
    NOTIFY_APPROVER = "notify_approver"


class JobStatus(StrEnum):
    PENDING = "pending"
    LEASED = "leased"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DEAD_LETTER = "dead_letter"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in {JobStatus.SUCCEEDED, JobStatus.DEAD_LETTER, JobStatus.CANCELLED}


_JOB_TRANSITIONS = {
    JobStatus.PENDING: frozenset({JobStatus.LEASED, JobStatus.CANCELLED}),
    JobStatus.LEASED: frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.PENDING, JobStatus.DEAD_LETTER, JobStatus.CANCELLED}),
    JobStatus.FAILED: frozenset({JobStatus.PENDING, JobStatus.DEAD_LETTER, JobStatus.CANCELLED}),
    JobStatus.SUCCEEDED: frozenset(),
    JobStatus.DEAD_LETTER: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}


@dataclass(slots=True)
class Job:
    id: str
    tenant_id: str
    job_type: JobType
    subject_id: str              # the invoice/payment/etc. this job acts on
    status: JobStatus = JobStatus.PENDING
    attempts: int = 0
    max_attempts: int = 5
    priority: int = 100
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    available_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_error: str | None = None
    last_error_code: str | None = None
    payload: dict = field(default_factory=dict)
    idempotency_key: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def _assert(self, target: JobStatus) -> None:
        if target != self.status and target not in _JOB_TRANSITIONS.get(self.status, frozenset()):
            raise IllegalStateTransitionError(f"job {self.status.value} -> {target.value}",
                                              details={"from": self.status.value, "to": target.value})

    def lease(self, owner: str, now: datetime, seconds: int) -> None:
        self._assert(JobStatus.LEASED)
        self.status = JobStatus.LEASED
        self.lease_owner = owner
        self.lease_expires_at = now + timedelta(seconds=seconds)
        self.attempts += 1
        self.updated_at = now

    def heartbeat(self, owner: str, now: datetime, seconds: int) -> None:
        if self.lease_owner != owner:
            raise IllegalStateTransitionError("heartbeat from non-owner", details={"job": self.id})
        self.lease_expires_at = now + timedelta(seconds=seconds)
        self.updated_at = now

    def succeed(self, now: datetime) -> None:
        self._assert(JobStatus.SUCCEEDED)
        self.status = JobStatus.SUCCEEDED
        self.lease_owner = None
        self.lease_expires_at = None
        self.updated_at = now

    def fail(self, now: datetime, error: str, code: str | None = None, backoff_seconds: float = 0.0) -> None:
        self.last_error = (error or "")[:2000]
        self.last_error_code = code
        self.lease_owner = None
        self.lease_expires_at = None
        self.updated_at = now
        if self.attempts >= self.max_attempts:
            self._assert(JobStatus.DEAD_LETTER)
            self.status = JobStatus.DEAD_LETTER
        else:
            self._assert(JobStatus.PENDING)
            self.status = JobStatus.PENDING
            self.available_at = now + timedelta(seconds=max(0.0, backoff_seconds))

    def reclaim(self, now: datetime) -> None:
        self._assert(JobStatus.PENDING)
        self.status = JobStatus.PENDING
        self.lease_owner = None
        self.lease_expires_at = None
        self.last_error = "lease expired; reclaimed"
        self.last_error_code = "job_lease_lost"
        self.updated_at = now

    def lease_expired(self, now: datetime) -> bool:
        return self.status is JobStatus.LEASED and self.lease_expires_at is not None and self.lease_expires_at <= now


@dataclass(frozen=True, slots=True)
class AuditEvent:
    id: str
    tenant_id: str
    actor_id: str
    actor_kind: str
    action: str
    resource_type: str
    resource_id: str
    correlation_id: str
    summary: str = ""
    detail: dict = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

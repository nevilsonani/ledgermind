"""Unit of work: one transaction, one coherent set of repositories.

Services depend on a ``UnitOfWork`` factory rather than individual
repositories, so a multi-aggregate operation commits atomically or not at all.
That matters everywhere in AP: approving an invoice writes the invoice, closes
the approval request, enqueues the payment job and records the audit entry --
and a partial commit there would mean an invoice marked approved with no
payment ever scheduled, or a payment with no audit trail.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.infrastructure.crypto.encryption import SecretCipher
from ledgermind.infrastructure.db.base import Database
from ledgermind.infrastructure.repositories.core_repos import (
    ApprovalRepository,
    AuditRepository,
    IdempotencyRepository,
    IdentityRepository,
    InboundEventRepository,
    InvoiceRepository,
    PaymentRepository,
    PolicyRepository,
    ProcurementRepository,
    VendorRepository,
)
from ledgermind.infrastructure.repositories.jobs import JobRepository


class UnitOfWork:
    def __init__(self, session: AsyncSession, cipher: SecretCipher, clock: Clock) -> None:
        self.session = session
        self.identity = IdentityRepository(session)
        self.vendors = VendorRepository(session, cipher)
        self.procurement = ProcurementRepository(session)
        self.invoices = InvoiceRepository(session)
        self.approvals = ApprovalRepository(session)
        self.payments = PaymentRepository(session)
        self.policies = PolicyRepository(session)
        self.jobs = JobRepository(session, clock=clock)
        self.audit = AuditRepository(session)
        self.idempotency = IdempotencyRepository(session)
        self.inbound = InboundEventRepository(session)

    async def flush(self) -> None:
        await self.session.flush()

    async def commit(self) -> None:
        await self.session.commit()


class UnitOfWorkFactory:
    def __init__(self, database: Database, cipher: SecretCipher, *, clock: Clock = SYSTEM_CLOCK) -> None:
        self._db = database
        self._cipher = cipher
        self._clock = clock

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[UnitOfWork]:
        async with self._db.session() as session:
            yield UnitOfWork(session, self._cipher, self._clock)

    @asynccontextmanager
    async def open(self) -> AsyncIterator[UnitOfWork]:
        async with self._db.session() as session:
            yield UnitOfWork(session, self._cipher, self._clock)

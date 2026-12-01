"""Composition root.

Everything is constructed once, here, and handed its dependencies explicitly --
no globals, no service locator. A test can build a ``Container`` against an
in-memory database with the offline AI provider and exercise the entire stack
without patching anything; production differs only in the ``Settings`` passed in.
"""

from __future__ import annotations

from dataclasses import dataclass

from ledgermind.application.extraction.service import ExtractionService
from ledgermind.application.pipeline.dispatcher import JobDispatcher, WorkerRunner
from ledgermind.application.pipeline.processor import InvoiceProcessor
from ledgermind.application.services.approval_service import ApprovalService, PaymentService
from ledgermind.application.services.auth_service import AuthService
from ledgermind.application.services.invoice_service import InvoiceService
from ledgermind.application.services.procurement_service import ProcurementService
from ledgermind.application.services.vendor_service import AnalyticsService, VendorService
from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.config import Settings
from ledgermind.core.logging import configure_logging, get_logger
from ledgermind.infrastructure.ai.gateway import AIGateway
from ledgermind.infrastructure.ai.providers import build_provider
from ledgermind.infrastructure.crypto.encryption import build_cipher
from ledgermind.infrastructure.crypto.tokens import TokenService
from ledgermind.infrastructure.db.base import Database
from ledgermind.infrastructure.db.unit_of_work import UnitOfWorkFactory
from ledgermind.infrastructure.integrations.service import IntegrationService

log = get_logger(__name__)


@dataclass
class Container:
    settings: Settings
    clock: Clock
    database: Database
    uow_factory: UnitOfWorkFactory
    ai_gateway: AIGateway
    extraction: ExtractionService
    processor: InvoiceProcessor
    integrations: IntegrationService
    dispatcher: JobDispatcher
    auth_service: AuthService
    invoice_service: InvoiceService
    approval_service: ApprovalService
    payment_service: PaymentService
    procurement_service: ProcurementService
    vendor_service: VendorService
    analytics_service: AnalyticsService
    tokens: TokenService
    agent: object | None = None

    @classmethod
    def build(cls, settings: Settings, *, clock: Clock = SYSTEM_CLOCK) -> Container:
        configure_logging(settings)
        problems = settings.validate_for_runtime()
        if problems and settings.is_production:
            raise RuntimeError("fatal configuration errors:\n  - " + "\n  - ".join(problems))
        for problem in problems:
            log.warning("configuration warning", extra={"problem": problem})

        cipher = build_cipher(settings.master_encryption_key)
        database = Database(settings)
        uow_factory = UnitOfWorkFactory(database, cipher, clock=clock)

        ai_gateway = AIGateway(build_provider(settings), settings, clock=clock)
        # The extraction service only consults a model when one is actually
        # configured; with the offline provider it runs rules-only.
        extraction = ExtractionService(
            ai_gateway if settings.ai_provider != "offline" else None,
            confidence_floor=settings.ai_confidence_floor,
        )
        processor = InvoiceProcessor(extraction, settings, clock=clock)
        integrations = IntegrationService(settings, clock=clock, uow_factory=uow_factory)

        tokens = TokenService(settings)
        auth_service = AuthService(uow_factory, tokens, settings, clock=clock)
        invoice_service = InvoiceService(uow_factory, processor, clock=clock)
        approval_service = ApprovalService(uow_factory, clock=clock)
        payment_service = PaymentService(uow_factory, clock=clock)
        procurement_service = ProcurementService(uow_factory, clock=clock)
        vendor_service = VendorService(uow_factory, clock=clock)
        analytics_service = AnalyticsService(uow_factory, clock=clock)

        dispatcher = JobDispatcher(uow_factory, processor, settings, clock=clock,
                                   payment_service=payment_service, integrations=integrations)

        container = cls(
            settings=settings, clock=clock, database=database, uow_factory=uow_factory,
            ai_gateway=ai_gateway, extraction=extraction, processor=processor,
            integrations=integrations, dispatcher=dispatcher, auth_service=auth_service,
            invoice_service=invoice_service, approval_service=approval_service,
            payment_service=payment_service, procurement_service=procurement_service,
            vendor_service=vendor_service,
            analytics_service=analytics_service, tokens=tokens,
        )

        from ledgermind.application.agent.copilot import Copilot

        container.agent = Copilot(container)
        return container

    def worker(self) -> WorkerRunner:
        return WorkerRunner(self.dispatcher, self.settings)

    async def aclose(self) -> None:
        await self.ai_gateway.aclose()
        await self.integrations.aclose()
        await self.database.dispose()

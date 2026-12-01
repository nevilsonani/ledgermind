"""Operational DTOs: the copilot, dashboard, audit log, jobs and integrations."""

from __future__ import annotations

from typing import Any

from pydantic import Field

from ledgermind.api.schemas.common import Schema
from ledgermind.application.agent.copilot import AgentResult
from ledgermind.application.pipeline.dispatcher import TickReport
from ledgermind.application.services.vendor_service import DashboardSummary


# -- copilot ---------------------------------------------------------------- #
class AgentAskRequest(Schema):
    prompt: str = Field(min_length=1, max_length=4000)
    confirm_token: str | None = Field(
        default=None,
        description="Echo the token from a previous proposed_action to execute it. "
                    "Sensitive actions are never executed on the first turn.")


class ProposedActionOut(Schema):
    action: str = Field(description="The tool the agent wants to run.")
    arguments: dict[str, Any] = Field(default_factory=dict)
    description: str = ""
    confirm_token: str = Field(
        description="Send this back as confirm_token to execute. It encodes the exact action and "
                    "arguments, so a confirmation cannot be replayed against different arguments.")


class AgentResponse(Schema):
    run_id: str
    answer: str
    intent: str | None = None
    tool_calls: list[dict[str, Any]] = Field(default_factory=list)
    requires_confirmation: bool = False
    proposed_action: ProposedActionOut | None = Field(
        default=None,
        description="Present when the agent wants to take a write action and is waiting "
                    "for a human to confirm. Carries the confirm_token to send back.")
    data: Any = None

    @classmethod
    def of(cls, result: AgentResult) -> "AgentResponse":
        return cls(run_id=result.run_id, answer=result.answer, intent=result.intent,
                   tool_calls=list(result.tool_calls),
                   requires_confirmation=result.requires_confirmation,
                   proposed_action=result.proposed_action, data=result.data)


class ToolOut(Schema):
    name: str
    description: str = ""
    sensitive: bool = Field(
        default=False,
        description="Sensitive tools are proposed, never executed, until a human confirms.")
    parameters: dict[str, Any] = Field(default_factory=dict)


# -- dashboard -------------------------------------------------------------- #
class DashboardOut(Schema):
    currency: str
    invoice_counts: dict[str, int]
    open_payable_minor: int
    scheduled_minor: int
    overdue_count: int
    exceptions_count: int
    pending_approvals: int
    touchless_rate: float = Field(
        description="Share of handled invoices that never needed a human. The headline AP metric.")
    jobs: dict[str, int]
    top_gl: list[dict[str, Any]] = Field(default_factory=list)
    cash_forecast: list[dict[str, Any]] = Field(default_factory=list)

    @classmethod
    def of(cls, summary: DashboardSummary) -> "DashboardOut":
        return cls(
            currency=summary.currency, invoice_counts=dict(summary.invoice_counts),
            open_payable_minor=summary.open_payable_minor, scheduled_minor=summary.scheduled_minor,
            overdue_count=summary.overdue_count, exceptions_count=summary.exceptions_count,
            pending_approvals=summary.pending_approvals, touchless_rate=summary.touchless_rate,
            jobs=dict(summary.jobs), top_gl=list(summary.top_gl),
            cash_forecast=list(summary.cash_forecast),
        )


# -- audit ------------------------------------------------------------------ #
class AuditEventOut(Schema):
    id: str
    actor_id: str | None = None
    actor_kind: str | None = None
    action: str
    resource_type: str | None = None
    resource_id: str | None = None
    correlation_id: str | None = Field(
        default=None, description="Ties this event to the request or job that caused it.")
    summary: str = ""
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: str | None = None


# -- jobs / workers --------------------------------------------------------- #
class TickResponse(Schema):
    claimed: int
    succeeded: int
    failed: int
    reclaimed: int
    did_work: bool

    @classmethod
    def of(cls, report: TickReport) -> "TickResponse":
        return cls(claimed=report.claimed, succeeded=report.succeeded, failed=report.failed,
                   reclaimed=report.reclaimed, did_work=report.did_work)


# -- system / integrations -------------------------------------------------- #
class HealthOut(Schema):
    status: str
    service: str
    version: str
    environment: str


class ReadinessOut(Schema):
    status: str
    database: str
    ai_provider: str
    integration_mode: str
    problems: list[str] = Field(default_factory=list)


class IntegrationStatusOut(Schema):
    kind: str
    configured: bool = Field(description="True only when real credentials are present.")
    signing_secret_set: bool
    mode: str = Field(description="sandbox = calls are routed to the in-process mock, not the internet.")


class VerifyIntegrationResponse(Schema):
    kind: str
    ok: bool
    status_code: int | None = None
    detail: str = Field(default="", description="On failure, exactly why -- not configured, auth rejected, unreachable.")
    sandbox: bool = False

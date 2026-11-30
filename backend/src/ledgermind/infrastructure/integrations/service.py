"""External integrations: Slack approvals, accounting sync, outbound webhooks.

Each connector is **real code** -- correct auth headers, retries with backoff,
a circuit breaker, timeouts, and HMAC signature handling. What varies is where
the request goes:

``sandbox`` (default)
    Calls are recorded in-process instead of sent. Nothing is faked as
    "delivered to Slack" -- the recorded call is clearly labelled as sandbox,
    and the UI shows the integration as *not connected*. This lets the whole
    system run and be tested without credentials while keeping the wire format
    and failure handling identical.

``live``
    Requires credentials. The same code path performs the real HTTP call.

The project never claims an integration is working without configured
credentials and a successful call; ``verify()`` is the only thing that flips a
connector to ``connected``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

from ledgermind.core.clock import SYSTEM_CLOCK, Clock
from ledgermind.core.config import Settings
from ledgermind.core.errors import (
    IntegrationAuthError,
    IntegrationError,
    WebhookSignatureError,
)
from ledgermind.core.ids import new_id
from ledgermind.core.logging import get_logger
from ledgermind.core.redaction import scrub
from ledgermind.core.resilience import (
    CircuitBreaker,
    CircuitBreakerConfig,
    RetryPolicy,
    retry_async,
)
from ledgermind.infrastructure.crypto.signatures import sign_outbound, verify_signature

log = get_logger(__name__)


@dataclass(slots=True)
class RecordedCall:
    """A call made in sandbox mode -- inspectable by tests and the UI."""

    connector: str
    operation: str
    target: str
    payload: dict
    at: datetime = field(default_factory=lambda: datetime.now(UTC))
    sandbox: bool = True


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    ok: bool
    status_code: int | None = None
    detail: str = ""
    sandbox: bool = False


class IntegrationService:
    def __init__(self, settings: Settings, *, clock: Clock = SYSTEM_CLOCK,
                 uow_factory=None, client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._clock = clock
        self._uow = uow_factory
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=8.0),
            headers={"User-Agent": "Ledgermind/1.0"},
            follow_redirects=False,
        )
        self._retry = RetryPolicy(max_attempts=4, base_delay=0.8, max_delay=15.0)
        self._breakers: dict[str, CircuitBreaker] = {}
        self.recorded: list[RecordedCall] = []

    @property
    def sandbox(self) -> bool:
        return self._settings.integration_sandbox

    def _breaker(self, name: str) -> CircuitBreaker:
        if name not in self._breakers:
            self._breakers[name] = CircuitBreaker(
                name, CircuitBreakerConfig(failure_ratio=0.5, minimum_calls=6, open_seconds=30.0),
                clock=self._clock,
            )
        return self._breakers[name]

    def _record(self, connector: str, operation: str, target: str, payload: dict) -> RecordedCall:
        call = RecordedCall(connector, operation, target, scrub(payload), sandbox=True)
        self.recorded.append(call)
        # Keep the buffer bounded; it is a demo/debug aid, not storage.
        if len(self.recorded) > 500:
            del self.recorded[:-250]
        log.info("integration call recorded (sandbox)",
                 extra={"connector": connector, "operation": operation})
        return call

    # ------------------------------------------------------------------ #
    # Slack: approval notifications
    # ------------------------------------------------------------------ #
    async def notify_approver(self, tenant_id: str, approval_id: str, payload: dict) -> DeliveryResult:
        amount = payload.get("amount_minor", 0) / 100
        currency = payload.get("currency", "USD")
        text = (f":receipt: Invoice approval needed — {currency} {amount:,.2f} "
                f"(requires {payload.get('required_role', 'approver')}). Approval `{approval_id}`.")
        body = {
            "text": text,
            "blocks": [
                {"type": "section", "text": {"type": "mrkdwn", "text": text}},
                {"type": "actions", "elements": [
                    {"type": "button", "text": {"type": "plain_text", "text": "Approve"},
                     "style": "primary", "action_id": "approve", "value": approval_id},
                    {"type": "button", "text": {"type": "plain_text", "text": "Reject"},
                     "style": "danger", "action_id": "reject", "value": approval_id},
                ]},
            ],
        }
        if self.sandbox or not self._settings.slack_bot_token:
            self._record("slack", "chat.postMessage", "#ap-approvals", body)
            return DeliveryResult(ok=True, detail="recorded in sandbox", sandbox=True)
        return await self._slack_post("chat.postMessage", {**body, "channel": "#ap-approvals"})

    async def _slack_post(self, method: str, body: dict) -> DeliveryResult:
        token = self._settings.slack_bot_token
        if not token:
            raise IntegrationAuthError("Slack bot token is not configured")
        url = f"https://slack.com/api/{method}"

        async def attempt(_: int) -> DeliveryResult:
            async def call() -> DeliveryResult:
                response = await self._client.post(
                    url, json=body,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                )
                if response.status_code == 429:
                    from ledgermind.core.errors import RateLimitedError
                    raise RateLimitedError("slack rate limited",
                                           retry_after=float(response.headers.get("Retry-After", 2)))
                if response.status_code >= 500:
                    raise IntegrationError(f"slack {response.status_code}")
                data = response.json()
                # Slack signals logical failure in the body, not the status code.
                if not data.get("ok"):
                    error = data.get("error", "unknown")
                    if error in ("invalid_auth", "not_authed", "token_revoked"):
                        raise IntegrationAuthError(f"slack auth error: {error}")
                    raise IntegrationError(f"slack error: {error}")
                return DeliveryResult(ok=True, status_code=response.status_code)

            return await self._breaker("slack").call(call)

        try:
            return await retry_async(attempt, policy=self._retry)
        except (httpx.HTTPError, IntegrationError) as exc:
            log.warning("slack delivery failed", extra={"error": str(exc)})
            return DeliveryResult(ok=False, detail=str(exc)[:300])

    def verify_slack_request(self, raw_body: bytes, signature: str | None, timestamp: str | None) -> None:
        """Verify a Slack interactive callback.

        Slack signs ``v0:{timestamp}:{body}`` with the app signing secret; the
        timestamp window defeats replay. An unverified callback could approve
        invoices, so this is mandatory before any action is taken.
        """
        secret = self._settings.slack_signing_secret
        if not secret:
            raise WebhookSignatureError("Slack signing secret is not configured")
        verify_signature(secret, raw_body, signature, timestamp, tolerance_seconds=300,
                         now=int(self._clock.now().timestamp()))

    def verify_email_intake(self, raw_body: bytes, signature: str | None, timestamp: str | None) -> None:
        """Verify an inbound email-intake webhook (invoices arriving by email).

        This endpoint creates invoices from untrusted input, so an unsigned or
        stale request is rejected outright -- otherwise anyone could inject
        fraudulent invoices into the AP queue.
        """
        secret = self._settings.email_intake_signing_secret
        if not secret:
            raise WebhookSignatureError("email intake signing secret is not configured")
        verify_signature(secret, raw_body, signature, timestamp, tolerance_seconds=300,
                         now=int(self._clock.now().timestamp()))

    # ------------------------------------------------------------------ #
    # Accounting sync
    # ------------------------------------------------------------------ #
    async def sync_accounting(self, tenant_id: str, invoice_id: str, payload: dict) -> DeliveryResult:
        """Push a posted invoice to the accounting system (idempotent)."""
        body = {"external_id": invoice_id, "tenant": tenant_id, **payload}
        url = self._settings.accounting_sync_url
        if self.sandbox or not url:
            self._record("accounting", "upsert_bill", url or "sandbox://accounting", body)
            return DeliveryResult(ok=True, detail="recorded in sandbox", sandbox=True)

        api_key = self._settings.accounting_sync_api_key
        if not api_key:
            raise IntegrationAuthError("accounting API key is not configured")

        async def attempt(_: int) -> DeliveryResult:
            async def call() -> DeliveryResult:
                response = await self._client.post(
                    url, json=body,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        # Idempotency key so a retry cannot post the bill twice.
                        "Idempotency-Key": f"invoice:{invoice_id}",
                        "Content-Type": "application/json",
                    },
                )
                if response.status_code in (401, 403):
                    raise IntegrationAuthError(f"accounting auth rejected ({response.status_code})")
                if response.status_code >= 500:
                    raise IntegrationError(f"accounting {response.status_code}")
                if response.status_code >= 400:
                    # 4xx is our fault; retrying will not help.
                    return DeliveryResult(ok=False, status_code=response.status_code,
                                          detail=response.text[:300])
                return DeliveryResult(ok=True, status_code=response.status_code)

            return await self._breaker("accounting").call(call)

        try:
            return await retry_async(attempt, policy=self._retry)
        except (httpx.HTTPError, IntegrationError) as exc:
            return DeliveryResult(ok=False, detail=str(exc)[:300])

    # ------------------------------------------------------------------ #
    # Outbound webhooks
    # ------------------------------------------------------------------ #
    async def deliver_webhook(self, tenant_id: str, payload: dict) -> DeliveryResult:
        """Emit a signed event webhook to a customer endpoint."""
        target = payload.get("target_url")
        event = {
            "id": new_id("evt"),
            "type": payload.get("event_type", "invoice.updated"),
            "tenant_id": tenant_id,
            "created_at": self._clock.now().isoformat(),
            "data": payload.get("data", {}),
        }
        raw = json.dumps(event, separators=(",", ":"), default=str).encode()
        signed = sign_outbound(self._settings.outbound_webhook_signing_secret, raw,
                               now=int(self._clock.now().timestamp()))

        if self.sandbox or not target:
            self._record("webhook", event["type"], target or "sandbox://webhook",
                         {"headers": signed.headers, "event": event})
            return DeliveryResult(ok=True, detail="recorded in sandbox", sandbox=True)

        async def attempt(_: int) -> DeliveryResult:
            async def call() -> DeliveryResult:
                response = await self._client.post(target, content=signed.body, headers=signed.headers)
                if response.status_code >= 500:
                    raise IntegrationError(f"webhook target returned {response.status_code}")
                return DeliveryResult(ok=response.status_code < 400, status_code=response.status_code)

            return await self._breaker(f"webhook:{target}").call(call)

        try:
            return await retry_async(attempt, policy=self._retry)
        except (httpx.HTTPError, IntegrationError) as exc:
            return DeliveryResult(ok=False, detail=str(exc)[:300])

    # ------------------------------------------------------------------ #
    async def verify(self, kind: str) -> DeliveryResult:
        """Probe a connector's credentials. Only this can mark it connected."""
        if self.sandbox:
            return DeliveryResult(ok=False, detail="sandbox mode: no live credentials configured",
                                  sandbox=True)
        if kind == "slack":
            return await self._slack_post("auth.test", {})
        if kind == "accounting":
            return await self.sync_accounting("verify", "verify", {"probe": True})
        return DeliveryResult(ok=False, detail=f"unknown connector '{kind}'")

    def status(self) -> list[dict[str, Any]]:
        """What the settings page shows. Honest about what is configured."""
        return [
            {"kind": "slack", "configured": bool(self._settings.slack_bot_token),
             "signing_secret_set": bool(self._settings.slack_signing_secret),
             "mode": "sandbox" if self.sandbox else "live"},
            {"kind": "email_intake", "configured": bool(self._settings.email_intake_signing_secret),
             "signing_secret_set": bool(self._settings.email_intake_signing_secret),
             "mode": "sandbox" if self.sandbox else "live"},
            {"kind": "accounting", "configured": bool(self._settings.accounting_sync_url),
             "signing_secret_set": bool(self._settings.accounting_sync_api_key),
             "mode": "sandbox" if self.sandbox else "live"},
            {"kind": "webhooks", "configured": True,
             "signing_secret_set": self._settings.outbound_webhook_signing_secret != "dev-only-insecure-change-me",
             "mode": "sandbox" if self.sandbox else "live"},
        ]

    async def aclose(self) -> None:
        await self._client.aclose()

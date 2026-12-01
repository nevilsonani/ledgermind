"""Inbound webhooks: invoices arriving by email, and Slack approval callbacks.

These are the only unauthenticated write paths in the system, so they are the
most carefully gated. Three controls apply to every request here:

1. **Signature verification over the raw body.** The body is read as bytes and
   verified *before* it is parsed. Verifying a re-serialised payload is a
   classic mistake -- JSON round-tripping changes whitespace and key order, so
   the recomputed MAC no longer matches what the sender signed.
2. **A timestamp window.** A valid-but-old request is rejected, which is what
   stops a captured call being replayed tomorrow.
3. **Exactly-once processing.** Providers retry on timeout. The provider's own
   event id is claimed in a uniquely-indexed table, so a redelivery returns
   the original result instead of creating a second invoice or approving twice.

If no signing secret is configured, these endpoints refuse every request.
Accepting unsigned input here would let anyone inject invoices into AP.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Header, Request

from ledgermind.api.dependencies import ContainerDep
from ledgermind.api.schemas.common import Schema
from ledgermind.core.errors import NotFoundError, ValidationError
from ledgermind.core.logging import get_logger
from ledgermind.domain.identity.models import Principal, Role, Scope

log = get_logger(__name__)

router = APIRouter(prefix="/webhooks", tags=["webhooks"])

# The signer is a machine, not a person. It gets exactly the scopes needed to
# create an invoice and nothing else -- no approval, no payment execution.
_INTAKE_SCOPES = frozenset({Scope.INVOICES_READ, Scope.INVOICES_WRITE, Scope.VENDORS_READ})


class WebhookAck(Schema):
    ok: bool = True
    status: str
    invoice_id: str | None = None
    duplicate: bool = False


@router.post("/email-intake/{tenant_slug}", response_model=WebhookAck,
             summary="Create an invoice from an inbound email")
async def email_intake(
    tenant_slug: str,
    request: Request,
    container: ContainerDep,
    x_ledgermind_signature: Annotated[str | None, Header()] = None,
    x_ledgermind_timestamp: Annotated[str | None, Header()] = None,
) -> WebhookAck:
    raw = await request.body()
    container.integrations.verify_email_intake(raw, x_ledgermind_signature, x_ledgermind_timestamp)

    payload = _parse_json(raw)
    event_id = str(payload.get("event_id") or "").strip()
    document = str(payload.get("text") or payload.get("body") or "").strip()
    if not event_id:
        raise ValidationError("event_id is required so a redelivery can be de-duplicated")
    if not document:
        raise ValidationError("the email body is empty; nothing to extract")

    async with container.uow_factory() as uow:
        tenant = await uow.identity.get_tenant_by_slug(tenant_slug)
        if tenant is None:
            raise NotFoundError("unknown workspace")
        first_time = await uow.inbound.claim(tenant.id, "email_intake", event_id)
        if not first_time:
            existing = await uow.inbound.resolve(tenant.id, "email_intake", event_id)
            log.info("duplicate email intake ignored", extra={"event_id": event_id})
            return WebhookAck(status="already_processed", invoice_id=existing, duplicate=True)

    principal = Principal(
        id=f"integration:email_intake:{tenant.id}", tenant_id=tenant.id, kind="integration",
        role=Role.AP_CLERK, display_name="email intake", granted_scopes=_INTAKE_SCOPES,
        is_service=True,
    )
    result = await container.invoice_service.ingest(
        principal, document_text=document, source="email",
        source_reference=str(payload.get("from") or payload.get("subject") or event_id)[:200],
        process_now=True,
    )

    async with container.uow_factory() as uow:
        await uow.inbound.attach_result(tenant.id, "email_intake", event_id,
                                               result.invoice.id)

    return WebhookAck(
        status=result.decision.outcome.value if result.decision else "queued",
        invoice_id=result.invoice.id,
        duplicate=not result.created,
    )


@router.post("/slack/interactive", response_model=WebhookAck,
             summary="Handle a Slack approve/reject button")
async def slack_interactive(
    request: Request,
    container: ContainerDep,
    x_slack_signature: Annotated[str | None, Header()] = None,
    x_slack_request_timestamp: Annotated[str | None, Header()] = None,
) -> WebhookAck:
    """Approvals from Slack still go through the full approval service.

    A button press is only a transport. It resolves to the real user, and the
    same role, limit and segregation-of-duties checks apply as on the web --
    otherwise Slack would be a way around the controls.
    """
    raw = await request.body()
    container.integrations.verify_slack_request(raw, x_slack_signature, x_slack_request_timestamp)

    payload = _parse_json(raw)
    action = str(payload.get("action") or "").strip().lower()
    approval_id = str(payload.get("approval_id") or "").strip()
    user_email = str(payload.get("user_email") or "").strip().lower()
    event_id = str(payload.get("event_id") or approval_id).strip()
    if action not in ("approve", "reject"):
        raise ValidationError("action must be 'approve' or 'reject'")
    if not approval_id or not user_email:
        raise ValidationError("approval_id and user_email are required")

    async with container.uow_factory() as uow:
        user = await uow.identity.get_user_by_email(user_email)
        if user is None or not user.is_active:
            raise NotFoundError("that Slack user is not a member of this workspace")
        first_time = await uow.inbound.claim(user.tenant_id, "slack", f"{event_id}:{action}")
        if not first_time:
            return WebhookAck(status="already_processed", duplicate=True)

    approval = await container.approval_service.decide(
        user.to_principal(), approval_id, approve=(action == "approve"),
        note=f"via Slack by {user_email}")
    return WebhookAck(status=approval.status.value, invoice_id=approval.invoice_id)


def _parse_json(raw: bytes) -> dict:
    import json

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationError("body must be UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise ValidationError("body must be a JSON object")
    return payload

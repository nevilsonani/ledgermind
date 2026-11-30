"""HMAC webhook signatures -- inbound verification and outbound signing.

Ledgermind both *receives* webhooks (invoices arriving from an email-intake
provider, Slack approval actions) and *emits* them (invoice.approved,
payment.settled to a customer's systems). Both directions need real signature
handling, because an unauthenticated invoice-intake endpoint is a direct route
to injecting fraudulent invoices.

Implements the scheme used by Slack/Stripe-style providers:

    signature = HMAC_SHA256(secret, f"{version}:{timestamp}:{raw_body}")

with two defences that matter:

* **constant-time comparison** -- a byte-wise `==` leaks the signature through
  timing and lets an attacker forge one byte at a time;
* **timestamp tolerance** -- without it, a valid request captured once can be
  replayed forever. Bodies are verified as *raw bytes*, never re-serialised
  JSON, because re-encoding changes the bytes and breaks the signature.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass

from ledgermind.core.errors import WebhookSignatureError

SIGNATURE_VERSION = "v1"
DEFAULT_TOLERANCE_SECONDS = 300  # 5 minutes, the common industry default


def _as_bytes(body: bytes | str) -> bytes:
    """Accept str for ergonomics, but always sign the exact bytes.

    Inbound verification must pass the *raw* request body; re-serialising JSON
    changes the bytes and breaks an otherwise valid signature.
    """
    return body if isinstance(body, bytes) else body.encode("utf-8")


def compute_signature(secret: str, raw_body: bytes | str, timestamp: int | str, *, version: str = SIGNATURE_VERSION) -> str:
    base = f"{version}:{timestamp}:".encode() + _as_bytes(raw_body)
    digest = hmac.new(secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
    return f"{version}={digest}"


def verify_signature(
    secret: str,
    raw_body: bytes | str,
    signature_header: str | None,
    timestamp_header: str | None,
    *,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
    now: int | None = None,
) -> None:
    """Raise :class:`WebhookSignatureError` unless the request is authentic and fresh."""
    if not secret:
        raise WebhookSignatureError("webhook signing secret is not configured")
    if not signature_header or not timestamp_header:
        raise WebhookSignatureError("missing signature or timestamp header")

    try:
        ts = int(timestamp_header)
    except (TypeError, ValueError) as exc:
        raise WebhookSignatureError("invalid timestamp header") from exc

    current = now if now is not None else int(time.time())
    if abs(current - ts) > tolerance_seconds:
        # Replay defence: an old (or far-future) request is rejected even if the
        # signature is cryptographically valid.
        raise WebhookSignatureError("timestamp outside tolerance window", details={"skew_seconds": abs(current - ts)})

    expected = compute_signature(secret, raw_body, ts)
    if not hmac.compare_digest(expected, signature_header.strip()):
        raise WebhookSignatureError("signature mismatch")


@dataclass(frozen=True, slots=True)
class SignedRequest:
    headers: dict[str, str]
    body: bytes


def sign_outbound(secret: str, raw_body: bytes | str, *, now: int | None = None) -> SignedRequest:
    """Produce the headers for an outbound webhook we emit to a customer."""
    ts = now if now is not None else int(time.time())
    return SignedRequest(
        headers={
            "X-Ledgermind-Timestamp": str(ts),
            "X-Ledgermind-Signature": compute_signature(secret, raw_body, ts),
            "Content-Type": "application/json",
        },
        body=_as_bytes(raw_body),
    )

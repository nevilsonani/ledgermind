# Integration guide

## What "connected" means here

A connector is reported as working only after a live call with real credentials has
succeeded. There are three distinct states, and the API says which one it is in:

| State | `configured` | `mode` | What it means |
|---|---|---|---|
| Not configured | `false` | `sandbox` | No credentials. Calls are refused, not faked. |
| Sandbox | varies | `sandbox` | Outbound calls go to an in-process mock. Nothing leaves the machine. |
| Live | `true` | `live` | Real credentials, real requests. |

```bash
curl -s $API/api/v1/integrations -H "Authorization: Bearer $TOKEN" | jq
```

```json
[
  { "kind": "slack",        "configured": false, "signing_secret_set": false, "mode": "sandbox" },
  { "kind": "email_intake", "configured": false, "signing_secret_set": false, "mode": "sandbox" },
  { "kind": "accounting",   "configured": false, "signing_secret_set": false, "mode": "sandbox" },
  { "kind": "webhooks",     "configured": true,  "signing_secret_set": false, "mode": "sandbox" }
]
```

And `verify` makes an actual call:

```bash
curl -s -X POST $API/api/v1/integrations/slack/verify -H "Authorization: Bearer $TOKEN" | jq
```

```json
{ "kind": "slack", "ok": false, "status_code": null,
  "detail": "sandbox mode: no live credentials configured", "sandbox": true }
```

That response is the point. A green tick meaning "we have a code path for this" is
worse than no tick, because it is a claim someone will rely on. Until a real request
returns success, this endpoint says `ok: false` and names the reason.

**As shipped, no integration is configured.** The platform is fully functional
without any of them.

---

## Inbound webhooks

Two endpoints accept unauthenticated requests, so they carry the strongest
verification in the system.

### The signature scheme

Sign `v1:{timestamp}:{raw_body}` with HMAC-SHA256 and the shared secret:

```
X-Ledgermind-Signature: v1=<hex digest>
X-Ledgermind-Timestamp: <unix seconds>
```

Three properties, each defeating a specific attack:

1. **The signature covers the raw bytes**, and is verified before the body is
   parsed. Verifying a re-serialised payload is a classic mistake — JSON
   round-tripping changes whitespace and key order, so the recomputed MAC no longer
   matches what the sender signed, and the usual "fix" is to stop checking.
2. **The timestamp is inside the signed string.** An attacker holding a captured
   request cannot refresh it by editing the timestamp header; they would need the
   secret to re-sign.
3. **A ±300 second window.** A valid-but-old request is rejected, so a captured
   call does not work tomorrow.

Comparison is constant-time.

**With no signing secret configured, every request is refused.** An unsigned intake
endpoint would let anyone inject invoices into accounts payable.

Reference implementation:

```python
import hashlib, hmac, json, time, requests

SECRET = "your-intake-signing-secret"
body = json.dumps({"event_id": "msg-20260203-001",
                   "from": "ap@northwind.example",
                   "subject": "Invoice INV-2026-00417",
                   "text": "Remit To: Northwind…\nTotal Due: $600.00\n"}).encode()
ts = str(int(time.time()))
sig = hmac.new(SECRET.encode(), f"v1:{ts}:".encode() + body, hashlib.sha256).hexdigest()

requests.post(
    "https://ap.example.com/api/v1/webhooks/email-intake/acme",
    data=body,
    headers={"Content-Type": "application/json",
             "X-Ledgermind-Signature": f"v1={sig}",
             "X-Ledgermind-Timestamp": ts},
)
```

### `POST /webhooks/email-intake/{tenant_slug}`

Creates an invoice from an inbound email and runs the pipeline.

| Field | Required | Notes |
|---|---|---|
| `event_id` | yes | The provider's own id. Used for exactly-once processing. |
| `text` or `body` | yes | The document text. |
| `from` / `subject` | no | Stored as the source reference. |

```json
{ "ok": true, "status": "auto_approved", "invoice_id": "inv_01M8R…", "duplicate": false }
```

A redelivery returns the **original** invoice id:

```json
{ "ok": true, "status": "already_processed", "invoice_id": "inv_01M8R…", "duplicate": true }
```

The signer runs as a constrained integration principal — `invoices:read`,
`invoices:write`, `vendors:read` and nothing else. No approval, no payment
execution. A compromised intake secret can inject invoices, which is bad; it cannot
pay them, which is what matters.

### `POST /webhooks/slack/interactive`

Handles an approve/reject button. Uses Slack's own header names
(`X-Slack-Signature`, `X-Slack-Request-Timestamp`).

| Field | Required |
|---|---|
| `event_id` | yes |
| `action` | yes — `approve` or `reject` |
| `approval_id` | yes |
| `user_email` | yes |

The button press is **only a transport**. It resolves to the real user, and the
same role, approval-limit and segregation-of-duties checks apply as on the web —
otherwise Slack would be a way around the controls. A Slack user who is not a
workspace member gets a 404.

### Verified behaviour

From `tests/api` and a live signed run:

| Case | Result |
|---|---|
| Correctly signed intake | 200, invoice created, decision returned |
| Redelivery of the same `event_id` | 200, `already_processed`, original id |
| Body altered after signing | 401 `invalid_webhook_signature` |
| Timestamp older than the window | 401 `invalid_webhook_signature` |
| Timestamp in the future | 401 `invalid_webhook_signature` |
| Wrong secret | 401 |
| Missing signature or timestamp header | 401 |
| No secret configured | 401 — fails closed |
| Slack approve, correctly signed | 200, approval decided through the full control path |
| Slack replay | 200, `already_processed`, nothing decided twice |

---

## Outbound integrations

### Slack notifications

```bash
LEDGERMIND_SLACK_BOT_TOKEN=xoxb-…
LEDGERMIND_SLACK_SIGNING_SECRET=…
LEDGERMIND_INTEGRATION_SANDBOX=false
```

When an invoice routes for approval, a `notify_approver` job posts to
`#ap-approvals`. Delivery runs through the resilience stack: bounded retries with
jittered backoff, a circuit breaker, and a token bucket. A 401 is *not* retried —
a rejected token will be rejected again, and the retries only delay the real error
reaching someone who can fix it.

### Accounting sync

```bash
LEDGERMIND_ACCOUNTING_SYNC_URL=https://erp.example.com/api/bills
LEDGERMIND_ACCOUNTING_SYNC_API_KEY=…
LEDGERMIND_INTEGRATION_SANDBOX=false
```

Posts a posted invoice to the accounting system, keyed by the invoice id so the
receiver can deduplicate. `POST /integrations/accounting/verify` sends a probe
request and reports what actually came back.

### Outbound webhooks

Events we send are signed with the same scheme receivers verify:

```
X-Ledgermind-Signature: v1=<hex>
X-Ledgermind-Timestamp: <unix seconds>
```

```bash
LEDGERMIND_OUTBOUND_WEBHOOK_SIGNING_SECRET=<32+ random bytes>
```

Verify on your side exactly as described above — over the raw body, with the
timestamp inside the signed string, in constant time, inside a tolerance window.

Attempts and responses are recorded in `webhook_deliveries`.

---

## Sandbox mode

`LEDGERMIND_INTEGRATION_SANDBOX=true` (the default) routes every outbound call to
an in-process mock that records the attempt instead of making it. This is what lets
the full invoice-to-pay flow, including notifications and accounting sync, run in
a test or a demo with no network access at all — and the recorded calls are
assertable, so tests can check *that* a notification would have been sent without
sending one.

`verify` always returns `ok: false` in sandbox mode. Sandbox is explicitly not a
claim that anything works.

---

## Adding a connector

1. Add a method to `IntegrationService`. Wrap the call in
   `retry_async(..., policy=...)` and the service's circuit breaker; classify
   errors so auth failures are not retried.
2. Extend `status()` with an honest `configured` flag, derived from whether real
   credentials are present.
3. Extend `verify()` to make a *real* call and return a `DeliveryResult`. If it
   cannot genuinely verify, return `ok: false` with the reason — do not return
   `ok: true` because the configuration looks plausible.
4. Add a `JobType` and a dispatcher handler if the work should be durable and
   retryable rather than inline.
5. For an inbound endpoint: verify the signature over the raw body *before*
   parsing, claim the provider's event id in `inbound_events` for exactly-once
   processing, and give the integration principal the narrowest scopes that let it
   do its job.

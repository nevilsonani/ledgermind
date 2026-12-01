# API documentation

Base URL `/api/v1`. Interactive docs at `/docs`; the OpenAPI document is served at
`/openapi.json` and can be dumped with `ledgermind openapi --out openapi.json`.

36 paths, 44 operations.

---

## Authentication

Two credentials, and nothing else.

**Bearer token** — interactive sessions.
```http
Authorization: Bearer eyJhbGciOiJIUzI1NiIs…
```
From `POST /auth/login`. Access tokens last 30 minutes by default; rotate with
`POST /auth/refresh`.

**API key** — service integrations.
```http
X-API-Key: lm_a1b2c3d4_<secret>
```
From `POST /auth/api-keys`. Shown exactly once; only a hash is stored.

Both resolve to the same `Principal`, so every downstream check — scopes, tenant,
approval limit, segregation of duties — applies identically regardless of how the
caller arrived.

### Scopes

| Scope | Grants |
|---|---|
| `org:read` / `org:write` | Workspace settings, team listing / worker control |
| `users:manage` | Add members |
| `apikeys:manage` | Mint and revoke API keys |
| `vendors:read` / `vendors:write` | Vendor master |
| `vendors:bank_read` | Decrypt bank details (separately audited) |
| `po:read` / `po:write` | Purchase orders and goods receipts |
| `invoices:read` / `invoices:write` | Read / submit and reprocess |
| `invoices:code` | Correct extracted fields and assign GL coding |
| `invoices:approve` | Approve or reject |
| `invoices:override` | Approve an invoice sitting on an exception |
| `payments:read` / `payments:execute` | Read / schedule payments |
| `policy:read` / `policy:write` | Spend policy |
| `agent:use` / `agent:act` | Use the copilot / let it take write actions |
| `integrations:read` / `integrations:manage` | Connector status / verification |
| `audit:read` | The audit log |
| `analytics:read` | The dashboard |

Role defaults are in `domain/identity/models.py`. The separation that matters:
`invoices:write` (data entry), `invoices:approve` (authorisation) and
`payments:execute` (money movement) are three different scopes, and an AP clerk
holds only the first.

---

## Conventions

### Money

Never a float. Every amount crosses the wire as:

```json
{ "minor": 123456, "currency": "USD", "major": "1234.56", "display": "1234.56 USD" }
```

`minor` is authoritative. `major` is an exact decimal string. The minor-unit
exponent is per currency, so a JPY amount of `500` means ¥500, not ¥5.

### Errors

One envelope, always:

```json
{
  "error": {
    "code": "segregation_of_duties",
    "message": "segregation of duties: you created or coded this invoice",
    "details": { "approval_id": "apr_01M8R…" },
    "correlation_id": "corr_01M8R…"
  }
}
```

`code` is stable and safe to branch on. `correlation_id` is also returned in the
`X-Correlation-ID` header and appears on every related log line.

| Status | Codes |
|---|---|
| 401 | `unauthenticated` |
| 403 | `permission_denied`, `segregation_of_duties`, `tenant_isolation_violation`, `approval_required` |
| 404 | `not_found` |
| 409 | `conflict`, `duplicate`, `illegal_state_transition`, `optimistic_concurrency` |
| 413 | `payload_too_large` |
| 422 | `validation_error`, `policy_violation`, `match_exception`, `low_confidence` |
| 429 | `rate_limited` (carries `Retry-After`) |
| 502/503/504 | `integration_error`, `ai_provider_error`, `circuit_open`, `ai_timeout` |

A cross-tenant read returns **404, not 403** — a different error for "exists but not
yours" would confirm which ids are real.

### Pagination

`?limit=` (1–200, default 50) and `?offset=`.

```json
{ "items": [ … ], "count": 25, "limit": 25, "offset": 0, "has_more": true }
```

### Idempotency

Money-moving `POST`s accept `Idempotency-Key`. A retry returns the original result
with `created: false` rather than an error — a client that lost the response needs
the payment, not a 409.

### Correlation

Send `X-Correlation-ID` to have a trace span service hops; it is echoed back. The
value is length-capped and charset-restricted before use, since it reaches every
log line for the request.

---

## Endpoints

### System

| | |
|---|---|
| `GET /health` | Liveness. Touches no dependency, so a slow database makes the container wait rather than get killed. |
| `GET /ready` | Readiness. Checks the database, reports the AI provider, integration mode and configuration problems. |

### Auth — `/api/v1/auth`

| | |
|---|---|
| `POST /register` | Create a workspace and its owner. Returns tokens. |
| `POST /login` | Exchange credentials for tokens. |
| `POST /refresh` | Rotate an access token. A refresh token is not accepted where an access token is. |
| `GET /me` | The caller's identity and **effective** scopes. |
| `POST /password` | Change your own password. Bumps the token version, revoking every existing session. |
| `GET /users` · `POST /users` | List / add members. Cannot grant a role above your own. |
| `GET /api-keys` · `POST /api-keys` · `DELETE /api-keys/{id}` | Manage keys. The secret is returned once. |

### Invoices — `/api/v1/invoices`

| | |
|---|---|
| `POST ""` | **The front door.** Submit a document; get the decision back in the same response. |
| `GET ""` | List or search. Filters: `status`, `vendor_id`, `search`. |
| `GET /exceptions` | The exception queue. |
| `GET /needs-review` | Low-confidence extractions awaiting human keying. |
| `GET /{id}` | Full detail: extraction with per-field confidence, match breakdown, risk flags, source document. |
| `PATCH /{id}` | Correct extracted fields; optionally re-run the pipeline. |
| `POST /{id}/reprocess` | Re-run match, policy and risk without changing data. |
| `POST /{id}/reject` | Reject, with a reason. |

### Procurement — `/api/v1/purchase-orders`

| | |
|---|---|
| `POST ""` · `GET ""` · `GET /{id}` | Purchase orders. `requires_receipt: false` for services (two-way match). |
| `POST /{id}/receipts` · `GET /{id}/receipts` | Deliveries. A line not on the PO is refused. |

### Vendors — `/api/v1/vendors`

| | |
|---|---|
| `POST ""` · `GET ""` · `GET /{id}` | Vendor master. A near-duplicate name is refused (409). |
| `PUT /{id}/bank` | Change bank details. Puts the vendor **on hold** and blocks payment. |
| `POST /{id}/bank/verify` | Release the hold. **Four-eyes:** the person who made the change cannot verify it (409). |
| `GET /{id}/bank/reveal` | Decrypt. Requires `vendors:bank_read`; the read is audited. |

### Approvals — `/api/v1/approvals`

| | |
|---|---|
| `GET ""` | Pending approvals. Each carries `can_i_approve` and `blocked_reason` for *this* caller. |
| `POST /{id}/decide` | Approve or reject, with a note. |

### Payments — `/api/v1/payments`

| | |
|---|---|
| `POST ""` | Schedule an approved invoice. Idempotent. |
| `GET ""` | The payment register. |

### Copilot — `/api/v1/agent`

| | |
|---|---|
| `GET /tools` | Tools **this caller** may use. |
| `POST /ask` | Ask. Write actions come back as a proposal with a `confirm_token`. |

### Operations

| | |
|---|---|
| `GET /api/v1/dashboard` | Touchless rate, open payable, exceptions, approvals, cash forecast, queue depth. |
| `GET /api/v1/audit` | The audit log. Filters: `action`, `resource_id`. Requires `audit:read`. |
| `GET /api/v1/integrations` | Honest connector status. |
| `POST /api/v1/integrations/{kind}/verify` | Make a real call and report the result. |
| `POST /api/v1/jobs/tick` | Drain the queue once. Admin only. |

### Webhooks — `/api/v1/webhooks`

Unauthenticated, but signature-verified. See [INTEGRATION_GUIDE.md](INTEGRATION_GUIDE.md).

| | |
|---|---|
| `POST /email-intake/{tenant_slug}` | Create an invoice from an inbound email. |
| `POST /slack/interactive` | Handle a Slack approve/reject button. |

---

## Worked example: submit, approve, pay

```bash
API=http://localhost:8000

TOKEN=$(curl -s -X POST $API/api/v1/auth/login \
  -H 'Content-Type: application/json' \
  -d '{"email":"clerk@acme.example","password":"Gl4cier-Rhythm-Vault-2026"}' \
  | jq -r .access_token)
```

**1 — Submit.** The decision comes back with the invoice.

```bash
curl -s -X POST $API/api/v1/invoices \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"document_text":"Remit To: Northwind Industrial Supply Co.\n\nINVOICE\n\nInvoice Number: INV-2026-00999\nInvoice Date: 2026-02-03\nPurchase Order #: PO-88213\n\nDescription        Qty   Unit Price   Amount\nStainless bolts    100        1.20     120.00\n\nTotal Due: $120.00\n"}' | jq '{
    status: .invoice.status,
    outcome: .decision.outcome,
    reasons: .decision.reasons,
    total: .invoice.total.display
  }'
```

```json
{
  "status": "approved",
  "outcome": "auto_approved",
  "reasons": [
    "Extracted 5 fields at 95% confidence.",
    "amount 120.00 USD within auto-approval ceiling 1000.00 USD",
    "clean three-way match, approved vendor, no risk flags, confident extraction"
  ],
  "total": "120.00 USD"
}
```

**2 — When it needs a human,** the approval says whether *you* may act:

```bash
APPROVER=$(curl -s -X POST $API/api/v1/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"approver@acme.example","password":"Gl4cier-Rhythm-Vault-2026"}' | jq -r .access_token)

curl -s "$API/api/v1/approvals?mine_only=true" -H "Authorization: Bearer $APPROVER" \
  | jq '.items[0] | {amount: .amount.display, reason, can_i_approve, blocked_reason}'
```

```bash
curl -s -X POST $API/api/v1/approvals/apr_01M8R…/decide \
  -H "Authorization: Bearer $APPROVER" -H 'Content-Type: application/json' \
  -d '{"approve":true,"note":"price rise agreed with procurement"}' | jq '{status, decided_by}'
```

**3 — Schedule the payment,** safely retryable:

```bash
curl -s -X POST $API/api/v1/payments \
  -H "Authorization: Bearer $APPROVER" \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: run-2026-02-03-001' \
  -d '{"invoice_id":"inv_01M8R…"}' | jq '{created, amount: .payment.amount.display, scheduled: .payment.scheduled_date}'
```

Send it twice and the second returns `"created": false` with the same payment id.

---

## What a refusal looks like

A clerk trying to approve:

```json
{ "error": { "code": "permission_denied",
             "message": "missing required permission",
             "details": { "required": ["invoices:approve"], "role": "ap_clerk" } } }
```

Approving your own entry, at any rank:

```json
{ "error": { "code": "segregation_of_duties",
             "message": "segregation of duties: you created or coded this invoice" } }
```

Paying something unapproved:

```json
{ "error": { "code": "policy_violation",
             "message": "only approved invoices can be paid (this one is exception)",
             "details": { "invoice_id": "inv_01M8R…", "status": "exception" } } }
```

Paying a vendor whose bank details changed:

```json
{ "error": { "code": "policy_violation",
             "message": "vendor is on_hold; payments are blocked pending bank-change re-verification",
             "details": { "vendor_id": "ven_01M8R…", "status": "on_hold" } } }
```

---

## Rate limits

| Bucket | Default | Keyed by |
|---|---|---|
| General API | 600/min, burst 120 | A digest of the credential (never the raw token) |
| Auth endpoints | 12/min | Client IP |

A 429 carries `Retry-After` and `details.retry_after_seconds`.

The auth bucket is far tighter because that is where password guessing happens and
a human logs in a handful of times a day. The limiter is in-process, which is
correct for a single instance and honest about its limit: behind N replicas each
enforces its own share. Set `LEDGERMIND_REDIS_URL` to move the counters.

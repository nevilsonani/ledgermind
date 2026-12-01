# System architecture

## The shape of the problem

An AP platform is a decision engine wrapped in a workflow. Most of the code is not
about reading documents — it is about being able to say, months later, *why* a
particular payment was released and who was accountable. That requirement drives
almost every structural choice here:

- the decision logic is **pure**, so it can be exercised exhaustively and cheaply;
- the decision's **reasons** are first-class data, not log output;
- the authority to act is enforced in the **domain**, not at the edge;
- the pipeline is **durable**, because a half-processed invoice is worse than an
  unprocessed one.

---

## Layers

```
┌────────────────────────────────────────────────────────────────┐
│  api/            HTTP. Routes, DTOs, middleware.               │
│                  Translates HTTP ⇄ service calls. No rules.    │
├────────────────────────────────────────────────────────────────┤
│  application/    Orchestration. Services, the pipeline, the    │
│                  copilot. Composes domain operations into      │
│                  transactions and emits audit events.          │
├────────────────────────────────────────────────────────────────┤
│  domain/         Pure business rules. Aggregates, value        │
│                  objects, state machines, the match/policy/    │
│                  risk engines. No IO. No framework imports.    │
├────────────────────────────────────────────────────────────────┤
│  infrastructure/ Adapters. ORM and repositories, crypto, AI    │
│                  providers, outbound integrations.             │
└────────────────────────────────────────────────────────────────┘
          core/   Shared primitives used by every layer:
                  Money, ids, clock, config, errors, context,
                  logging, redaction, resilience.
```

**The dependency rule:** arrows point inward. `api` depends on `application`, which
depends on `domain`. `infrastructure` implements ports that `application` defines.
Nothing in `domain` imports FastAPI, SQLAlchemy, or anything from the layers above.

Two concrete consequences:

1. `match_invoice(invoice, po, receipt, tolerance)` is a pure function. The 23
   tests covering its edges need no database, no fixtures and no mocks, and they
   run in 30 milliseconds. A tolerance boundary is cheap to pin down, so it is
   pinned down.
2. Swapping SQLite for PostgreSQL touches `infrastructure/db/base.py` and nothing
   else. The job queue's two dialect strategies live in one repository method.

---

## Bounded contexts

Eleven contexts, each owning its invariants:

| Context | Owns | Key invariant |
|---|---|---|
| **identity** | Tenants, users, API keys, principals | A principal's authority is role scopes ∩ explicit grants — a grant can only narrow |
| **vendors** | Vendor master, bank references | A bank *change* puts the vendor on hold; first-time entry does not |
| **procurement** | Purchase orders, goods receipts | A receipt line must reference a real PO line |
| **invoices** | The Invoice aggregate | Status moves only along declared transitions; lines reconcile to the total |
| **matching** | The three-way match | Over-billing is one-sided: being undercharged is not an exception |
| **policy** | Spend policy | Straight-through requires *every* condition; any doubt escalates |
| **risk** | Duplicate and fraud detection | Severity decides whether automation is withheld, not whether the invoice is rejected |
| **approvals** | Approval requests | You cannot approve what you entered, at any rank |
| **payments** | Payments and runs | Only an approved invoice, to a payable vendor, once |
| **workflow** | Durable jobs, audit events | A job is delivered to exactly one worker; the audit log is append-only |

---

## How a decision is made

`InvoiceProcessor.process` is the spine. It runs inside one unit of work, so the
invoice, the approval request, the queued follow-up jobs and the audit rows commit
together or not at all.

```
1. Extract
     Rules engine parses the document. Every field carries its own confidence.
     If a model is configured, its answer is reconciled against the rules:
     agreement raises confidence, disagreement lowers it and names the conflict.
     ↓
     confidence < floor, or any review reason  →  NEEDS_REVIEW, stop.
     ↓
2. Resolve the vendor
     Normalised-name lookup against the vendor master. An unmatched vendor is
     not fatal, but it caps confidence and feeds the policy check.
     ↓
3. Three-way match
     Load the PO by number and its receipts. Compare line by line:
       · billed unit price vs the agreed PO price, within price tolerance
       · billed quantity vs ordered (plus prior billings)
       · billed quantity vs received      ← the leg that catches phantom goods
       · line amount vs price × quantity
       · header total vs the PO total
     Each comparison is one-sided — an *overcharge* is an exception; a discount
     is not. Results are recorded per line, so the approver sees which line.
     ↓
4. Assess risk
     Against the vendor's recent invoices and payment history:
       · exact duplicate (normalised invoice number, same vendor)   CRITICAL
       · fuzzy duplicate (same vendor, same amount, near date)      HIGH
       · unverified vendor bank change                              CRITICAL
       · large first payment to a brand-new vendor                  HIGH
       · amount far outside this vendor's history                   MEDIUM
       · the same PO billed more than once                          MEDIUM
       · an amount sitting just under an approval threshold         LOW
     ↓
     exact duplicate  →  REJECTED, naming the original. Stop.
     ↓
5. Evaluate policy
     BLOCKED           unapproved vendor, blocked GL code, or large spend with no PO
     STRAIGHT_THROUGH  within ceiling AND approved vendor AND clean match
                       AND no blocking risk AND confident extraction
     REQUIRES_APPROVAL everything else, with the required role from the tier table
     ↓
6. Decide and record
     Auto-approved      → APPROVED, approver recorded as "system:auto"
     Needs a human      → EXCEPTION (a match/risk problem) or PENDING_APPROVAL
                          (merely above the ceiling), and an approval request is
                          raised carrying the reasons and the SoD exclusions
     Blocked            → EXCEPTION with the violations named
     ↓
     Every branch writes an audit event and the narrated reasons onto the invoice.
```

The distinction between `EXCEPTION` and `PENDING_APPROVAL` matters operationally:
one means *something is wrong*, the other means *this is simply large*. Collapsing
them would make the exception queue useless.

---

## The request path

```
HTTP
 │
 ├─ CorrelationMiddleware     correlation id (reused from X-Correlation-ID,
 │                            length-capped and charset-restricted), bound into
 │                            the ambient context for the request's lifetime
 ├─ SecurityHeadersMiddleware nosniff, DENY, no-store, CSP
 ├─ CORSMiddleware            exact-origin allowlist, credentials off
 ├─ BodySizeLimitMiddleware   declared *and* actual body size capped
 ├─ RateLimitMiddleware       token bucket; auth endpoints far tighter
 │
 ├─ Dependencies              resolve the principal from Bearer JWT or X-API-Key,
 │                            re-bind the context with actor + tenant,
 │                            assert the route's declared scopes
 │
 ├─ Route                     translate DTO → service call
 │
 ├─ Service                   open a unit of work, re-check its own scopes,
 │                            call the domain, write the audit row, commit
 │
 └─ Error handlers            every failure → one envelope with a stable code
                              and the correlation id
```

Middleware order is deliberate. Correlation is outermost so a 429 or a 413 still
carries a correlation id. The rate limiter is innermost of the guards, so a
throttled request has already been size-checked.

**Authorisation is checked three times**, on purpose: the route declares the scopes
it needs, the service re-checks its own, and the domain enforces approval limits and
segregation of duties. A route wired with the wrong dependency is a bug, not a
privilege escalation.

---

## The job path

Follow-up work — notifications, accounting sync, payment execution — runs on a
durable queue rather than in the request.

```
enqueue ──▶ [ pending ] ──claim──▶ [ leased ] ──┬──▶ [ succeeded ]
               ▲                                │
               │                                ├──▶ [ pending ]  retry, backing off
               └────── lease expires ───────────┤
                                                └──▶ [ dead_letter ]  attempts exhausted
```

- **Claiming** is `SELECT … FOR UPDATE SKIP LOCKED` on PostgreSQL, and a guarded
  `UPDATE … WHERE status = 'pending'` checked by affected-row count on SQLite.
  Both give exactly-once delivery; the SQLite path is what makes the test suite
  able to prove it without a database server.
- **Leases, not locks.** A worker that dies has its lease expire and the job is
  offered to someone else. A lock held by a dead process is a job lost forever.
- **Idempotency at insert.** A unique key per job means a redelivered webhook
  cannot queue the same invoice twice, and the insert happens inside a SAVEPOINT so
  a rejected duplicate does not poison its transaction.
- **Bounded retries.** Exponential backoff capped at five minutes, then
  dead-letter — visible to an operator rather than retried forever.

The dispatcher owns the failure policy so handlers stay simple: a retryable error
goes back to the queue, a non-retryable one (bad data, policy violation) fails fast
toward the dead-letter queue instead of burning attempts on something that cannot
succeed.

---

## The AI layer

```
            ┌──────────────┐
            │  AIGateway   │  timeouts, retries with jitter, a circuit breaker,
            │              │  a token bucket, a response cache, cost accounting
            └──────┬───────┘
                   │  AIProvider (port)
        ┌──────────┴──────────┐
        ▼                     ▼
┌───────────────┐    ┌────────────────┐
│    offline    │    │   anthropic    │
│ deterministic │    │  real model,   │
│ rules + intent│    │  cross-checked │
│    router     │    │  against rules │
└───────────────┘    └────────────────┘
```

The gateway is where every reliability concern lives, so neither provider
re-implements retry logic and the circuit breaker protects the upstream as much as
us. Responses are schema-validated before they reach the application: a model that
returns prose where an object was required is a `MalformedAIOutputError`, not a
`KeyError` three layers up.

**Extraction is rules-first.** The offline provider is the default and the floor.
When a model is configured it runs alongside, and `_reconcile` compares them field
by field — agreement raises confidence, disagreement lowers it *and* records the
conflict as a review reason. There is no configuration in which a model is the sole
authority on an amount.

---

## The copilot

A permissioned, tool-calling agent with two properties that matter:

1. **It has no identity.** Every tool call runs under the caller's own principal,
   so the agent's reach is exactly the asker's reach. An instruction embedded in an
   invoice document cannot grant it anything the person does not already have.
2. **Sensitive tools propose, they do not execute.** Approving, holding a vendor or
   scheduling a payment returns a `proposed_action` with a `confirm_token`. The
   token encodes the tool *and its arguments*, so a confirmation cannot be replayed
   against a different amount or a different invoice.

Intent routing falls back to a deterministic rule-based router when no model is
configured, so the console's copilot works offline.

---

## Multi-tenancy

Row-level, with the tenant id on every tenant-owned table and on every query.

A cross-tenant read returns `None` → 404, never 403. A different error for "exists
but not yours" would confirm which ids are real, handing an attacker an inventory of
another tenant's data without reading any of it. This is asserted over HTTP with two
real workspaces in `tests/security/`.

---

## Observability

- **Structured logs.** One JSON object per line, with redaction applied in the
  formatter rather than at call sites — so a secret cannot leak through a log line
  someone forgot to sanitise.
- **Correlation everywhere.** One invoice's journey across the API, the queue and
  several workers is reconstructable from a single id, which is also returned in
  every error envelope.
- **`/health` vs `/ready`.** Liveness touches no dependency, so a slow database
  makes the container wait rather than get killed and restarted. Readiness checks
  the database and reports configuration problems.
- **The audit log is a product feature**, not a debug artefact: append-only,
  tenant-scoped, scope-gated, and the place "who approved this, and what did they
  see?" is answered.

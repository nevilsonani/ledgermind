# Ledgermind

**Autonomous accounts payable.** Invoices arrive by email, upload or API. AI agents
extract the fields, reconcile each invoice against its purchase order and goods
receipt, apply your spend policy, score duplicate and fraud risk, and then either
clear the invoice for payment or route it to the right human with the evidence
already attached.

The point is not that a model reads invoices. The point is that **every automated
decision is explainable, bounded and audited** — so a finance team can hand over
the easy 80% without losing the controls that make AP defensible to an auditor.

```
                    ┌─────────────┐
  email / upload ──▶│   Intake    │  signed webhooks, content-hash dedup
       / API        └──────┬──────┘
                           ▼
                    ┌─────────────┐
                    │ Extraction  │  rules engine; a model only cross-checks it
                    └──────┬──────┘
                           ▼
         ┌─────────────────┼─────────────────┐
         ▼                 ▼                 ▼
   ┌──────────┐      ┌──────────┐      ┌──────────┐
   │  Match   │      │  Policy  │      │   Risk   │
   │ inv↔PO↔GR│      │ ceilings │      │ dup/fraud│
   └────┬─────┘      └────┬─────┘      └────┬─────┘
        └─────────────────┼─────────────────┘
                          ▼
                 ┌─────────────────┐
                 │    Decision     │  reasons recorded, never just a verdict
                 └────────┬────────┘
            clean ────────┴──────── anything else
              │                           │
              ▼                           ▼
    ┌──────────────────┐        ┌──────────────────┐
    │  Auto-approved   │        │ Human approver   │
    │  → payment run   │        │ + the evidence   │
    └──────────────────┘        └──────────────────┘
```

---

## Why this is hard to get right

Accounts payable is where a company's money actually leaves, so the interesting
engineering is not the extraction — it is everything that stops a plausible-looking
invoice from being paid:

| Failure mode | What catches it here |
|---|---|
| Paying the same invoice twice | Content-hash dedup, a partial unique index on *live* invoices, and a risk engine that matches normalised invoice numbers |
| A vendor quietly raising prices | Three-way match: billed price vs the agreed PO price, line by line, within a configured tolerance |
| Paying for goods that never arrived | The goods receipt leg — billed quantity cannot exceed received quantity |
| Vendor bank-change fraud | A bank change puts the vendor on hold, blocks payment, and requires a *different* person to verify it |
| Someone approving their own spend | Segregation of duties, encoded on the approval request itself |
| Exceeding someone's authority | Per-principal approval limits, enforced in the domain |
| An AI confidently inventing an amount | Rules-first extraction that declines rather than guesses; a model is only ever a cross-check |
| A prompt-injected instruction in a document | The agent runs as the caller's own principal and can never exceed their permissions |

Everything above is tested. See [TESTING.md](docs/TESTING.md).

---

## Runs with no paid API

The default AI provider is **offline**: a deterministic, rules-based extractor and
intent router. It is not a stub — it parses real invoice layouts, scores its own
confidence per field, and *declines* rather than inventing a value, which is the
correct behaviour for a money field. No API key, no network call.

Configuring a model provider adds a **second opinion**: its answer is cross-checked
against the rules engine. Agreement raises confidence; disagreement lowers it and
routes the invoice to a human. The model never becomes the sole authority on an
amount.

---

## Quick start

Nothing external is required — SQLite and the offline provider are the defaults.

```bash
cd backend
python -m venv .venv && . .venv/Scripts/activate      # Linux/macOS: . .venv/bin/activate
pip install -e ".[dev]"

ledgermind check-config      # prints the effective configuration
ledgermind init-db           # create the schema (dev; use Alembic in production)
ledgermind seed              # a demo workspace exercising every decision branch
ledgermind serve             # http://localhost:8000  (docs at /docs)
```

Then the console:

```bash
cd frontend
npm install
cp .env.local.example .env.local      # points at http://localhost:8000
npm run dev                            # http://localhost:3000
```

Sign in with any of the seeded accounts — all share the password
`Gl4cier-Rhythm-Vault-2026`:

| Account | Role | Why it exists |
|---|---|---|
| `controller@acme.example` | Owner | Full access, including overrides |
| `clerk@acme.example` | AP clerk | Enters invoices; **cannot** approve or pay |
| `approver@acme.example` | AP manager | Approves up to $20,000 and releases payment |

Signing in as the clerk and then the approver is the fastest way to see
segregation of duties and approval limits actually bite.

### Or the whole stack in Docker

```bash
docker compose up --build
docker compose run --rm api ledgermind seed
```

PostgreSQL, Redis, the API, a dedicated worker and the console. Migrations run as
their own one-shot service before anything serves traffic.

---

## What the demo workspace shows

`ledgermind seed` loads seven invoices chosen to exercise every branch of the
decision engine:

- **Clean, within ceiling, matched PO + receipt** → auto-approved, no human
- **Billed above the agreed PO price** → match exception, routed with the offending line named
- **Above the auto-approval ceiling** → routed to an approver by tier
- **No purchase order on large spend** → blocked by policy
- **Vendor with no bank details** → blocked at payment time, not at approval time
- **Exact duplicate of an earlier invoice** → rejected outright, naming the original
- **Barely legible scan** → low confidence, queued for a human to key

---

## Layout

```
backend/
  src/ledgermind/
    core/            money, ids, clock, config, errors, context, logging, redaction, resilience
    domain/          pure business rules — no IO, no framework
      identity/        roles, scopes, principals, approval limits
      vendors/         vendor master, bank-change control
      procurement/     purchase orders, goods receipts
      invoices/        the Invoice aggregate and its state machine
      matching/        the three-way match engine
      policy/          spend policy evaluation
      risk/            duplicate and fraud detection
      approvals/       approval requests, segregation of duties
      payments/        payments and runs
      workflow/        durable jobs, audit events
    application/     orchestration: services, pipeline, the copilot
    infrastructure/  adapters: ORM, repositories, crypto, AI providers, integrations
    api/             HTTP: routes, DTOs, middleware
    seed/            the demo workspace
  migrations/        Alembic
  tests/             unit, integration, api, security, e2e, performance
frontend/
  app/               Next.js App Router pages
  components/        the console's primitives
  lib/               API client, wire types, formatting
docs/                architecture, database, API, integrations, security, testing, deployment
```

**Dependency rule:** `api → application → domain`, and `infrastructure` implements
ports the application defines. The domain imports nothing from the layers above it,
which is why the match, policy and risk engines are testable as pure functions and
why swapping SQLite for PostgreSQL touches one module.

---

## Operating it

```bash
ledgermind check-config         # effective config; exits non-zero if production is unsafe
ledgermind init-db [--drop]     # create tables directly (development)
ledgermind seed                 # load the demo workspace (idempotent)
ledgermind serve [--reload]     # run the API
ledgermind worker               # run the background queue
ledgermind tick --drain         # process queued jobs once and exit
ledgermind openapi --out x.json # dump the OpenAPI document
```

```bash
cd backend
alembic upgrade head            # apply migrations
alembic downgrade -1            # roll one back
pytest -q --cov=ledgermind      # the full suite
ruff check src tests            # lint
```

---

## Numbers

| | |
|---|---|
| Backend | ~11,700 lines across 60 modules |
| Frontend | ~5,500 lines, 13 routes |
| Tests | **428 passing**, 80% statement coverage |
| Database | 20 tables, migrations verified reversible |
| API | 36 paths / 44 operations, fully documented in OpenAPI |

Tests split: 269 unit · 50 integration · 59 API contract · 30 security · 11 end-to-end · 9 performance.

---

## Documentation

| Document | What it covers |
|---|---|
| [SYSTEM_ARCHITECTURE.md](docs/SYSTEM_ARCHITECTURE.md) | Layers, bounded contexts, the request and job paths, how a decision is made |
| [ARCHITECTURE_DECISIONS.md](docs/ARCHITECTURE_DECISIONS.md) | The fifteen decisions that shaped this, with their trade-offs |
| [DATABASE_DESIGN.md](docs/DATABASE_DESIGN.md) | Every table, the indexes that matter and why, the concurrency model |
| [API_DOCUMENTATION.md](docs/API_DOCUMENTATION.md) | Authentication, conventions, every endpoint, worked examples |
| [INTEGRATION_GUIDE.md](docs/INTEGRATION_GUIDE.md) | Webhook signing, Slack, accounting sync, and what "verified" means here |
| [SECURITY.md](docs/SECURITY.md) | Threat model, authorisation, encryption, redaction, what is *not* covered |
| [TESTING.md](docs/TESTING.md) | Strategy, what each layer proves, how to run it |
| [DEPLOYMENT.md](docs/DEPLOYMENT.md) | Docker, PostgreSQL, scaling, the pre-flight checklist |

---

## Status and honesty

This is a complete, working platform, built to production patterns, with one
deliberate limitation stated plainly:

**Payments are simulated.** No funds move. The payment rail sits behind an
interface, and a production deployment swaps in a real ACH/SEPA provider without
touching the approval, scheduling or idempotency logic — but as shipped, the rail
is an in-process simulation that assigns a reference and settles.

Similarly, **no external integration is claimed to work without credentials**. The
integrations page reports `configured: false` when nothing is set, and
`POST /integrations/{kind}/verify` returns `ok: false` with the reason rather than a
green tick. A connector is only ever shown as connected after a live call with real
credentials has succeeded.

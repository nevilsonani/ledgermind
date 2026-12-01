# Deployment

## What you are deploying

Three processes and two stateful dependencies:

```
                    ┌──────────────┐
   browser ────────▶│   frontend   │  Next.js, static + one dynamic route
                    └──────┬───────┘
                           │  NEXT_PUBLIC_API_BASE_URL (baked at build time)
                           ▼
                    ┌──────────────┐
   integrations ───▶│     api      │  FastAPI. Stateless. Scale by replica count.
                    └──────┬───────┘
                           │
                    ┌──────┴───────┐        ┌──────────────┐
                    │  PostgreSQL  │◀───────│    worker    │  the durable queue
                    └──────────────┘        └──────────────┘
                           ▲
                    ┌──────┴───────┐
                    │ Redis (opt.) │  shared rate-limit counters
                    └──────────────┘
```

The API and the worker are the **same image** with different commands — the worker
is the dispatcher without the HTTP layer. Running them separately means job
throughput is not coupled to request load, and either can scale on its own.

For a single node, `LEDGERMIND_EMBED_WORKER=true` runs the queue inside the API
process and there is no second deployment.

---

## Docker Compose

```bash
cp .env.example backend/.env        # then edit the secrets
docker compose up --build
docker compose run --rm api ledgermind seed
```

Brings up PostgreSQL, Redis, migrations, the API, a worker and the console.
Migrations run as their own one-shot service that must complete before anything
serves traffic — doing them in the API's startup path would mean N replicas racing
to apply the same DDL.

Scale workers: `docker compose up --scale worker=3`. The queue leases each job to
exactly one worker, so replicas need no coordination.

---

## Configuration

Everything is `LEDGERMIND_`-prefixed. `.env.example` documents every value.

### Must be set in production

```bash
LEDGERMIND_ENVIRONMENT=production
LEDGERMIND_SECRET_KEY=<32+ random bytes>
LEDGERMIND_MASTER_ENCRYPTION_KEY=<32+ random bytes, different from the above>
LEDGERMIND_OUTBOUND_WEBHOOK_SIGNING_SECRET=<32+ random bytes>
LEDGERMIND_DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/ledgermind
LEDGERMIND_CORS_ORIGINS=https://ap.example.com
LEDGERMIND_TRUSTED_HOSTS=api.example.com
```

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Two independent keys on purpose: rotating the JWT signing key must not make every
encrypted bank detail unreadable.

`ledgermind check-config` **exits non-zero** if any of this is wrong. Run it in
your deploy pipeline — CI already asserts that a placeholder secret fails.

```
$ ledgermind check-config
ledgermind 1.0.0
  environment      : production
  database         : postgresql+asyncpg://ledgermind:***@db.internal:5432/ledgermind
  ai provider      : offline  (deterministic, no API key needed)
  integrations     : sandbox (no outbound calls)
  embedded worker  : False
  auto-approve <=  : 1,000.00
  confidence floor : 0.8
  redis            : redis://cache.internal:6379/0
  connectors:
    - email intake secret   : configured
    - slack signing secret  : not configured
    ...
configuration OK
```

### Managed PostgreSQL

Paste the provider's connection string unchanged. `postgres://` and
`postgresql://` are both rewritten to the async driver, and libpq-only query
parameters (`sslmode`, `channel_binding`) are stripped — TLS is applied through
connect args instead. Neon, Supabase and RDS URLs work as given.

For a connection pooler (PgBouncer in transaction mode, which is what Neon's pooled
endpoint is), the engine already sets `statement_cache_size=0` and generates unique
prepared-statement names. Without that, asyncpg's prepared statements collide
across pooled connections.

### The frontend's API URL

`NEXT_PUBLIC_API_BASE_URL` is **inlined into the client bundle at build time**, so
it must be the URL the *browser* can reach — not an internal container hostname —
and changing it requires a rebuild, not a restart.

CORS origins match exactly, scheme and host included: `https://ap.example.com` does
not cover `https://www.ap.example.com`, and `localhost` does not cover
`127.0.0.1`.

---

## Migrations

```bash
cd backend
alembic upgrade head
```

Run as a separate step before new code serves traffic, never from application
startup.

Zero-downtime changes follow the usual expand/contract discipline: add nullable
columns and backfill, deploy code that writes both, then drop the old column in a
later migration. The schema here is additive-friendly — the only destructive
operations would be on the partial unique index, which is worth reviewing by hand.

`alembic downgrade -1` works and is tested in CI, because a migration you cannot
roll back is one you discover during an incident.

---

## Scaling

| Component | How | Notes |
|---|---|---|
| **API** | Replicas behind a load balancer | Stateless. Gate traffic on `/ready`, not `/health`. |
| **Worker** | Replicas | Leased jobs need no coordination. Raise `WORKER_CONCURRENCY` before adding replicas. |
| **Database** | Vertical, then read replicas | Every query is tenant-leading and indexed. |
| **Rate limits** | Set `REDIS_URL` | In-process counters mean each replica enforces its own share. |

One tuning note: `JOB_LEASE_SECONDS` must exceed the longest a handler can take. A
lease that expires mid-job means the work is retried while still running.

### Probes

```yaml
livenessProbe:
  httpGet: { path: /health, port: 8000 }
  periodSeconds: 30
readinessProbe:
  httpGet: { path: /ready, port: 8000 }
  periodSeconds: 10
```

`/health` deliberately touches no dependency. A liveness probe that fails because
the database is slow gets the container killed when the correct response is to
wait.

---

## Free-tier deployment

The whole platform runs on free tiers, since nothing needs a paid API:

| Component | Where | Notes |
|---|---|---|
| Database | **Neon** free tier | Paste the pooled connection string as-is |
| API + worker | **Render** free web service | `ledgermind serve`; set `EMBED_WORKER=true` to avoid a second service |
| Frontend | **Vercel** | Set `NEXT_PUBLIC_API_BASE_URL` to the Render URL |

Two caveats for free tiers specifically: a sleeping instance makes the first
request slow, and with `EMBED_WORKER=true` the queue only advances while the
process is awake — so drain it on demand with `POST /api/v1/jobs/tick` or an
external cron hitting it.

---

## Observability

**Logs** are one JSON object per line on stdout, with redaction applied in the
formatter. Set `LEDGERMIND_LOG_FORMAT=console` for human-readable local output.

```json
{"ts":"2026-12-01T06:30:16.486Z","level":"INFO","logger":"ledgermind.access",
 "msg":"request","service":"ledgermind-api","env":"production",
 "correlation_id":"corr_01M8R…","actor_kind":"user","actor_id":"usr_01M8R…",
 "tenant_id":"ten_01M8R…","route":"POST /api/v1/invoices","status":201,
 "duration_ms":142.7}
```

**What to alert on:**

| Signal | Why |
|---|---|
| `jobs.dead_letter > 0` | Work has stopped and nobody has been told |
| `/ready` returning `degraded` | A dependency is down or the config is wrong |
| 5xx rate | — |
| `circuit opened` | An upstream integration is failing |
| p99 on `POST /api/v1/invoices` | The decision runs inline, so this is user-visible |
| Touchless rate falling | Either data quality degraded or policy got too strict |

That last one is a product metric, not an infrastructure one, and it is the number
a finance team actually cares about.

---

## Pre-flight checklist

- [ ] `ledgermind check-config` exits 0 with `ENVIRONMENT=production`
- [ ] `SECRET_KEY` and `MASTER_ENCRYPTION_KEY` are independently generated, 32+ bytes
- [ ] `CORS_ORIGINS` lists real origins, exactly; no `*`
- [ ] `TRUSTED_HOSTS` lists real hostnames; no `*`
- [ ] `DATABASE_URL` points at PostgreSQL, over TLS
- [ ] `alembic upgrade head` has run against that database
- [ ] TLS terminates in front of the API
- [ ] Database backups are configured **and a restore has been tested**
- [ ] `/ready` gates load-balancer traffic; `/health` gates restarts
- [ ] Log shipping is in place and a correlation id can be traced end to end
- [ ] `AUTO_APPROVE_CEILING_MAJOR` and the match tolerances have been set by finance,
      not left at the defaults
- [ ] Each connector either has real credentials and passes `verify`, or is known
      to be off
- [ ] `EMBED_WORKER=false` and a worker is actually running
- [ ] Roles are assigned so that no one person can both enter and approve

That last line is the one to check twice. Every other control here is enforced by
code; this one depends on how the workspace is set up.

---

## A note on payments

**Payments are simulated.** No funds move. The rail sits behind an interface and a
production deployment swaps in a real ACH/SEPA provider without touching the
approval, scheduling or idempotency logic — but as shipped, `PaymentService.execute`
assigns a reference and settles in process.

Before connecting a real rail: implement the provider behind the same call, move
settlement to the provider's webhook instead of the sandbox's immediate settle, and
treat `payments.external_reference` as the reconciliation key it already is.

# Database design

20 tables. PostgreSQL in production, SQLite for development and the test suite —
both fully supported, with the dialect differences confined to one engine builder
and one repository method.

---

## Conventions

**Identifiers.** Every primary key is a prefixed ULID string: `inv_01M8R…`,
`ven_01M8R…`, `apr_01M8R…`. Three reasons:

- *Sortable.* ULIDs are lexicographically ordered by creation time, so an index
  on the primary key is also a chronological index, and inserts land at the end of
  the B-tree rather than scattering it the way UUID v4 does.
- *Self-describing.* `inv_…` in a log line, a URL or an error payload needs no
  lookup to interpret, and an id pasted into the wrong endpoint fails obviously.
- *Non-enumerable.* Sequential integers leak volume and let an attacker walk the
  space; the API's tenant scoping means they could not read another tenant's rows,
  but they could count them.

**Money.** Always two columns: `*_minor BIGINT` and a 3-character `currency`. Never
a `NUMERIC`, never a float. `BIGINT` because a cent-denominated total has to hold
a large invoice without overflow.

**Timestamps.** `TIMESTAMP WITH TIME ZONE`, UTC, named `*_at`. Dates that are
genuinely dates — an invoice date, a due date, a scheduled payment date — are
`DATE`, because "the 14th" does not change with the reader's timezone.

**Tenancy.** Every tenant-owned table carries `tenant_id` and every query filters
on it. The column is first in composite indexes, so the tenant filter is always the
leading predicate.

**JSON.** `JSONB` on PostgreSQL, `JSON` on SQLite, used only where the shape is
genuinely open: match summaries, risk evidence, audit detail, job payloads. Nothing
that is queried or constrained lives in JSON.

---

## The tables

| Table | Cols | Purpose |
|---|---|---|
| `tenants` | 7 | Workspaces. Base currency and auto-approval ceiling. |
| `users` | 14 | Members, password hash, role, personal approval limit, lockout state. |
| `api_keys` | 12 | Service credentials: prefix, hash, role, granted scopes, revocation. |
| `vendors` | 23 | Vendor master, bank reference, terms, discount, bank-change history. |
| `purchase_orders` | 11 | Commitments. |
| `po_lines` | 11 | PO lines with running billed and received quantities. |
| `goods_receipts` | 7 | Deliveries against a PO. |
| `invoices` | 31 | The aggregate root: header, status, extraction, match summary, risk flags, decision. |
| `invoice_lines` | 12 | Invoice lines, linked to a PO line where matched. |
| `approvals` | 15 | Approval requests, required role, SoD exclusions, action history. |
| `payments` | 17 | Scheduled and executed payments, idempotency key, external reference. |
| `payment_runs` | 9 | Batched payment runs. |
| `policies` | 10 | Spend policy per tenant: tiers, ceilings, blocked GL codes. |
| `jobs` | 17 | The durable queue: status, lease, attempts, backoff, payload. |
| `audit_events` | 11 | Append-only record of every action, human and automated. |
| `agent_runs` | 11 | Copilot runs: prompt, tool, answer, whether confirmation was required. |
| `idempotency_keys` | 4 | Request-level deduplication. |
| `inbound_events` | 6 | Webhook delivery dedup, with the resulting resource id. |
| `integrations` | 11 | Per-tenant connector configuration and status. |
| `webhook_deliveries` | 11 | Outbound delivery attempts and responses. |

---

## The indexes that matter

### `uq_invoice_vendor_number_live` — a partial unique index

```sql
CREATE UNIQUE INDEX uq_invoice_vendor_number_live
    ON invoices (tenant_id, vendor_id, invoice_number)
    WHERE status NOT IN ('rejected', 'void');
```

The duplicate-payment guarantee, enforced by the database rather than only by
application logic — so it holds even when a bug, a race or a direct SQL import
bypasses the application path.

It is **partial** on purpose. A vendor who corrects and resubmits a rejected
invoice keeps the same number; a full unique index would block that permanently and
push vendors into inventing fake numbers, defeating the duplicate detection it
exists to support. Scoping to *live* invoices keeps the guarantee where it matters.

### `uq_jobs_idempotency_key`

```sql
CREATE UNIQUE INDEX uq_jobs_idempotency_key ON jobs (idempotency_key);
```

What makes a redelivered webhook unable to queue the same invoice twice. The insert
runs inside a `SAVEPOINT`, so a rejected duplicate returns `None` without poisoning
the enclosing transaction — one duplicate in a batch must not lose the batch.

### `uq_payments_idempotency_key`

The same pattern on the one write that commits to moving money. A retried schedule
request returns the original payment with `created: false`, rather than a 409 —
because a client that lost the response needs the payment, not an error.

### `uq_inbound_events_source_external`

```sql
CREATE UNIQUE INDEX uq_inbound_events_source_external
    ON inbound_events (tenant_id, source, external_id);
```

Exactly-once webhook processing. Keyed by source as well as id, because two
providers can legitimately use the same event id. The row also stores the resulting
resource id, so a redelivery returns the original invoice instead of saying
"already processed" and leaving the caller to guess.

### `ix_invoices_content_hash`

Catches byte-identical resubmission before any processing happens — the cheapest
possible duplicate check, and the one that handles a mail client sending twice.

### Composite query indexes

`ix_invoices_tenant_status`, `ix_invoices_tenant_vendor`,
`ix_payments_tenant_status`, `ix_approvals_tenant_status`,
`ix_audit_tenant_created` — all tenant-leading, matching how the queue views and
the dashboard actually query.

### `jobs` claim index

`(status, available_at, priority)` — the exact predicate the claim query uses, so
claiming a job is an index scan rather than a table scan of a queue that may hold
a large backlog.

---

## Concurrency

### Job claiming

Exactly-once delivery, by two routes:

**PostgreSQL.**
```sql
SELECT id FROM jobs
 WHERE status = 'pending' AND available_at <= now()
 ORDER BY priority DESC, available_at
 FOR UPDATE SKIP LOCKED
 LIMIT 1;
```
`SKIP LOCKED` lets N workers scan the same queue without blocking each other —
each skips rows another worker has already taken.

**SQLite.** A guarded update, with the affected-row count deciding the winner:
```sql
UPDATE jobs SET status='leased', lease_owner=?, lease_expires_at=?, attempts=attempts+1
 WHERE id = ? AND status = 'pending';
```
`rowcount == 1` means this worker won; `0` means someone else did. Proven by a
test that runs four concurrent workers over twelve jobs and asserts each job was
delivered exactly once.

### Leases, not locks

A lease is a liveness signal with an expiry. A worker that is killed mid-job has
its lease lapse and the job is offered to someone else; a lock held by a dead
process is a job lost forever. `reclaim_expired` returns lapsed leases to the pool,
or dead-letters them if attempts are exhausted.

### Optimistic concurrency

`invoices` and `approvals` carry a `version`. `save(…, expected_version=n)`
compares the stored value and raises `OptimisticConcurrencyError` on a mismatch —
so two approvers clicking at the same moment produce exactly one decision.

The repository advances the version itself rather than trusting the caller to have
mutated through a bumping method. A caller that set a field directly would
otherwise leave the version unchanged and silently disable the guard for every
other holder of that row.

### SAVEPOINTs for insert-or-fail

Every "insert unless it already exists" runs inside `begin_nested()`. Without it a
constraint violation aborts the whole transaction and every later statement raises
`PendingRollbackError`.

On SQLite this required explicit transaction control — pysqlite does not emit
`BEGIN` before a `SAVEPOINT`, so savepointed writes would otherwise escape a
rollback of the unit of work. See ADR-012.

---

## Encryption at rest

`vendors.encrypted_bank_details` holds an envelope-encrypted blob: a per-secret
AES-GCM data key, itself wrapped by an HKDF-derived root key, with the vendor's id
as the AEAD associated data.

Alongside it, three non-secret columns: `bank_last4`, `bank_fingerprint` (a salted
hash of account+routing), and `bank_updated_at`.

The fingerprint is why the split exists. Change detection — "are these the same
details we had?" — must not require decrypting, and a hash cannot be reversed into
an account number. The read model exposes `last4` and the fingerprint; the
plaintext is only reachable through a separately-scoped, separately-audited
endpoint.

A test queries the column directly, not through the repository, to prove the
plaintext is not on disk — the repository is exactly the thing that would hide a
failure to encrypt.

---

## Migrations

Alembic, with the URL read from application `Settings` rather than `alembic.ini`,
so a migration can never run against a different database than the app. The async
driver is swapped for its sync equivalent in `env.py`.

`compare_type` and `compare_server_default` are enabled: without them a changed
column type autogenerates an *empty* migration, which is worse than none — it looks
like the schema is in sync when it is not.

`include_object` ignores SQLite's internal tables, so autogenerate never proposes
dropping something we do not own.

Verified in CI:
- migrations apply cleanly from empty;
- `downgrade base` then `upgrade head` round-trips, because a migration you cannot
  roll back is one you discover during an incident;
- the resulting schema matches `create_all` — 72 objects on both sides, differing
  only in the order constraints are emitted inside `CREATE TABLE`.

---

## The invoice state machine

Status transitions are declared as data and validated centrally, so an illegal move
is a loud domain error rather than a silently inconsistent row.

```
received ──▶ extracting ──┬──▶ needs_review ──▶ matching
                          ├──▶ matching
                          └──▶ exception

matching ──┬──▶ approved ──▶ scheduled ──▶ paid
           ├──▶ pending_approval ──▶ approved
           ├──▶ exception
           └──▶ rejected

exception ──┬──▶ approved          ← the override path: invoices:override,
            ├──▶ pending_approval     audited as invoice.override_approve
            ├──▶ matching          ← after a correction
            ├──▶ rejected
            └──▶ void

scheduled ──▶ approved             ← a payment run cancelled before it left

paid · rejected · void  →  terminal
```

The move that must be impossible — `pending_approval → scheduled`, paying something
never approved — is absent from the table, and the error names what *was* allowed so
it is actionable rather than merely a refusal.

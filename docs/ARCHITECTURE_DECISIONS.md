# Architecture decisions

Each entry states the decision, why it was taken, and what it costs. Several were
revised during the build; where that happened, it is recorded, because the reason a
design changed is usually more instructive than the design.

---

## ADR-001 — Money is an integer count of minor units

**Decision.** `Money(minor: int, currency: str)`. No floats anywhere, ever.
Construction from a decimal string; arithmetic is exact and currency-checked.

**Why.** A float cannot represent `1234.56`. Accumulate a few thousand of them and
the ledger disagrees with the bank. The test suite pins this: adding `0.01` ten
thousand times gives exactly `100.00`, where the float equivalent lands on
`100.00000000000144`.

Currency is part of the type, not a sibling column, so `USD + EUR` is a loud error
rather than a silent sum at an invented FX rate. The minor-unit exponent is per
currency — JPY has none, Bahraini dinar has three — so nothing divides by 100.

**Cost.** Every boundary converts. Worth it; the alternative is unrecoverable.

**Revised during the build.** Currency errors were originally a plain `ValueError`,
which would have surfaced as a bare HTTP 500. A vendor billing in EUR against a USD
purchase order is *bad input*, which the caller can see and fix, so
`CurrencyMismatchError` now inherits from both `ValidationError` (→ 422, stable
code) and `ValueError` (so existing handlers still work).

---

## ADR-002 — The domain is pure

**Decision.** `domain/` contains no IO and imports nothing from the layers above
it. The match, policy and risk engines are pure functions over in-memory data.

**Why.** These are the rules that decide whether money leaves, so they need to be
exercised exhaustively, and exhaustive testing is only affordable when a test costs
no setup. The 23 match-engine tests cover every exception code and both sides of
the price-tolerance boundary; they run in 30 ms with no database.

It also makes the decision path fast enough to run *inside* the ingest request, so
a client gets the verdict in the same response that submitted the document.

**Cost.** The application layer has to load aggregates before calling the domain,
which is more plumbing than querying inside the logic. A performance test guards
the boundary: if someone adds a database call to the match engine, it fails.

---

## ADR-003 — PostgreSQL in production, SQLite as a first-class dev and test target

**Decision.** Support both properly rather than treating SQLite as a toy.

**Why.** `ledgermind seed && ledgermind serve` with no database server is the
difference between someone evaluating this in two minutes and not at all. The whole
428-test suite runs on SQLite in 80 seconds.

**Cost.** Two dialect strategies for job claiming, and SQLite's transaction
semantics needed real work — see ADR-012. CI runs the suite against both.

---

## ADR-004 — A durable, lease-based job queue in the database

**Decision.** No Celery, no RQ, no broker. Jobs are rows; workers claim them with
a lease.

**Why.** A broker is a second source of truth about work in flight, and
reconciling it with the database is its own distributed-systems problem. Here, a
job and the invoice it concerns commit in the same transaction — so a job can never
reference an invoice that was rolled back, and an invoice can never be created
without its follow-up work being queued.

Leases rather than locks: a worker that dies has its lease expire and another picks
the job up. A lock held by a dead process is a job lost forever.

**Cost.** Polling rather than push, so there is latency between enqueue and pickup
(bounded by the poll interval). Throughput is bounded by the database. Both are
irrelevant at AP volumes — an enterprise processing 100,000 invoices a month
averages roughly one every twenty seconds.

---

## ADR-005 — Authorisation is enforced in the domain, three times over

**Decision.** The route declares scopes, the service re-checks its own, and the
domain enforces approval limits and segregation of duties.

**Why.** Defence in depth, so a route wired with the wrong dependency is a bug
rather than a privilege escalation. More importantly, approval limits and SoD are
*business rules*, not transport concerns: the rule "you cannot approve what you
entered" belongs on the approval request, where it travels with the item and
applies identically whether the decision arrives from the web console, a Slack
button or the copilot.

**Cost.** The same scope is named in two places. Accepted deliberately: the
duplication is visible and cheap, and the failure mode it prevents is not.

---

## ADR-006 — `granted_scopes` narrows a role; it never widens it

**Decision.** `effective_scopes = role_scopes ∩ granted_scopes` (or the role's
scopes when no grants are given).

**Why.** If the list were a union, minting an API key would be a
privilege-escalation primitive: anyone holding `apikeys:manage` could issue
themselves `payments:execute`. As an intersection, a key can only ever be *less*
capable than the account that created it, and the service additionally refuses to
mint a key above the minter's own role.

**Cost.** Mildly counter-intuitive — a grant outside the role confers nothing. The
tests state it explicitly so the next reader does not "fix" it.

---

## ADR-007 — Segregation of duties is encoded on the approval request

**Decision.** When an approval is raised, the invoice's creator and coder are
written onto it as `forbidden_approver_ids`.

**Why.** The rule has to travel with the item. Recomputing it at decision time
means every call site has to remember to, and one that forgets is a control
failure nobody notices. Encoding it also makes the approval self-describing: the
API can tell a caller *why* they may not act, which is what lets the console grey
a button out and explain itself instead of returning an unexplained 403.

Seniority does not dissolve it. An owner who could approve their own entry would
make the control decorative, and "the owner did it" is precisely the case an
auditor asks about.

---

## ADR-008 — The three-way match is one-sided

**Decision.** A price or amount above the purchase order is an exception. Below it
is not.

**Why.** This started as a symmetric tolerance comparison and was wrong. A vendor
honouring a discount would land in the exception queue, and false exceptions are
what destroy a touchless rate — they train an operator to click through the queue,
which is exactly when a real exception gets missed. The header `TOTAL_OVER_PO`
check was already one-sided; the line-level checks now match it.

**Cost.** An undercharge genuinely worth investigating is not surfaced by the match
engine. Acceptable: being undercharged is not a control failure, and the amount
anomaly signal in the risk engine still catches wild deviations.

---

## ADR-009 — Two invoice statuses for "a human is needed"

**Decision.** `EXCEPTION` means something is wrong. `PENDING_APPROVAL` means this
is simply large.

**Why.** Collapsing them makes the exception queue useless. An operator working
exceptions is adjudicating problems — a price dispute, a short delivery, a possible
duplicate. An approver clearing a large-but-clean invoice is doing a different job.
One queue containing both is a queue nobody triages.

`EXCEPTION → APPROVED` is a legal transition, gated behind `invoices:override` and
audited under its own action name, `invoice.override_approve` — permanently
distinguishable from a routine approval.

**Revised during the build.** The transition was initially absent, which made the
override path impossible. Adding it required separating "is this move coherent"
(the state machine) from "may you make it" (the approval service) — and keeping
those separate is what makes both simple enough to audit.

---

## ADR-010 — Uniqueness on invoice numbers is a *partial* index

**Decision.** `UNIQUE (tenant_id, vendor_id, invoice_number) WHERE status NOT IN
('rejected', 'void')`.

**Why.** A vendor who corrects and resubmits a rejected invoice keeps the same
number. A full unique index would block that forever, so the system's duplicate
protection would force vendors to invent fake numbers — defeating the duplicate
detection it exists to support. Scoping to *live* invoices keeps the guarantee
where it matters.

**Cost.** Partial indexes are a PostgreSQL/SQLite feature. Portability to a
database without them would need an application-level check.

---

## ADR-011 — A constraint violation maps to a precise error, never a convenient one

**Decision.** `InvoiceRepository.save` maps `IntegrityError` to `DuplicateError`
only when the invoice natural-key index was the one violated; anything else
re-raises.

**Why.** This was learned the hard way. The repository originally caught *any*
`IntegrityError` and reported "an invoice with this number already exists". When a
separate bug violated the `(invoice_id, line_no)` constraint on invoice lines, the
error said "duplicate invoice number" — and sent debugging to entirely the wrong
table. A misleading error costs far more than an unhandled one.

---

## ADR-012 — SQLite needs explicit transaction control

**Decision.** On SQLite, set `isolation_level = None` on the DBAPI connection and
emit `BEGIN IMMEDIATE` on SQLAlchemy's `begin` event.

**Why.** Two separate problems, both found by tests:

1. **pysqlite does not emit `BEGIN` before a `SAVEPOINT`.** This codebase relies on
   savepoints for insert-or-fail (invoices, payments, jobs, idempotency, inbound
   events), and without an enclosing transaction those writes effectively
   autocommit — surviving a rollback of the unit of work. An approval that failed
   half way would have left the invoice updated and the audit row missing. A test
   that asserted "an exception rolls the whole unit of work back" caught it.
2. **`BEGIN` alone (deferred) breaks concurrent writers.** A deferred transaction
   takes the write lock at its first write; if another writer holds it by then,
   SQLite returns `SQLITE_BUSY` immediately rather than honouring `busy_timeout`.
   Four workers claiming jobs concurrently failed mid-transaction. `IMMEDIATE`
   takes the lock up front, so writers queue politely.

**Cost.** Slightly more write contention on SQLite. Correct behaviour is not
optional.

---

## ADR-013 — Optimistic concurrency, enforced repository-side

**Decision.** `save(aggregate, expected_version=...)` compares the stored version
and then sets `row.version = expected_version + 1` itself.

**Why.** Two approvers clicking at the same moment must produce exactly one
decision — a double approval downstream means two scheduled payments. The version
bump originally relied on the caller having mutated through a method that bumps it;
a caller who set a field directly left the version unchanged and silently disabled
the check *for everyone else holding that row*. Advancing it in the repository
makes the guard hold regardless of how the aggregate was mutated.

---

## ADR-014 — Envelope encryption behind a key-provider port

**Decision.** Each secret gets a fresh AES-GCM data key, wrapped by an
HKDF-derived root key. The owning record's id is the AEAD associated data.

**Why.** The associated data is the part that matters. Without it, an attacker with
database *write* access could copy vendor A's encrypted bank details onto vendor B
and redirect B's payments — without ever decrypting anything. Binding the ciphertext
to its owner makes that fail authentication.

A fresh data key per secret means identical plaintexts produce different
ciphertexts, so an observer cannot tell which vendors share a bank account. The
`KeyProvider` port means swapping to KMS or Vault is one adapter.

**Cost.** Decryption cannot be done in SQL, so no searching on encrypted columns.
Hence the separate salted fingerprint: change detection without the secret.

---

## ADR-015 — Integrations are honest or absent

**Decision.** A connector reports `configured: false` until real credentials are
present, and `verify` returns `ok: false` with the reason until a live call has
actually succeeded. Sandbox mode routes outbound calls to an in-process mock and
says so.

**Why.** A green tick that means "we have a code path for this" is worse than no
tick: it is a claim that someone will rely on. The verify endpoint exists so that
"connected" means exactly one thing — a real request, with real credentials,
returned success.

Inbound webhooks apply the same principle in reverse: with no signing secret
configured, the endpoint refuses every request rather than accepting unsigned
input. An unsigned intake endpoint would let anyone inject invoices into AP.

---

## ADR-016 — Rules-first extraction; a model only ever cross-checks

**Decision.** The offline deterministic extractor is the default and the floor.
When a model is configured, its answer is reconciled field-by-field against the
rules engine: agreement raises confidence, disagreement lowers it *and* records the
conflict as a review reason.

**Why.** The failure mode to design against is not a model that fails — it is a
model that is confidently wrong about a money field. A fabricated total that
happens to fall under the auto-approval ceiling gets paid without anyone reading
the document. Rules are auditable, deterministic, and decline rather than guess.

This also happens to make the platform runnable with no paid API, which is a real
benefit but was not the reason.

**Cost.** Rules handle fewer layouts than a good model would. Mitigated by routing
low confidence to a human and recording corrections as human-sourced at full
confidence, so the correction path is cheap.

---

## ADR-017 — The copilot has no identity of its own

**Decision.** Every agent tool call runs under the caller's principal. Sensitive
tools return a proposal with a confirm token rather than executing.

**Why.** An agent with its own elevated identity means a prompt injection can do
things the person asking could not. Running as the caller makes the blast radius
exactly the caller's permissions — enforced by the same scope, limit and SoD checks
as the web path, because it *is* the same path.

The confirm token encodes the tool and its arguments, so a confirmation cannot be
replayed against a different amount or a different invoice.

**Cost.** The agent cannot do anything on a user's behalf while they are away.
Correct for a system that moves money.

---

## ADR-018 — One error envelope, with the correlation id in it

**Decision.** Every failure returns `{"error": {code, message, details,
correlation_id}}`, with the status and code decided by the domain error class.

**Why.** The code is stable and machine-branchable, so a client can distinguish
"segregation of duties" from "insufficient limit" without parsing prose. The
correlation id turns "it broke" into a request an operator can find in the logs.

Unexpected exceptions return a fixed message and log the detail: a stack trace or
SQL fragment in a response body is an information leak. `debug_errors=true` opts
into the real message for local work only.

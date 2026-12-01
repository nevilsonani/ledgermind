# Testing

**428 tests, 80% statement coverage, 80 seconds.**

```
unit          269    pure domain logic, no IO
integration    50    real database: constraints, transactions, the queue
api            59    HTTP contracts against the real ASGI app
security       30    tenant isolation, authorisation, injection, leakage
e2e            11    whole business workflows, through the API
performance     9    regression guards, not benchmarks
```

```bash
cd backend
pytest -q                                   # everything
pytest -q --cov=ledgermind --cov-report=term-missing
pytest tests/unit -q                        # 0.8s — the loop you develop in
pytest -m security -q
pytest tests/e2e -q
```

---

## Principles

**Nothing is mocked except time.** Real database, real crypto, real pipeline, real
HTTP app. The offline AI provider is deterministic, so "no mocks" costs nothing in
reproducibility — and a mock of your own repository mostly tests that your mock
matches your belief about your repository.

The one exception is the clock, and only where a test needs to control it: lease
expiry and discount windows are driven by a fake clock rather than by sleeping.

**Every test names the failure it prevents.** Not "test_approve_works" but
"test_the_person_who_entered_the_invoice_cannot_approve_it". Where the reasoning is
not obvious from the name, the docstring states the attack or the bug:

```python
def test_ciphertext_cannot_be_moved_between_vendors(self):
    """The owning record id is the AEAD associated data.

    Without it, an attacker with database write access could copy vendor
    A's encrypted bank details onto vendor B and redirect B's payments --
    without ever decrypting anything.
    """
```

**A failing test is investigated, not adjusted.** Several of these tests found real
bugs during the build; a few found that the implementation was *stricter* than the
test assumed, and in those cases the test was corrected and the reasoning recorded.
The one thing not done was weakening a control to make a test pass.

**Function-scoped databases.** Each test gets its own SQLite file. These tests
assert absolute counts — how many exceptions, how many audit rows — and a shared
database makes those depend on execution order, which is how a suite becomes flaky
and then ignored.

**A developer's `.env` is stripped** in `pytest_configure`. A test that silently
pointed at a production database would be a disaster, and one that inherited a live
API key would make the suite non-deterministic.

---

## What each layer proves

### Unit — 269 tests

The rules that decide whether money leaves, exercised exhaustively because they are
pure and therefore cheap.

**Money (27).** Exact accumulation over 10,000 additions; currency mismatch raising
rather than coercing; zero- and three-decimal currencies; banker's rounding at
construction; tolerance boundaries inclusive at the edge.

**Matching (23).** Every exception code, plus the price-tolerance boundary
parameterised at exactly 2%, a cent over, and plainly over. Includes the two cases
that caught real bugs: an *undercharge* must not be an exception, and a single
shared generic word ("chair") must not associate an invoice line with a PO line.

**Policy (25).** Each straight-through condition failing independently; the
inclusive ceiling boundary; tier selection across six amounts; blocking versus
escalating; a missing ceiling failing *closed* rather than defaulting to unlimited.

**Risk (27).** Duplicate detection across punctuation variants; rejected priors
ignored so a corrected resubmission is allowed; the fuzzy-duplicate window;
bank-change and new-vendor signals; threshold gaming; and that anomaly detection
needs enough history to mean anything.

**Invoice lifecycle (34).** The happy path, the human path, the review path; every
illegal transition including the one that must be impossible (`pending_approval →
scheduled`); terminal states; the override path; line-to-total reconciliation with a
one-cent-per-line allowance.

**Authorisation (35).** Role scopes per role; grants narrowing not widening;
approval limits at the boundary; segregation of duties surviving an owner.

**Crypto (41).** Envelope encryption including cross-vendor ciphertext reuse;
password hashing including the missing-hash path; API keys; token-type confusion;
webhook signatures against tamper, replay, future timestamps, wrong secret, missing
headers and no secret at all; redaction, including that it does *not* over-match.

**Resilience (27).** Retry classification (a 401 is not retried); jitter; the
`Retry-After` hint; circuit breaker open → half-open → closed and the failed probe
reopening it; old failures ageing out of the window; a client error not counting
against the upstream; token-bucket arithmetic under concurrency.

**Extraction (30).** Clean documents at high confidence; illegible documents
declining rather than inventing; the identifier-discipline cases that caught real
bugs (a label word captured as the invoice number, "Portland" yielding a PO number);
primitive parsing; content hashing.

### Integration — 50 tests

What a unit test cannot see.

**Encryption at rest** — queried directly from the column, not through the
repository, because the repository is the thing that would hide a failure to
encrypt.

**Tenant isolation** at the repository level, including that a cross-tenant read
returns `None` rather than raising.

**Constraints** — the duplicate index actually in the schema; the same number
allowed for a different vendor; a number reusable after rejection (the partial
index); lines surviving repeated re-saves.

**Transactions** — a constraint violation not poisoning its unit of work, and an
exception rolling the *whole* unit of work back. That second test is what found the
SQLite savepoint bug.

**Optimistic concurrency** — two approvers, one decision; and that the version
advances even when the caller mutates a field directly.

**The job queue (21)** — leasing, type filtering, heartbeat ownership, backoff,
dead-lettering, lease reclaim on a fake clock, and the one that matters:
**four concurrent workers over twelve jobs, each delivered exactly once.**

### API — 59 tests

The contract a client actually depends on: status codes, the error envelope,
pagination, idempotency, security headers, correlation ids. A domain rule proven in
a unit test still has to be reachable and correctly surfaced.

Includes the two that found real behaviour: minting a key above your own role is
refused (422) and *also* requires the manage scope at all (403); and verifying a
bank change you made yourself is refused (409) — four-eyes, which the test now
asserts rather than works around.

### Security — 30 tests

Cross-tenant access over HTTP with two real workspaces: invoices, vendors,
approvals, payments, the audit log, the dashboard, API keys. Authorisation
boundaries per role. SQL metacharacters in search, path segments and document
bodies. Prompt injection inside an invoice. Leakage: no password echoed, no bcrypt
hash in a response, no bank details in the audit log, no API key secret in the log.
Rate limiting engaging and reporting `Retry-After`.

### End-to-end — 11 tests

Whole journeys through the HTTP API, each provisioning its own vendor, purchase
order and goods receipt rather than leaning on seeded ids — so a change to the demo
data cannot quietly turn an assertion into a tautology.

- Clean invoice → auto-approved, no human, full audit trail
- → scheduled → worker drains → settled → invoice paid
- Price creep → exception, offending line named, overridden by an authorised
  approver, audited as `invoice.override_approve`
- Duplicate → rejected, naming the original
- Illegible → review → human keys it → proceeds, fields attributed to the human
- Bank-change fraud → payment blocked → second person verifies → payment released
- Copilot: summarise → propose → confirm → audited against the *human*
- A brand-new workspace taken from registration to a paid invoice

### Performance — 9 tests

Guards against regressions invisible in a functional test: a quadratic duplicate
scan, an N+1 query behind a list endpoint, or a decision path that quietly starts
calling a model.

Thresholds are deliberately loose — a tight bound on a shared CI runner is a flaky
test, and a flaky performance test gets muted, which is worse than not having one.

- Rule extraction under 25 ms per document, so it can run inline
- Extraction cost linear in document size (documents are attacker-influenced input)
- A 20-line three-way match under 5 ms — fails if someone adds IO to the engine
- Duplicate detection not degrading quadratically with vendor history
- List and dashboard latency with 40+ invoices
- 12 concurrent ingests all succeeding with distinct invoices
- 5 concurrent approvals of one request → exactly one succeeds

---

## Bugs these tests found

Worth recording, because they are the argument for the suite:

| Found by | Bug |
|---|---|
| `test_an_exception_rolls_the_whole_unit_of_work_back` | On SQLite, savepointed inserts escaped the unit of work's rollback — an approval failing half way would leave the invoice updated and the audit row missing |
| `test_concurrent_workers_never_claim_the_same_job` | The fix for the above introduced `SQLITE_BUSY` under concurrent writers; `BEGIN IMMEDIATE` was required |
| `test_a_cheaper_price_is_not_an_exception` | The line-level price check was symmetric, so honouring a discount landed in the exception queue |
| `test_line_absent_from_the_po_is_flagged` | One shared generic word associated unrelated lines, masking `LINE_NOT_ON_PO` and reporting a price dispute instead |
| `test_the_version_advances_even_if_the_caller_forgets_to_bump` | Optimistic concurrency silently disabled itself when a caller mutated a field directly |
| `test_free_text_secrets_are_masked_too` | Inline `password=` and DSN credentials were not redacted from log text |
| Running the CLI | JSON log formatting raised on every line on Windows — `%03d` is not a `strftime` directive |
| Running the API | `--log-config /dev/null` crashes uvicorn; the Dockerfile CMD would have crash-looped |
| Starting with a real config | `CORS_ORIGINS` as a comma-separated string — the form documented in `.env.example` and compose — crashed startup, because pydantic-settings JSON-decodes list fields before validators run |

---

## Continuous integration

`.github/workflows/ci.yml`:

| Job | Asserts |
|---|---|
| **lint** | `ruff check` clean on `src` and `tests` |
| **config-check** | A placeholder secret in production **fails** the pipeline; a complete production config passes; the OpenAPI document generates |
| **test-sqlite** | The full suite with `--cov-fail-under=75` |
| **test-postgres** | Migrations apply from empty, `downgrade base` round-trips, and the pipeline runs on the production engine |
| **docker** | The image builds, becomes healthy, and does **not** run as root |
| **frontend** | Lint, `tsc --noEmit`, and a production build |

Running against both SQLite and PostgreSQL is not redundant: they differ exactly
where this system is most delicate — `SKIP LOCKED` job claiming, partial unique
indexes, and savepoint semantics.

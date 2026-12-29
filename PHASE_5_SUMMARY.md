# Phase 5 Summary — Publishing Idempotency & Crash Recovery

**Branch:** `phase-5/publishing-recovery`  
**Base:** `main`  
**Status:** Implementation committed; local/CI verification still required.  
**Merge status:** Not merged. No PR has been opened.

## Scope implemented

- Added a durable `publish_attempts` table/model and Alembic migration
  `0002_publish_attempts`.
- Persisted a stable SHA-256 correlation/idempotency key for each logical
  queue payload, with monotonically numbered attempts.
- Persisted attempt outcomes including `started`, `retryable`,
  `permanent_failure`, `ambiguous`, `published`, `simulated`, and
  `reconciled_absent`.
- Prevented a second invocation from submitting while a previous attempt is
  still recorded as `started`.
- Marked stale in-flight attempts ambiguous during stale-job recovery instead
  of assuming the provider did not publish.
- Routed uncertain provider outcomes to reconciliation rather than blind
  automatic retry.
- Updated administrator reconciliation so confirming publication or confirming
  absence also updates the durable attempt history.
- Documented provider-specific idempotency limitations and why exactly-once
  publication cannot be guaranteed uniformly across platforms.

## Tests added or extended

- Stale attempt recovery marks the attempt ambiguous.
- Attempt history retains a stable key across retry attempts.
- Active attempt suppresses duplicate invocation.
- Duplicate due-job claiming is checked.
- Ambiguous read-timeout and provider 5xx outcomes require reconciliation.
- Retryable and permanent provider failures record distinct attempt states.
- Administrator reconciliation updates the corresponding attempt record.

## Verification still required

The GitHub connector used for this change did not provide a local execution
environment, and no CI workflow run was returned for the feature branch.
Therefore, **no test or lint command is claimed as passing**.

Before merging, run the repository's normal CI checks, including:

```bash
pytest -q
ruff check .
```

Also apply the migration against a disposable test database and verify the
concurrency/recovery cases against PostgreSQL (not only SQLite).

## Known limitations and risks

1. The generated key is a local correlation and duplicate-invocation guard. It
   is not automatically sent as a provider idempotency header, because the
   supported platform APIs do not expose one consistent documented contract.
2. If a provider accepts a post and the process/database fails before the
   success transaction commits, the result remains ambiguous until reconciled.
3. Exactly-once publication cannot be guaranteed for providers without
   idempotent create operations or a reliable provider-side lookup mechanism.
4. PostgreSQL row-locking, lease expiry, and simultaneous worker/process
   behavior still require integration testing.
5. Provider-specific reconciliation lookup capabilities vary; manual
   administrator confirmation remains the safe fallback where lookup is not
   reliable.

## Changed files

- `src/db.py`
- `src/worker.py`
- `src/web_app.py`
- `alembic/versions/0002_publish_attempts.py`
- `tests/test_publishing_recovery.py`
- `tests/test_worker.py`
- `tests/test_web_app.py`
- `docs/ARCHITECTURE.md`

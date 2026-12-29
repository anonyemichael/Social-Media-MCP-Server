# Phase 12 — Observability & Operations

**Branch:** `phase-12/observability-operations`
**Base:** `integration/production-readiness`
**Status:** Implementation committed; CI verification in progress.
**PR:** Not opened yet. **Merge:** Not performed.

## Implemented

- Structured JSON logging to stdout with timestamp, severity, logger name, request ID and publishing job ID.
- Central log redaction for bearer credentials, access/refresh tokens, client secrets, API keys, passwords, cookies, sessions and OAuth query parameters.
- Request correlation middleware accepts only bounded log-safe request IDs, generates a UUID otherwise, returns `X-Request-ID`, and records request duration without logging query strings or headers.
- Separate `/health/live` and `/health/ready` endpoints; readiness verifies the database and returns HTTP 503 on failure. Existing `/health` remains for compatibility.
- Persistent worker heartbeat records, per-process identity, last-seen timestamps, processed counts and exception-type-only diagnostics.
- Publishing job IDs are attached to worker log records.
- Admin-authenticated `/ops/metrics` reports queue state counts, publishing-attempt state counts, and worker heartbeat health without exposing credentials or post content.
- Added worker heartbeat configuration, Alembic migration, regression tests and operational notes.

## Operational behavior

- Liveness is dependency-free and should be used to detect a dead API process.
- Readiness checks PostgreSQL/SQLite connectivity and should gate traffic during database outages.
- Worker health is derived from the heartbeat age and configured `WORKER_HEARTBEAT_STALE_SECONDS`; it is visible only to an authenticated dashboard administrator.
- Heartbeats are per process. Stale rows are retained as history and become unhealthy automatically.
- Logs never intentionally include request headers, cookies, query strings or token values. The redaction filter is defense in depth, not permission to log secrets.

## Verification

CI has not yet completed for the latest implementation commit. Phase 12 is not complete until Ruff, the full pytest suite and Alembic offline DDL checks pass on this branch and on the final integrated branch.

## Migration integration

This phase adds a separate Alembic head for `worker_heartbeats`. The final integration must create a merge revision covering all phase heads and restore a single-head `alembic upgrade head` verification.

## Remaining review

- Inspect JSON logs and heartbeat behavior in the actual deployment runtime.
- Confirm the worker process has DB write access for its heartbeat table.
- Verify health probe paths in the deployment configuration.
- Review heartbeat staleness threshold against the deployed worker polling interval.

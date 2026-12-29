# Phase 6 — Scheduling & Queue Management

**Branch:** `phase-6/scheduling-queue`
**Base:** `integration/production-readiness`
**Status:** Implementation committed; verification in progress.
**PR:** Not opened yet. **Merge:** Not performed.

## Implemented

- Normalized ISO-8601 schedule inputs with offsets to UTC; legacy naive values retain explicit UTC interpretation.
- Added queue priority (0-100) with deterministic claim ordering: priority descending, then scheduled UTC time, creation time, and UUID.
- Added request fingerprinting to make identical queue-creation retries idempotent.
- Added cancellation for pending-review and approved posts through MCP and the dashboard.
- Made cancellation atomic with worker claiming through PostgreSQL row locks; publishing and ambiguous posts cannot be cancelled.
- Hardened dashboard rescheduling: malformed and past timestamps return HTTP 400 rather than producing a server error; the dashboard field is explicitly labelled UTC.
- Added a migration for priority, request fingerprint, and the scheduling index.
- Added regression tests for duplicate queue requests, timezone-offset normalization, priority validation/order, MCP cancellation, dashboard CSRF cancellation, in-flight cancellation protection, and past-time rescheduling.

## Verification

CI has not yet run on this implementation commit. The phase is not complete until Ruff, the full pytest suite, and Alembic migration verification pass on the branch and then on the combined integration branch.

## Migration note

This phase's migration is intentionally based on the initial schema while the independent phase migrations are being integrated. The final integration step must add a proper Alembic merge revision so deployment has one unambiguous head.

## Remaining review

- Verify priority ordering against the Phase 13 concurrent claim implementation.
- Verify dashboard and MCP behavior after the complete integration merge.
- Confirm all provider scheduling edge cases remain covered by the full suite.


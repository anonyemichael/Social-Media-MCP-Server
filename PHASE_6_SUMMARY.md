# Phase 6 — Scheduling & Queue Management

**Branch:** `phase-6/scheduling-queue`  
**Base:** `main`  
**Status:** Not implemented — audit/reconnaissance only  
**PR:** Not opened  
**Merge:** Not performed

## Repository baseline inspected

The branch was created from the latest inspected `main` commit (`5e18b72`).

Relevant existing implementation:
- `src/db.py` — queue models, statuses, UTC helpers and database session handling.
- `src/worker.py` — scheduled publishing worker and retry/recovery behavior.
- `src/mcp_server.py` — MCP queue, review, edit and approval tools.
- `src/web_app.py` — dashboard queue operations and scheduling endpoints.
- `alembic/versions/0001_initial_schema.py` — initial queue schema.
- `tests/test_worker.py` — existing worker tests.

## Phase 6 scope still to complete

- Audit scheduled publishing and worker queue behavior end to end.
- Normalize timezone-aware inputs and persist scheduling timestamps in UTC.
- Support reliable scheduling across timezones and daylight-saving transitions.
- Add safe rescheduling and cancellation.
- Add queue prioritization and bounded concurrency.
- Prevent duplicate scheduling and concurrent duplicate claims.
- Recover missed schedules after worker downtime.
- Improve retry/backoff and queue status visibility.
- Enforce approval requirements at the point of publication.
- Add tests for timezone boundaries, DST, worker downtime, retries and concurrent scheduling.
- Update API/MCP documentation.

## Verification

No implementation changes or test runs have been completed for this phase. Do not treat this branch as production-ready or merge it until the full scope is implemented and the test suite passes.

## Constraints

- Keep all Phase 6 work on this dedicated branch.
- Preserve existing functionality.
- Do not implement other phases.
- Do not add paid services.
- Open one PR against the integration branch if available, otherwise `main`.
- Do not merge the PR.

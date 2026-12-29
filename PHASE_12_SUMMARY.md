# Phase 12 — Observability & Operations

**Branch:** `phase-12/observability-operations`  
**Base:** `main`  
**Status:** In progress — implementation and verification outstanding.

## Objective

Improve production observability and operational reliability without introducing new paid infrastructure. Prefer existing application components, free tooling, and self-hostable solutions.

## Scope

- Structured, correlation-aware logging across the API, MCP server, database operations, and background workers.
- Secret-safe logging that redacts credentials, OAuth tokens, cookies, authorization headers, and personal tokens.
- Separate liveness and readiness checks, including meaningful dependency status.
- Worker heartbeat/liveness and queue visibility.
- Operational metrics for job success, failure, retries, processing latency, and queue state.
- Actionable error diagnostics without exposing sensitive data.
- Graceful shutdown, interrupted-job recovery, and reliable worker lifecycle handling.
- Backup, restore, and database migration recovery procedures.
- Operational tests and deployment/operations documentation.

## Initial audit of `main`

The inspected baseline already includes:

- A FastAPI `/health` endpoint that checks database connectivity.
- SQLAlchemy audit logging.
- A separate publishing worker with retry and stale-job recovery logic.
- Docker Compose health checks for PostgreSQL and the API.
- Ruff, pytest, and Alembic offline migration checks in CI.

Identified areas to strengthen:

1. The health endpoint combines service and database status; distinct liveness and readiness semantics are needed.
2. Request, correlation, and job identifiers need consistent propagation through logs.
3. Logging needs an explicit redaction policy and tests to prevent secret leakage.
4. Worker heartbeat and queue state need to be observable independently of process logs.
5. Job outcomes, retry counts, and processing latency need consistent operational metrics.
6. Shutdown and recovery behavior need explicit tests and operator guidance.
7. Backup/restore and migration recovery procedures need documented, repeatable steps.

## Implementation and verification checklist

- [ ] Add structured logging and correlation/request/job context.
- [ ] Add and test centralized sensitive-value redaction.
- [ ] Implement liveness and readiness endpoints.
- [ ] Add worker heartbeat and queue-health visibility.
- [ ] Add job outcome, retry, and latency metrics using existing/self-hostable infrastructure.
- [ ] Improve safe diagnostic context for failures.
- [ ] Harden graceful shutdown and worker recovery.
- [ ] Document backup, restore, and migration recovery procedures.
- [ ] Add operational and regression tests.
- [ ] Update deployment documentation.
- [ ] Run Ruff, the complete pytest suite, and Alembic migration checks; fix all failures.
- [ ] Open one pull request against the integration branch, or `main` if no integration branch is available.

## Guardrails

- Work only on `phase-12/observability-operations`.
- Do not merge this branch or change `main`.
- Do not implement other phases.
- Do not add paid services or new infrastructure costs without explicit approval.
- Do not claim completion until implementation, tests, and documentation are finished and verified.

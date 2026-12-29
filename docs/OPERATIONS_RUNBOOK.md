# Operations Runbook

## Health probes

- `GET /health/live`: process liveness only; no dependency checks.
- `GET /health/ready`: readiness; returns HTTP 200 only when the database responds to `SELECT 1`, otherwise HTTP 503.
- `GET /health`: compatibility health response retained for existing monitoring.

Configure the deployment's liveness probe to use `/health/live` and readiness probe to use `/health/ready`.

## Worker monitoring

The worker writes one heartbeat row per process to `worker_heartbeats`. The row contains worker ID, startup time, last-seen time, processed count and the last exception type. It deliberately does not store exception messages, tokens or request payloads.

`WORKER_HEARTBEAT_STALE_SECONDS` controls when a worker is considered stale (default 90 seconds). Set it comfortably above the worker polling interval plus expected tick duration. Inspect authenticated `/ops/metrics` for queue counts, publishing attempt states and worker health.

A missing or stale heartbeat means the worker is not currently reporting. It does not prove whether a process is dead or whether a deployment has paused it.

## Log handling

Logs are JSON on stdout. Correlation fields:

- `request_id`: HTTP request correlation ID; returned in the `X-Request-ID` response header.
- `job_id`: queued post UUID while a publishing job is processed.

Do not add authorization headers, cookies, OAuth tokens, storage credentials or raw provider payloads to log statements. The redaction filter is a secondary safeguard and cannot replace safe logging practices.

## Backup and restore

Back up PostgreSQL using the provider's supported consistent snapshot or `pg_dump` workflow. Keep backups encrypted and access-controlled. Before a production migration, take and verify a fresh backup.

A restore should be rehearsed in a separate database first. Restore the backup, apply the repository's Alembic migrations to the intended revision, and run the health/readiness and application regression checks before switching traffic.

Never run a destructive downgrade against production as a recovery strategy. Prefer restoring a verified backup or applying a forward corrective migration. Preserve the original database until the restored service is validated.

## Migration recovery

1. Stop publishing workers before applying a schema migration that changes queue or worker tables.
2. Take a consistent database backup and record the current Alembic revision(s).
3. Apply migrations using the release's pinned code and environment.
4. Verify the Alembic revision table, readiness endpoint and queue state.
5. Start workers and confirm fresh heartbeat rows and expected queue processing.
6. If migration fails, preserve logs and database state; restore the backup or apply a reviewed forward fix.

# Cloudflare migration hand-off

This document is the authoritative hand-off for continuing and verifying this branch
(`cloudflare/workers-d1-migration`). **Do not merge into `main` until all release gates,
including live Cloudflare preview runtime verification, pass.**

## Chosen architecture

- **Compute:** Cloudflare Python Workers (`Default(WorkerEntrypoint)` handling `fetch`, `queue`, and `scheduled`).
- **Relational database:** PostgreSQL reached through Cloudflare Hyperdrive (`DB_USE_NULL_POOL=true` so Hyperdrive handles pooling externally).
- **Media object storage:** Cloudflare R2 native binding (`src/r2_storage.py`, zero `boto3`, zero temp files) with pure-Python image header inspection (`src/media_inspect.py`), fail-closed remote video metadata verification (`MEDIA_VERIFIER_URL`), and expiring HMAC-SHA256 signed `/media/{key}` delivery.
- **Publishing jobs:** Cloudflare Queues (`PUBLISH_QUEUE` + DLQ) backed by a PostgreSQL transactional outbox (`publish_outbox`, Alembic revision `0005_publish_outbox`).
- **Scheduled work:** Cron Triggers (`* * * * *` for stale recovery + outbox enqueue/dispatch + heartbeat; `0 3 * * *` for daily orphaned R2 media cleanup).
- **Source of truth:** PostgreSQL. Do not port to D1 as part of this branch.

Hyperdrive is a connection pool/proxy, not a database. It requires an existing PostgreSQL
server. Do not provision paid database products or enable billing without explicit approval.

## Implemented on this branch

- **Unified Worker entrypoint** (`cloudflare/worker.py`):
  - `Default(WorkerEntrypoint)` implementing `fetch` (FastAPI + MCP via `workers.asgi`), `queue` (idempotent publish consumer + DLQ handler with explicit per-message `ack()` / `retry()`), and `scheduled` (UTC Cron scheduler + daily R2 orphan cleanup).
  - Dynamic settings provider (`src/config.py:set_settings_provider`) ensures every module receives active Worker bindings and fails closed if `HYPERDRIVE` is missing.
  - Lazy imports for `boto3` and `Pillow` in `src/storage.py` so Worker runtime imports succeed without native S3/imaging dependencies.
- **Database & Hyperdrive** (`src/db.py`, `alembic/versions/0005_publish_outbox.py`, `cloudflare/runtime_config.py`):
  - `normalize_hyperdrive_url` (forces `postgresql+psycopg://`, rejects SQLite/non-PG).
  - `NullPool` support (`DB_USE_NULL_POOL=true`) and automatic engine reconfiguration if Hyperdrive URL changes.
  - `publish_outbox` table with single linear Alembic head (`0005_publish_outbox`) and PostgreSQL offline DDL verified.
  - Split DB sessions from external HTTP I/O in `src/analytics_tools.py` (no connection held open across provider calls).
- **Native R2 storage & pure-Python inspection** (`src/r2_storage.py`, `src/media_inspect.py`):
  - Async R2 binding adapter (`put_bytes`, `get_bytes`, `get_object_with_metadata`, `head_object`, `list_keys`, `delete_object_async`), key traversal rejection, `max_bytes` checks, SSRF & redirect-hop validation, SHA-256 deduplication strictly scoped by `owner_sub` (fixing cross-tenant dedupe theft in both `src/r2_storage.py` and `src/storage.py`).
  - Pure-Python image verification (PNG, GIF, JPEG, WebP) with decompression-bomb bounds and MIME mismatch rejection.
  - Video metadata verification fails closed unless `MEDIA_VERIFIER_URL` is configured (never silently accepts unverified video).
  - HMAC-SHA256 signed `/media/{key}` delivery endpoint in `src/web_app.py`.
- **Platform adapters** (`src/adapters/{youtube,tiktok,x_twitter,linkedin}.py`):
  - Switched from local temp files (`download_to_temp`) to bounded `read_storage_bytes(...)` across all media-uploading adapters.
- **Transactional outbox, Queues & Cron** (`src/outbox.py`, `src/mcp_server.py`, `src/web_app.py`, `src/templates/dashboard.html`):
  - Atomic `enqueue_due_posts_to_outbox` (UTC priority ordering, `FOR UPDATE SKIP LOCKED` on PostgreSQL) -> commit -> `dispatch_pending_outbox` with exponential backoff and DLQ escalation.
  - Idempotent `consume_publish_message` checking `outbox` and `post_queue` state/schedule inside row-locked transactions: duplicate delivery is a no-op; cancelled/rejected/rescheduled posts ACK without publishing; ambiguous provider errors move to `RECONCILIATION_REQUIRED` + `DEAD_LETTER` without blind retries.
  - `cancel_pending_outbox_for_post` integrated into dashboard reject/cancel/edit and MCP reject/cancel/edit flows.
  - Dashboard and `/ops/metrics` surface `execution_mode`, `outbox_by_status`, and `cloudflare-cron` heartbeat health.
- **Wrangler config & observability** (`cloudflare/wrangler.toml`):
  - Logs AND traces enabled (`[observability]` + `[observability.traces]`).
  - `[[hyperdrive]]`, `[[r2_buckets]]`, `[[queues.producers]]`, `[[queues.consumers]]` (main + DLQ), `[triggers] crons`, `[env.preview]` isolated preview config, and safe production defaults (`DRY_RUN="true"`, `AUTH_DISABLED="false"`, `ALLOW_MCP_APPROVAL="false"`).
- **Automated tests** (`tests/test_cloudflare_integration.py`, `cloudflare/test_runtime_config.py`):
  - Pure-Python image/video inspection, native R2 CRUD/signing/SSRF/tenant isolation/orphan cleanup, outbox+queue+cron E2E, duplicate delivery, cancel/reschedule race, dispatch failure backoff & DLQ, ambiguous 503 reconciliation, concurrent consumer race, DST/UTC boundary, all 5 platform adapters with `NativeR2Storage`, live X adapter with R2 bytes, FastAPI signed `/media/` + dashboard + `/ops/metrics`, MCP `stage_media_from_url` with R2, and `WorkerEntrypoint` contract tests.

## Provisioned Cloudflare resources (preview)

Account: `db32c540f5724b352d75e613ed91e456` (`anonyemichael6.workers.dev`)

- **R2 (existing):** `social-media-mcp` (top-level / future prod, `r2.dev` public URL disabled)
- **R2 (preview, isolated):** `social-media-mcp-preview` (`WEUR`, Standard)
- **Queue (preview):** `social-media-mcp-publish-preview` (`4b8513013c0f47bdaa2a5e3622f3a52e`, 24h retention)
- **DLQ (preview):** `social-media-mcp-publish-preview-dlq` (`97bf378540e547f6838519de10cafc98`, 24h retention)
- **Hyperdrive (preview):** Not yet created — requires an existing PostgreSQL database URL.

## Remaining live runtime gates (require Cloudflare preview + PostgreSQL)

Local automated tests pass in CPython with mocked Cloudflare bindings and SQLite. Before
merging into `main` or enabling `DRY_RUN=false`:

- [ ] Provision/select an approved PostgreSQL database and run `alembic upgrade head` against it.
- [ ] Create the preview Hyperdrive config (`HYPERDRIVE`) pointing to that PostgreSQL database.
- [ ] Add GitHub Actions secrets: `CLOUDFLARE_API_TOKEN` (scoped Workers/R2/Queues/Hyperdrive token), `CLOUDFLARE_ACCOUNT_ID` (`db32c540f5724b352d75e613ed91e456`), and `PREVIEW_HYPERDRIVE_CONFIG_ID`.
- [ ] Configure Worker secrets for `[env.preview]` (`FERNET_KEY`, `SESSION_SECRET`, `DASHBOARD_ADMIN_TOKEN`, `OAUTH_ISSUER_URL`, `OAUTH_JWKS_URL`, `OAUTH_AUDIENCE`, `ALLOWED_OWNER_SUB`, etc.) in the Cloudflare dashboard or via `wrangler secret put --env preview`.
- [ ] Trigger `.github/workflows/cloudflare-worker.yml` via `workflow_dispatch` with `deploy_preview=true` (it runs `uv run pywrangler deploy --env preview` and smoke-tests `/health/live`, `/health/ready`, `/health`, `/.well-known/oauth-protected-resource`, and unauthenticated `/mcp` returning `401`).
- [ ] Verify psycopg 3 binary compatibility and concurrent request behavior under Hyperdrive, dashboard login/CSRF/approve/cancel, signed R2 media delivery, Cron Trigger execution, Queue consumer + DLQ, and OAuth JWKS verification on preview.
- [ ] Configure `MEDIA_VERIFIER_URL` if video uploads will be accepted on Workers.
- [ ] Test rollback procedure before enabling `DRY_RUN=false` or production traffic.

## Local verification commands

From repository root:

```bash
pytest -q tests/test_cloudflare_integration.py
PYTHONPATH=cloudflare pytest -q cloudflare/test_runtime_config.py
ruff check src tests cloudflare
alembic -x url=postgresql+psycopg://user:pass@localhost:5432/social_mcp upgrade head --sql > /dev/null
python -m compileall -q cloudflare/worker.py cloudflare/runtime_config.py src
```

From `cloudflare/` (with Python 3.13 + `uv`):

```bash
uv sync
uv run pywrangler dev
```

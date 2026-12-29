# Cloudflare migration hand-off

This document is the authoritative hand-off for continuing this work. Read it before
creating resources, adding secrets, merging this branch, or enabling production traffic.

## Chosen architecture

- **Compute:** Cloudflare Python Workers (ASGI entrypoint for the existing FastAPI app).
- **Relational database:** PostgreSQL reached through Cloudflare Hyperdrive.
- **Media object storage:** Cloudflare R2 (native R2 binding preferred over boto3/S3 signing).
- **Publishing jobs:** Cloudflare Queues, backed by a PostgreSQL transactional outbox.
- **Scheduled work:** Cron Triggers enqueue due work; consumers perform publishing.
- **Cache/rate-limit support:** Workers KV only where durable correctness is not required.
- **Source of truth:** PostgreSQL. Do not port to D1 as part of this plan unless PostgreSQL
  becomes unavailable or unaffordable and a separately reviewed data migration is approved.

Hyperdrive is a connection pool/proxy, not a database. It needs an existing PostgreSQL
server. The PlanetScale creation option in the Cloudflare dashboard creates a separately
billed database product. Do not click through provisioning or enable billing without first
checking the current provider pricing and getting approval.

## What exists on this branch

- `worker.py`: ASGI entrypoint wrapping `src.web_app.create_app()`.
- `runtime_config.py`: tested pure helpers for Worker binding mapping and PostgreSQL URL
  normalization; it refuses to fall back to SQLite if Hyperdrive is missing.
- `wrangler.toml`: Hyperdrive binding placeholder, production-safe defaults, no automatic
  production routing.
- `pyproject.toml`: Worker runtime dependencies plus the root application package.
- `.github/workflows/cloudflare-worker.yml`: validation workflow and gated manual deployment
  placeholder. Deployment must remain disabled until the completion gates below pass.
- `test_runtime_config.py`: CPython unit tests for fail-closed DB configuration.

## Current completion state

This is a **compatibility foundation**, not a finished Cloudflare port. The current CI passing
proves the existing application tests and basic Worker syntax/dependency setup pass; it does
not prove the app runs inside the Cloudflare runtime. No Cloudflare account resource was
created and no production deployment has happened.

## Required work, in order

### 1. Runtime compatibility proof
- [ ] Pin the supported Workers Python runtime/toolchain versions and document the tested
  compatibility date.
- [ ] Build and run the Worker locally with `pywrangler dev`.
- [ ] Verify ASGI lifespan behaviour and that FastMCP session manager starts correctly.
- [ ] Verify the MCP Streamable HTTP handshake, initialized notification, tool listing,
  tool invocation, auth challenge and DNS-rebinding/Host checks.
- [ ] Verify FastAPI templates/static assets and every dashboard route.
- [ ] Test startup failure when required secrets or Hyperdrive are missing.

### 2. PostgreSQL / Hyperdrive
- [ ] Choose an existing PostgreSQL provider that fits the budget. Hyperdrive does not supply
  PostgreSQL. If a free provider is chosen, verify its current inactivity/expiry limits.
- [ ] Create Hyperdrive config against that PostgreSQL endpoint; keep origin credentials in
  Cloudflare, never in Git.
- [ ] Verify psycopg 3 binary compatibility in Workers. Confirm connection reuse, transaction
  semantics, prepared statements, timeouts and error recovery.
- [ ] Audit sync SQLAlchemy work executed inside async FastAPI routes. Measure event-loop
  blocking and concurrent requests under Workers. Do not add a process-global lock as a
  workaround. Move blocking DB operations to a supported execution pattern or refactor
  affected handlers to async SQLAlchemy if needed.
- [ ] Run all Alembic migrations against a disposable PostgreSQL database and validate every
  index, constraint, enum and JSONB expression.
- [ ] Test pool limits and Hyperdrive limits under concurrency.

### 3. R2 media adapter
- [ ] Replace boto3 operations with a native R2 binding adapter.
- [ ] Preserve tenant ownership checks, object key randomization, bounded streaming, download
  timeouts, MIME sniffing, checksums, file size limits and SSRF/DNS-rebinding/redirect checks.
- [ ] Do not buffer unbounded media in Worker memory.
- [ ] Remove local temporary-file assumptions and subprocess/ffprobe usage.
- [ ] Implement video metadata verification using a compatible service/runtime or explicitly
  reject video uploads until verification is available. Never accept unverified video silently.
- [ ] Test upload, download, deletion, orphan cleanup, presigned/public delivery and cross-tenant
  access denial.

### 4. Durable publishing and recovery
- [ ] Add an outbox table and transactional outbox repository in PostgreSQL.
- [ ] Enqueue only after the database transaction commits.
- [ ] Implement Queue producer and consumer with bounded batch sizes, retry policy and DLQ.
- [ ] Make consumer idempotent using persisted attempt identity; duplicate Queue delivery must
  not cause a duplicate provider post.
- [ ] Reconcile uncertain provider outcomes before retrying.
- [ ] Persist state transitions and audit records before/after every provider side effect.
- [ ] Keep `DRY_RUN=true` until all provider credentials, approval controls and recovery tests
  pass.

### 5. Scheduling
- [ ] Add Cron Trigger to find due approved posts in UTC and enqueue outbox jobs.
- [ ] Ensure reschedule/cancel races cannot publish stale jobs.
- [ ] Preserve priority, per-account limits, concurrency controls and duplicate prevention.
- [ ] Test daylight-saving transitions and UTC boundaries.

### 6. Platform API compatibility
- [ ] Verify YouTube, TikTok, Instagram, X and LinkedIn adapters under Workers outbound
  networking, redirect, timeout, payload-size and upload constraints.
- [ ] Test token refresh races and encrypted token persistence.
- [ ] Keep provider-specific permission/scopes and API compliance checks intact.

### 7. Security and observability
- [ ] Port OAuth issuer/audience/JWKS verification, PKCE, CSRF, cookie security and callback
  allowlists.
- [ ] Verify tenant isolation on every route and MCP tool using negative cross-tenant tests.
- [ ] Add structured logs with request/correlation IDs; never log tokens or media URLs containing
  secrets.
- [ ] Configure usage alerts/limits for Workers, Hyperdrive, Queues and R2; document overage
  behaviour and fail-safe handling.

### 8. Release gates
- [ ] All existing repository tests pass.
- [ ] Worker runtime smoke tests pass on Cloudflare preview.
- [ ] MCP protocol and dashboard tests pass.
- [ ] PostgreSQL migrations and concurrent transaction tests pass.
- [ ] R2 security and media tests pass.
- [ ] Queue duplicate-delivery, crash-recovery, retry and DLQ tests pass.
- [ ] OAuth and cross-tenant security tests pass.
- [ ] All five provider adapter contract tests pass.
- [ ] Staging smoke tests pass with dry-run publishing.
- [ ] A rollback procedure is tested.
- [ ] Only then enable live publishing and production traffic.

## Continue locally

From the repository root:

```bash
cd cloudflare
uv sync
uv run pytest test_runtime_config.py -q
uv run python -m compileall -q worker.py runtime_config.py ../src
uv run pywrangler dev
```

Use local test credentials and a disposable PostgreSQL database. Never paste secrets into
ChatGPT, issues, PR comments or committed files.

## Cloudflare setup checklist (only after runtime proof)

1. Create/choose a PostgreSQL database with a verified acceptable price and retention policy.
2. Create Hyperdrive config and note its ID.
3. Create an R2 bucket and configure the native binding when the adapter is implemented.
4. Create Queues and a dead-letter queue after the outbox consumer is implemented.
5. Add Cron only after scheduler tests pass.
6. Configure Worker variables and secrets using the Cloudflare dashboard or Wrangler secret
   commands. Do not place secret values in `wrangler.toml`.
7. Deploy to a preview Worker first, run smoke tests, then explicitly promote to production.

## Important limitations

- A passing GitHub Actions syntax check is not proof of Cloudflare runtime compatibility.
- A passing existing CI suite is not proof of the new runtime works.
- Hyperdrive is not a free PostgreSQL database; check the chosen database provider.
- Free-tier quotas and expiry rules can change. Verify them in official product pricing before
  deployment.
- Do not switch to D1 merely to avoid choosing a PostgreSQL provider; D1 requires a separate
  schema/query/transaction migration and new parity tests.

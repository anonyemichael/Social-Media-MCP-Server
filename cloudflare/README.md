# Cloudflare compatibility and deployment

This branch targets **Cloudflare Python Workers + Hyperdrive + PostgreSQL**. It does not
replace the production database with D1 and does not create a PlanetScale database.

## Why this architecture

Cloudflare currently supports FastAPI in Python Workers. Hyperdrive supports PostgreSQL
from Python Workers using psycopg, pg8000 or asyncpg, and supports synchronous SQLAlchemy.
The existing application uses FastAPI and synchronous SQLAlchemy, so this is the lowest-risk
runtime direction. See the official references:

- https://developers.cloudflare.com/workers/languages/python/packages/fastapi/
- https://developers.cloudflare.com/hyperdrive/examples/python-workers/
- https://developers.cloudflare.com/hyperdrive/platform/pricing/

Hyperdrive is a connection/pooling layer, not a database. It requires an existing PostgreSQL
database. Creating PlanetScale from the Cloudflare dashboard bills PlanetScale separately;
do not create it under a $0 requirement without reviewing its current pricing.

## Start here

Read [CONTINUATION.md](CONTINUATION.md) before continuing. It is the detailed hand-off, ordered implementation plan, release gates, and Cloudflare setup checklist.

Run the local configuration tests from this directory:

```bash
uv sync
uv run pytest -q test_runtime_config.py
uv run python -m compileall -q worker.py runtime_config.py ../src
```

The GitHub workflow currently validates dependencies, configuration tests and syntax only. It intentionally does not deploy.

## Current branch status

The Worker entrypoint and Hyperdrive binding are a deployment foundation, not a completed
production port. **Do not expose this Worker to production traffic yet.** The following
compatibility work is mandatory before deployment:

1. **Database concurrency:** Cloudflare documents synchronous SQLAlchemy support but calls
   out serialization/locking for synchronous DB work. Audit every sync session call from
   async routes and background tasks; implement a safe request-scoped DB execution strategy
   and test concurrent invocations. Do not rely on a global blocking lock.
2. **Media storage:** current `src/storage.py` uses boto3, local temporary files, Pillow and
   subprocess/ffprobe. Replace the boto3 path with a tested R2 binding adapter and remove
   filesystem/subprocess assumptions. Keep SSRF protections, bounded streaming, MIME checks,
   size limits and tenant ownership. Video metadata inspection needs a Workers-compatible
   implementation; do not silently accept uninspected video.
3. **Publishing worker:** current `src/worker.py` is a long-running polling process. Workers
   are request/event driven. Port job execution to Queues with durable outbox records,
   idempotent delivery, retry/dead-letter handling and reconciliation. A queue message must
   never be treated as proof that a platform post was published.
4. **Scheduling:** port due-post discovery to Cron Triggers only after the outbox and recovery
   tests pass. Preserve UTC handling, cancellation, rescheduling, priority and duplicate
   prevention.
5. **MCP transport:** verify the existing Python MCP SDK Streamable HTTP transport and
   OAuth middleware under the Workers ASGI adapter with protocol-level tests.
6. **OAuth and secrets:** verify JWKS retrieval, token validation, cookies, CSRF, PKCE,
   callback URLs and all platform OAuth exchanges from the Workers runtime.
7. **Platform adapters:** verify each of the five providers under Workers networking, timeout,
   redirect, response-body and upload constraints.
8. **Dashboard:** verify template/static asset loading and all dashboard flows. Do not drop
   the existing dashboard during the port.

## Database and free-tier notes

- Hyperdrive is available on Workers Free with a documented allowance of 100,000 database
  statements per day. Exceeding the allowance causes operations to fail until reset.
- Hyperdrive does not include a PostgreSQL database.
- PlanetScale database charges are separate from Hyperdrive.
- Keep the database provider free/approved before configuring Hyperdrive. Never create a
  billable database or upgrade a plan automatically.
- Cloudflare Queues Free includes 10,000 operations/day and 24-hour message retention;
  retries consume operations. Design the outbox and recovery logic around those constraints.
- R2 Standard currently includes a monthly free allowance, but storage/operation overages can
  incur charges. Set usage alerts and quotas before production.

## Local development

Install Node.js, `uv`, and Python 3.13. From this directory:

```bash
uv sync
uv run pywrangler dev
```

Configure a local `.dev.vars` file with non-production test settings and a Hyperdrive local
connection override. Never commit `.dev.vars`, credentials, OAuth secrets, database URLs or
token-encryption keys.

## Deployment requirements

The future deployment workflow will require GitHub Actions secrets:

- `CLOUDFLARE_API_TOKEN`
- `CLOUDFLARE_ACCOUNT_ID`
- `HYPERDRIVE_CONFIG_ID`

The Hyperdrive config must already point to a PostgreSQL database. Required application
secrets (OAuth issuer/JWKS/audience, encryption/session/admin secrets, platform OAuth
credentials, and media credentials) must be configured as Worker secrets before live
features are enabled.

The deploy workflow is intentionally manual and gated. It must not run until compatibility
tests are green and the database/media prerequisites are configured.

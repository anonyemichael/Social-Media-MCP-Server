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

All Cloudflare architecture components are implemented and integrated on
`cloudflare/workers-d1-migration` (Worker `fetch`/`queue`/`scheduled` entrypoint, Hyperdrive
URL normalization & `NullPool`, Alembic `0005_publish_outbox`, native R2 binding adapter +
signed `/media/` delivery, pure-Python image inspection & fail-closed remote video verifier,
transactional outbox + Queue consumer/DLQ, Cron scheduler, temp-file-free platform adapters,
tenant-safe media deduplication, dashboard/metrics outbox integration, and observability logs
and traces).

**Do not merge into `main` or expose production traffic yet.** Live Cloudflare preview
runtime verification (with a real PostgreSQL/Hyperdrive instance, R2 bucket, Queues, and
`pywrangler dev`/preview deployment) is still required because local/CI environments do not
have provisioned Cloudflare account resources. See [CONTINUATION.md](CONTINUATION.md) for the
remaining live release gates.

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

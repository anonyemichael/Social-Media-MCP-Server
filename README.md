# Social Media MCP Server

A self-hosted social publishing server that lets AI assistants prepare, validate, schedule, and manage posts for **YouTube, TikTok, Instagram, X, and LinkedIn**.

It combines an MCP server, a FastAPI application, a review dashboard, PostgreSQL, S3-compatible media storage, and a separate publishing worker.

> **Publishing safety:** Posts enter the review queue first. Keep `DRY_RUN=true` during setup and testing. A dry run is a simulation, not proof of a successful platform publication. Simulated posts are marked `simulated` and are not counted as published.

## What it does

- Connects social accounts through each platform's OAuth flow.
- Stages image and video media in Cloudflare R2 or another S3-compatible object store with SSRF-safe fetching, content inspection, strict download limits, and duplicate detection.
- Validates drafts against platform-specific text and media requirements.
- Places drafts in a human review queue before publishing.
- Schedules approved posts for the publishing worker.
- Tracks publishing status, retries, token health, and audit events.
- Uses capped jittered retries and puts ambiguous crash outcomes into a manual reconciliation state to reduce duplicate publishing.
- Exposes tools to compatible AI clients through MCP Streamable HTTP.

## Supported platforms

| Platform | Adapter | Implementation |
| --- | --- | --- |
| YouTube | `src/adapters/youtube.py` | Included |
| TikTok | `src/adapters/tiktok.py` | Included |
| Instagram | `src/adapters/instagram.py` | Included |
| X | `src/adapters/x_twitter.py` | Included |
| LinkedIn | `src/adapters/linkedin.py` | Included |

Platform API access, app review, scopes, account type, and subscription requirements are controlled by each platform. An adapter in this repository does not guarantee that every account is approved for publishing.

## How the system works

```text
AI client
   |
   | MCP over HTTPS + OAuth 2.1
   v
FastAPI / MCP server ---- Admin dashboard
   |
   +---- PostgreSQL (accounts, queue, audit log)
   |
   +---- R2 / S3 (media files)
                 ^
                 |
          Publishing worker
                 |
       YouTube / TikTok / Instagram
              X / LinkedIn
```

1. Connect a social account from the admin dashboard.
2. Stage media and create a draft with an AI client.
3. Validate the draft and send it to the review queue.
4. Review and approve or reject the post.
5. The worker publishes approved posts when their scheduled time arrives.

See [Architecture](docs/ARCHITECTURE.md) for component responsibilities, runtime boundaries, and media-storage security controls.

## Repository structure

```text
.
├── .github/workflows/   # CI and repository automation
├── alembic/             # Database migrations
├── docs/                # Architecture and deployment guides
├── scripts/             # Setup and preflight utilities
├── src/
│   ├── adapters/         # Platform-specific publishing adapters
│   ├── templates/        # Dashboard and login templates
│   ├── config.py         # Environment configuration
│   ├── db.py             # Database models and sessions
│   ├── mcp_server.py     # MCP tools
│   ├── security.py       # OAuth, JWT, and token security
│   ├── storage.py        # Media and object storage
│   ├── validators.py     # Draft validation
│   ├── web_app.py        # FastAPI application and dashboard
│   └── worker.py         # Background publishing worker
├── tests/                # Automated tests
├── .env.example          # Configuration template (no real secrets)
├── docker-compose.yml    # Local/container service orchestration
├── Dockerfile            # Application image
└── pyproject.toml        # Dependencies and tool configuration
```

## Requirements

- Python 3.12+
- Docker Engine and Docker Compose v2 for the container setup
- PostgreSQL 16 for production
- Cloudflare R2 or another S3-compatible bucket for media
- OAuth applications and credentials for the social platforms you intend to connect
- An OAuth 2.1 / OpenID Connect provider for authenticating remote MCP clients

## Local development

### 1. Create a virtual environment

**Windows PowerShell**
```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

**macOS / Linux**
```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e ".[dev]"
```

### 2. Configure environment

Copy `.env.example` to `.env`, then set the values needed for your environment. Local tests can use SQLite. Production should use PostgreSQL and properly configured object storage and OAuth credentials.

Generate application secrets with:

```bash
python scripts/generate_secrets.py
```

Validate the environment:

```bash
python scripts/preflight_check.py
```

For strict production validation:

```bash
python scripts/preflight_check.py --production
```

Never commit `.env`, access tokens, private keys, or real platform credentials.

### 3. Run tests and lint

```bash
pytest -v
ruff check src tests
```

The CI workflow runs linting, the test suite, and an Alembic PostgreSQL offline migration check.

## Run with Docker Compose

1. Copy `.env.example` to `.env` and configure required values.
2. Keep `DRY_RUN=true`.
3. Start the stack:

```bash
docker compose up -d --build
```

4. Inspect service logs:

```bash
docker compose logs -f mcp_web queue_worker
```

5. Check the API health endpoint at `https://your-domain/health`.

The Compose stack includes PostgreSQL, a one-shot migration service, the API/MCP application, the publishing worker, and Caddy for HTTPS. See the [Deployment Guide](docs/DEPLOYMENT.md) for detailed setup and OAuth callback instructions.

## MCP tools

The MCP server exposes tools for listing connected accounts and token health, staging media, validating drafts, managing the review queue, and refreshing/reporting official platform analytics. Analytics snapshots preserve historical measurements without inventing unavailable metrics.

The interface includes account discovery, secure media staging, draft validation, review-queue management, safe post lookup, and paginated media/history reads. Tool names and argument schemas are defined in `src/mcp_server.py`. See the [MCP Tool Reference](docs/MCP_TOOL_REFERENCE.md) for the complete tool list, response contracts, safety rules, and workflow examples.

## Configuration and safety

- `DRY_RUN=true`: simulate publishing while testing.
- `AUTH_DISABLED=false`: keep authentication enabled for remote use.
- `COOKIE_SECURE=true`: use secure dashboard cookies behind HTTPS.
- `YOUTUBE_PRIVACY_STATUS=private`: conservative YouTube default.
- `TIKTOK_PRIVACY_LEVEL=SELF_ONLY`: conservative TikTok default.
- `TIKTOK_UPLOAD_MODE=FILE_UPLOAD`: default transfer method; TikTok photo posts and URL-based video transfers require `PULL_FROM_URL` plus an app-verified `TIKTOK_VERIFIED_DOMAIN`.
- TikTok Direct Post must query creator settings for each post. Until the app passes TikTok's Content Posting API audit, direct posts are restricted to private visibility.
- `LINKEDIN_API_VERSION` and `META_GRAPH_API_VERSION`: pin the versioned APIs used by LinkedIn and Meta; update them as upstream releases evolve.
- `ALLOW_MCP_APPROVAL`: controls whether MCP clients may approve queued posts directly.

Review `.env.example` for the complete list of supported settings. Do not switch to live publishing until OAuth, media storage, review controls, and a controlled test post have all been verified.

## Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [Deployment Guide](docs/DEPLOYMENT.md)
- [Analytics and Reporting](docs/ANALYTICS.md)
- [Tenant Authorization](docs/TENANT_AUTHORIZATION.md)
- [Platform API Compliance](docs/PLATFORM_COMPLIANCE.md)
- [Performance and Scalability](docs/PERFORMANCE.md)
- [Platform API Compliance](docs/PLATFORM_COMPLIANCE.md)
- Publishing reliability: stale jobs with unknown outcomes require platform verification before retry; delivery is not exactly-once.

## License

No license file is currently included. Unless a license is added, the repository should be treated as having no granted open-source reuse license.

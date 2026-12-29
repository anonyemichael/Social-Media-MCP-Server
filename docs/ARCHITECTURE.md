# Architecture

## Overview

The project is a self-hosted social publishing system with four main parts:

1. **MCP interface** — exposes tools to AI clients over Streamable HTTP.
2. **FastAPI application** — handles MCP transport, OAuth callbacks, health checks, and the admin dashboard.
3. **PostgreSQL database** — stores connected accounts, staged-media metadata, scheduled posts, and audit events.
4. **Publishing worker** — claims approved posts, refreshes tokens, uploads media, applies retries and rate limits, and records results.

Media files are stored in an S3-compatible object store such as Cloudflare R2. The database stores media metadata and object keys rather than media bytes.

## Publishing flow

1. An AI client stages media and drafts a post.
2. The server validates the draft for the selected platform.
3. A valid draft enters the review queue as `pending_review`.
4. A reviewer approves or rejects it.
5. The worker claims approved posts whose scheduled time has arrived.
6. The worker publishes through the matching platform adapter and records the outcome.

Keep `DRY_RUN=true` during setup and testing. A dry run is a simulation, not proof that a platform accepted a real post. The worker records these jobs with status `simulated`, without a public post URL or publication timestamp.

## Main components

| Location | Responsibility |
| --- | --- |
| `src/web_app.py` | FastAPI routes, MCP mounting, OAuth callbacks, dashboard |
| `src/mcp_server.py` | MCP tool definitions and review-queue operations |
| `src/worker.py` | Background publishing loop, job claiming, retries |
| `src/db.py` | SQLAlchemy models, database engine, sessions, audit logging |
| `src/config.py` | Environment-backed application settings |
| `src/security.py` | Token encryption, OAuth/JWT verification, security helpers |
| `src/storage.py` | Media staging and S3/R2 storage abstraction |
| `src/validators.py` | Platform-specific draft validation |
| `src/adapters/` | One adapter per supported social platform |
| `src/templates/` | Jinja2 dashboard and login templates |
| `alembic/` | Database schema migrations |
| `tests/` | Automated tests and shared fixtures |
| `scripts/` | Secret generation and deployment preflight checks |
| `.github/workflows/` | CI and repository automation |
| `docs/` | Architecture and operational documentation |

## Runtime boundaries

- Run the API and publishing worker as separate processes.
- Run database migrations before starting application processes.
- Keep media bytes in object storage; do not place them in PostgreSQL.
- Keep platform-specific API behavior inside `src/adapters/`.
- Keep configuration in environment variables and never commit real credentials.
- PostgreSQL is the production database target. SQLite is used by the automated test suite.

## Platform adapters

The adapter registry in `src/adapters/__init__.py` maps each platform enum to its implementation: YouTube, TikTok, Instagram, X, and LinkedIn.

Shared upload, polling, token-refresh, and provider-error classification belongs in src/adapters/base.py. Platform-specific endpoints and payloads belong in the corresponding adapter module.

### Platform integration requirements

- TikTok Direct Post queries creator information before every post and respects the creator's current privacy options and maximum video duration. Direct Post requires the video.publish scope and an app audit before public visibility is available. File uploads follow TikTok's chunk protocol; URL transfers and photo posts require a verified HTTPS domain. The current queue schema supports one staged photo per post.
- TikTok photo posts use PULL_FROM_URL only. Configure TIKTOK_VERIFIED_DOMAIN to the exact hostname verified in the TikTok Developer Portal before enabling this mode.
- Instagram currently uses the Facebook Login / Instagram Graph API path and expects an eligible professional Instagram account linked to a Facebook Page. Instagram Login is a separate supported integration path and does not use the same OAuth scopes or host.
- YouTube uploads default to private. The application does not make a made-for-kids declaration on behalf of the account owner.
- X media publishing uses the single-request endpoint for small images and chunked upload/finalize/status endpoints for GIFs and video. LinkedIn REST Posts use user-authorized access tokens; each signed upload URL is restricted to HTTPS LinkedIn/LICDN hosts. LinkedIn organization publishing requires additional organization scopes and authorization checks not currently implemented.
- LinkedIn's version header and Meta's Graph API version are configurable and should be kept current as upstream versions are released.

### Official API references

- TikTok [Direct Post guide](https://developers.tiktok.com/docs/en/content-posting-api-get-started), [media transfer and chunk rules](https://developers.tiktok.com/docs/en/content-posting-api-media-transfer-guide), and [user info fields/scopes](https://developers.tiktok.com/docs/en/tiktok-api-v2-get-user-info/).
- LinkedIn [Marketing API versioning](https://learn.microsoft.com/linkedin/marketing/versioning).
- Meta [Graph API version lifecycle](https://developers.facebook.com/docs/graph-api/changelog/versions/) and [server-side Graph API security](https://developers.facebook.com/docs/graph-api/guides/secure-requests).
- YouTube [videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert) and [OAuth web-server flow](https://developers.google.com/identity/protocols/oauth2/web-server).
- X [Media API client reference](https://docs.x.com/xdks/python/reference/clients/media) and [Media upload status](https://docs.x.com/x-api/media/get-media-upload-status).

## Database and worker guarantees

The worker uses PostgreSQL row locking with `SKIP LOCKED` when claiming due posts, allowing multiple PostgreSQL-backed worker instances to claim different jobs. The SQLite path exists for unit testing and uses a guarded update instead.

Network uploads and long-running platform polling should happen outside database transactions. Keep transactions short and preserve the claim-before-publish state transition when changing worker behavior.

## Deployment

The current Docker Compose setup runs PostgreSQL, a migration process, the FastAPI/MCP application, the publisher worker, and Caddy. See [Deployment Guide](DEPLOYMENT.md).

The deployment files describe the current container-based setup; they do not guarantee that a particular hosting provider's free tier can run the API and long-lived worker reliably.


## Publishing recovery and delivery semantics

- PostgreSQL workers claim due jobs in short transactions with `FOR UPDATE SKIP LOCKED`; the claim is committed before platform network calls begin.
- Stale `publishing` rows are locked with `SKIP LOCKED` during recovery so concurrent worker replicas cannot recover the same row twice.
- A stale publishing row is moved to `reconciliation_required`, not automatically re-queued. A worker can lose its connection after a platform accepts a post but before the database records the result; automatic retry in that window can create a duplicate.
- An administrator must reconcile an ambiguous outcome in the dashboard: record the platform post ID (and optional HTTPS URL) if it exists, or explicitly confirm that no post exists before retrying. Both actions are recorded in the audit log.
- Safe connection-establishment failures and transient HTTP responses use capped exponential backoff with jitter. HTTP `Retry-After` is honored for numeric and HTTP-date values, capped at one hour. Read/write timeouts, transport failures after a connection is established, and ambiguous server failures on final publish calls move to reconciliation instead of being retried.
- The worker claims one job per replica at a time so jobs are not left waiting in a publishing lease behind a long upload. Per-account hourly capacity counts published posts, in-flight reservations, and unresolved ambiguous outcomes, serialized by the account row lock.
- Token refresh is serialized with a PostgreSQL account-row lock so rotating refresh tokens are not raced by worker replicas. Ambiguous refresh outcomes require account reconnection rather than blind repeated refresh calls.
- This is **not exactly-once delivery**. Providers do not expose a common idempotency contract across all five adapters. Ambiguous outcomes are held for reconciliation rather than claiming a guarantee the platform APIs cannot provide.


## Media staging and object-storage security

- Media fetches use manual redirects and revalidate every redirect target. Ambient proxy variables are disabled.
- Production downloads use a pinned-DNS transport: DNS answers are checked for globally routable addresses and the selected validated address is used for the connection, preventing a second resolver lookup at connect time.
- Downloads have connect/read timeouts, a total wall-clock deadline, declared-length prechecks, and streamed byte counting. Temporary files are removed after errors and cancellation.
- Images are decoded and identified by Pillow; declared MIME types must match detected content. Videos are inspected with FFprobe using a restricted protocol whitelist; detected container formats determine MIME and safe filename extensions. Source URL filenames and extensions are not trusted.
- SHA-256 fingerprints prevent duplicate staged records and uploads. If the database write fails after an object upload, the uploaded object is deleted. S3 transfers use bounded multipart concurrency and SDK retries; abandoned multipart uploads can be aborted by the storage maintenance helper.
- Production media URLs must use an HTTPS CDN/custom hostname. Do not expose bucket credentials or private object-store endpoint URLs. Keep the bucket private when using signed URLs and use the shortest practical expiry.
- The reference-aware orphan cleanup helper removes only media older than the supplied retention cutoff that is not referenced by any queued post. Run `python scripts/cleanup_media.py` periodically with cron or the host's built-in scheduler. The default retention is 30 days (`MEDIA_ORPHAN_RETENTION_DAYS`, minimum 7 days); the same command aborts multipart uploads older than 24 hours.

## Phase 5: durable publication attempts and crash recovery

Every real publication invocation first writes a durable `publish_attempts` row.
The row records a stable SHA-256 correlation key derived from the queue ID and
payload fingerprint, an attempt sequence, timestamps, and a terminal outcome.
The key is an internal idempotency/correlation identifier; it is **not** sent as
an idempotency header to providers that do not document support for one.

Attempt states are `started`, `retryable`, `permanent_failure`, `ambiguous`,
`reconciled_absent`, `published`, and `simulated`. A stale `started` attempt is converted to
`ambiguous` during stale-job recovery. A second invocation refuses to submit
while an earlier attempt remains `started`. A successful provider response and
the queue's published state are committed in the same database transaction.
If that transaction fails or the process exits first, the durable attempt remains
`started` and later recovery requires reconciliation.

### Provider idempotency limitations

The supported platform adapters do not share a documented, uniform idempotency
key contract for creating public posts. The local key therefore supports audit,
correlation, and duplicate-invocation suppression only; it cannot force a provider
to deduplicate requests. X, Instagram Graph API, TikTok Direct Post, LinkedIn
Posts, and YouTube video insertion each have different create/upload workflows.
In particular, media upload/session identifiers are not equivalent to a
provider-wide idempotency key for the final public post.

Connection failures before a request is established and explicit provider
rate-limit rejections can be retried. Read/write timeouts, ambiguous server
responses, stale in-flight attempts, and unexpected exceptions during submission
must be reconciled against the provider before another public create request.
This is conservative at the cost of occasionally requiring manual intervention.
Exactly-once publication cannot be guaranteed where a provider offers no
idempotency or reliable lookup contract.

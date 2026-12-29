# Social-Media-MCP-Server

Self-hosted **Multi-Platform Social Media MCP Server & Auto-Schedule Review Queue** supporting **YouTube, TikTok, Instagram, X (Twitter), and LinkedIn** from **Claude.ai, ChatGPT, and Gemini**.

See [PLAN.md](PLAN.md) for the full architecture and API specifications.

## Quick Start (Local Development & Tests)

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -v
.\.venv\Scripts\python.exe -m ruff check src tests
```

## Production Deployment (Docker + Caddy)

See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for the complete VPS, OAuth 2.1, R2/S3, platform callback, and AI chat client setup guide.

1. Copy `.env.example` to `.env` and populate all secrets:
   - Generate secrets automatically:
     `python scripts/generate_secrets.py`
   - Validate configuration:
     `python scripts/preflight_check.py`
   - Configure PostgreSQL, Cloudflare R2 / AWS S3, OAuth 2.1 IdP (`OAUTH_ISSUER_URL`, `OAUTH_JWKS_URL`, `OAUTH_AUDIENCE`, `ALLOWED_OWNER_SUB`), and platform OAuth apps.
   - Keep `DRY_RUN=true` until sandbox verification passes.
2. Start all services (`postgres`, `migrate`, `mcp_web`, `queue_worker`, `caddy`):
   ```bash
   docker compose up -d --build
   ```
3. Verify health and metadata:
   - `https://yourdomain.com/health`
   - `https://yourdomain.com/.well-known/oauth-protected-resource`
4. Sign in at `https://yourdomain.com/dashboard` and connect each platform via `/connect/{platform}`.
5. Connect your AI chat client to `https://yourdomain.com/mcp` via OAuth 2.1.
6. After validating dry-run and private/self-only posts (`YOUTUBE_PRIVACY_STATUS=private`, `TIKTOK_PRIVACY_LEVEL=SELF_ONLY`), flip `DRY_RUN=false`.

## MCP Tools

1. `list_connected_handles()` — active accounts and token health
2. `stage_media_from_url(source_url, media_type)` — SSRF-safe download, Pillow/`ffprobe` inspection, R2/S3 upload
3. `validate_post_draft(account_id, caption, media_id, title)` — per-platform dry-run validator
4. `queue_post_for_review(account_id, caption, scheduled_for_iso, media_id, title)` — queues as `pending_review`
5. `list_review_queue(status, limit)` — lists queued posts ordered by `scheduled_for_utc ASC`
6. `edit_queued_post(queue_id, caption, title, scheduled_for_iso)` — updates and re-validates drafts
7. `approve_or_reject_post(queue_id, decision)` — flips status to `approved` or `rejected` (gated by `ALLOW_MCP_APPROVAL`)

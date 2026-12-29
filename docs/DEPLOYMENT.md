# Deployment & Client Setup Guide

This guide walks through deploying **Social-Media-MCP-Server** on a VPS with Docker + Caddy and connecting **Claude.ai**, **ChatGPT**, **Gemini**, and all 5 social platforms.

## 1. Prerequisites
- Linux VPS (Ubuntu 22.04/24.04, 1 vCPU / 2 GB RAM minimum) with Docker & Docker Compose v2
- A domain pointing (`A`/`AAAA`) to your VPS IP (e.g., `mcp.yourdomain.com`)
- Cloudflare R2 or AWS S3 bucket for staged media (public custom domain or presigned URLs)
- An OAuth 2.1 / OIDC provider supporting **Authorization Code + PKCE (`S256`)** and **Dynamic Client Registration (RFC 7591)** (e.g., Auth0, Clerk, Keycloak, Authentik)

## 2. Generate Secrets & Configure `.env`
```bash
cp .env.example .env
python scripts/generate_secrets.py
```
Fill in:
- `PUBLIC_DOMAIN` and `PUBLIC_BASE_URL` (HTTPS, no trailing slash)
- `POSTGRES_PASSWORD` and matching `DATABASE_URL`
- `FERNET_KEY`, `SESSION_SECRET`, `DASHBOARD_ADMIN_TOKEN`
- `OAUTH_ISSUER_URL`, `OAUTH_JWKS_URL`, `OAUTH_AUDIENCE`, `ALLOWED_OWNER_SUB`
- `S3_*` credentials for Cloudflare R2 or AWS S3
- Platform OAuth app client IDs & secrets

Validate before starting:
```bash
python scripts/preflight_check.py
```

## 3. Deploy with Docker Compose
```bash
docker compose up -d --build
docker compose logs -f mcp_web queue_worker
```
Verify:
- `curl https://mcp.yourdomain.com/health` → `{"status":"ok","database":true,"dry_run":true,"auth_enabled":true}`
- `curl https://mcp.yourdomain.com/.well-known/oauth-protected-resource`

## 4. Register Platform OAuth Apps & Callback URLs
Set each platform's OAuth redirect URI to:
`https://mcp.yourdomain.com/connect/<platform>/callback`

| Platform | Callback URL | Required Scopes | Initial Safety Constraint |
| :--- | :--- | :--- | :--- |
| YouTube | `/connect/youtube/callback` | `https://www.googleapis.com/auth/youtube.upload`, `https://www.googleapis.com/auth/youtube.readonly` | `YOUTUBE_PRIVACY_STATUS=private` until audited |
| TikTok | `/connect/tiktok/callback` | `user.info.basic`, `video.publish`, `video.upload` | `TIKTOK_PRIVACY_LEVEL=SELF_ONLY` until audited |
| Instagram | `/connect/instagram/callback` | `instagram_basic`, `instagram_content_publish`, `pages_show_list` | Business/Creator account linked to FB Page |
| X (Twitter) | `/connect/x/callback` | `tweet.read`, `tweet.write`, `users.read`, `media.write`, `offline.access` | Basic tier+ required for media & volume |
| LinkedIn | `/connect/linkedin/callback` | `openid`, `profile`, `w_member_social` | 60-day access token / 365-day refresh token |

Then sign in at `https://mcp.yourdomain.com/dashboard` using `DASHBOARD_ADMIN_TOKEN` and click **+ YouTube / + TikTok / + Instagram / + X / + LinkedIn**.

## 5. Connect Public AI Chat Clients
1. **Claude.ai:** Settings → Connectors → Add custom connector → `https://mcp.yourdomain.com/mcp` → complete OAuth login.
2. **ChatGPT Web:** Apps & Connectors → Add custom MCP server → `https://mcp.yourdomain.com/mcp` → select OAuth → sign in.
3. **Gemini Web:** Settings → Connected Apps → Add custom app → `https://mcp.yourdomain.com/mcp` (subject to account/region availability).

## 6. Safe Rollout (`DRY_RUN=true` → `DRY_RUN=false`)
1. Run one full dry-run post per platform via chat (`stage_media_from_url` → `validate_post_draft` → `queue_post_for_review` → approve → confirm `published` with `dryrun_*` ID).
2. Run `python scripts/preflight_check.py --production`.
3. Set `DRY_RUN=false` in `.env` and restart:
   ```bash
   docker compose up -d mcp_web queue_worker
   ```
4. Test one private/self-only post per platform before switching privacy defaults to public.

# Multi-Platform Social Media MCP Server & Auto-Schedule Review Queue

Master specification (incorporating verified API and protocol corrections).

## Objective
Self-hosted Model Context Protocol (MCP) server (`FastMCP` over Streamable HTTP) + FastAPI gateway + PostgreSQL 16 queue + R2/S3 media staging + HTMX/Jinja2 review dashboard + standalone publishing worker enabling Claude.ai, ChatGPT, and Gemini to draft, validate, schedule, review, and auto-publish posts to **YouTube, TikTok, Instagram, X (Twitter), and LinkedIn**.

## Core Principles
1. **Remote-First Transport:** Streamable HTTP (`/mcp`) secured with OAuth 2.1 Bearer JWTs (JWKS verification + RFC 9728 `/.well-known/oauth-protected-resource`).
2. **Human-in-the-Loop Safety Gate:** AI drafts always enter `post_queue` with `status='pending_review'` and publish only once `status='approved'` AND `scheduled_for_utc <= NOW()`.
3. **Stateless Gateway + Stateful Worker:** FastAPI/FastMCP handles tool calls and DB mutations; `src/worker.py` handles claiming (`FOR UPDATE SKIP LOCKED` + immediate commit), token refreshes, media polling, retries, and rate caps.

## Verified Platform API Specifications
- **YouTube Data API v3:** Scopes `https://www.googleapis.com/auth/youtube.upload`, `https://www.googleapis.com/auth/youtube.readonly`. Resumable upload; default `private` privacy status until audited.
- **TikTok Content Posting API v2:** Scopes `video.publish`, `video.upload`, `user.info.basic`. Supports `FILE_UPLOAD` (default) and `PULL_FROM_URL`; polls `/v2/post/publish/status/fetch/`; default `SELF_ONLY` privacy level until audited.
- **Instagram Meta Graph API:** Scopes `instagram_basic`, `instagram_content_publish`, `pages_show_list`. Long-lived token exchange, container creation (`image_url` / `media_type=REELS`), poll `status_code == FINISHED`, then `media_publish`.
- **X (Twitter) API v2:** Scopes `tweet.read`, `tweet.write`, `users.read`, `media.write`, `offline.access`. Uses v2 media upload endpoints (`/2/media/upload/initialize`, `/2/media/upload/{id}/append`, `/2/media/upload/{id}/finalize`, `GET /2/media/upload?command=STATUS&media_id={id}`) then `POST /2/tweets`.
- **LinkedIn REST API:** Scopes `openid`, `profile`, `w_member_social` (or `w_organization_social`). Requires `Linkedin-Version: YYYYMM` and `X-Restli-Protocol-Version: 2.0.0` headers. Uses `/rest/images`, `/rest/videos` (including `finalizeUpload` + polling), and `/rest/posts`.

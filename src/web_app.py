"""FastAPI gateway: MCP (/mcp), OAuth 2.1 auth, social OAuth callbacks, and HTMX dashboard."""

from __future__ import annotations

import logging
import secrets
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy import func, select, text
from sqlalchemy.orm import selectinload

from src.adapters import get_adapter
from src.config import Settings, get_settings
from src.db import (
    AuditActor,
    AuditLog,
    OutboxStatus,
    Platform,
    PostQueue,
    PublishAttempt,
    PublishOutbox,
    QueueStatus,
    SocialAccount,
    StagedMedia,
    WorkerHeartbeat,
    ensure_utc,
    get_engine,
    get_session,
    log_audit,
    utcnow,
)
from src.mcp_server import _get_storage, mcp
from src.observability import RequestTimer, configure_logging, new_request_id, request_id_var
from src.outbox import cancel_pending_outbox_for_post
from src.r2_storage import NativeR2Storage, R2Error, verify_signed_media_request
from src.security import (
    AuthError,
    OAuthJWTVerifier,
    TokenCipher,
    build_www_authenticate_header,
    generate_pkce_pair,
    sign_payload,
    verify_admin_token,
    verify_signed_payload,
)
from src.tenant import reset_authenticated_owner_sub, set_authenticated_owner_sub
from src.validators import validate_post_content

TEMPLATES_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

SESSION_COOKIE_NAME = "social_mcp_admin"
OAUTH_STATE_COOKIE_NAME = "social_mcp_oauth_state"
LOGIN_CSRF_COOKIE_NAME = "social_mcp_login_csrf"
logger = logging.getLogger("social_mcp.web_app")


def _parse_queue_uuid(raw: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid queue_id UUID: {raw!r}") from exc


_jwt_verifier_override: OAuthJWTVerifier | None = None


def set_jwt_verifier_override(verifier: OAuthJWTVerifier | None) -> None:
    """Allow tests to inject a custom OAuthJWTVerifier."""
    global _jwt_verifier_override
    _jwt_verifier_override = verifier


def _get_jwt_verifier(settings: Settings) -> OAuthJWTVerifier:
    if _jwt_verifier_override is not None:
        return _jwt_verifier_override
    return OAuthJWTVerifier.from_settings(settings)


def _token_health(expires_at: datetime) -> str:
    exp = ensure_utc(expires_at)
    now = utcnow()
    if exp is None or exp <= now:
        return "expired"
    if exp <= now + timedelta(hours=24):
        return "expiring_soon"
    return "ok"


def _get_admin_session(request: Request) -> dict[str, Any] | None:
    settings = get_settings()
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    return verify_signed_payload(token, settings.session_secret)


def require_admin(request: Request) -> dict[str, Any]:
    session_data = _get_admin_session(request)
    if (
        not session_data
        or session_data.get("role") != "admin"
        or not isinstance(session_data.get("csrf"), str)
        or len(session_data["csrf"]) < 32
    ):
        raise HTTPException(
            status_code=303,
            detail="Login required",
            headers={"Location": "/login"},
        )
    return session_data


def _verify_csrf(admin_session: dict[str, Any], csrf_token: str) -> None:
    expected = str(admin_session.get("csrf", ""))
    if not expected or not secrets.compare_digest(expected, csrf_token or ""):
        raise HTTPException(status_code=403, detail="Invalid CSRF token.")


def _serialize_post(post: PostQueue) -> dict[str, Any]:
    sched = ensure_utc(post.scheduled_for_utc)
    pub = ensure_utc(post.published_at)
    return {
        "id": str(post.id),
        "platform": post.platform,
        "handle": post.account.handle if post.account else "",
        "title": post.title,
        "caption": post.caption,
        "media_url": post.media.public_url if post.media else None,
        "media_type": post.media.media_type.value if post.media else None,
        "scheduled_for_utc": sched.isoformat(timespec="minutes") if sched else "",
        "scheduled_input": sched.strftime("%Y-%m-%dT%H:%M") if sched else "",
        "status": post.status.value,
        "priority": post.priority,
        "retry_count": post.retry_count,
        "platform_post_id": post.platform_post_id,
        "published_url": post.published_url,
        "published_at": pub.isoformat(timespec="minutes") if pub else None,
        "error_message": post.error_message,
    }


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    # Ensure MCPServer accepts requests behind Caddy / public domain without 421 errors.
    # Create the ASGI app first so mcp.session_manager is initialized before lifespan runs.
    security_settings = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=settings.allowed_hosts,
    )
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/",
        stateless_http=True,
        transport_security=security_settings,
    )

    @asynccontextmanager
    async def app_lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(mcp.session_manager.run())
            yield

    app = FastAPI(
        title="Multi-Platform Social Media MCP Server",
        version="0.1.0",
        lifespan=app_lifespan,
    )

    @app.middleware("http")
    async def request_context_middleware(request: Request, call_next: Any) -> Response:
        request_id = new_request_id(request.headers.get("x-request-id"))
        context_token = request_id_var.set(request_id)
        timer = RequestTimer()
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            logger.info(
                "http_request_completed method=%s path=%s status_code=%s duration_ms=%s",
                request.method,
                request.url.path,
                response.status_code,
                timer.elapsed_ms(),
            )
            return response
        finally:
            request_id_var.reset(context_token)

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any) -> Response:
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        if request.url.scheme == "https" or settings.environment == "production":
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        if request.url.path in {"/login", "/dashboard"} or request.url.path.startswith(
            "/dashboard/"
        ):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.middleware("http")
    async def mcp_oauth_middleware(request: Request, call_next: Any) -> Response:
        if request.url.path == "/mcp" or request.url.path.startswith("/mcp/"):
            current_settings = get_settings()
            if not current_settings.auth_disabled:
                auth_header = request.headers.get("authorization", "")
                if not auth_header.lower().startswith("bearer "):
                    return JSONResponse(
                        status_code=401,
                        content={
                            "error": "unauthorized",
                            "error_description": "Missing Bearer token.",
                        },
                        headers={
                            "WWW-Authenticate": build_www_authenticate_header(
                                current_settings.resource_metadata_url
                            )
                        },
                    )
                token = auth_header.split(" ", 1)[1].strip()
                verifier = _get_jwt_verifier(current_settings)
                try:
                    claims = await verifier.verify_token(token)
                    request.state.oauth_claims = claims
                except AuthError as exc:
                    return JSONResponse(
                        status_code=401,
                        content={"error": "invalid_token", "error_description": str(exc)},
                        headers={
                            "WWW-Authenticate": build_www_authenticate_header(
                                current_settings.resource_metadata_url, error=str(exc)
                            )
                        },
                    )
            # Avoid Starlette Mount 307 redirect when clients POST to /mcp without trailing slash
            if request.url.path == "/mcp":
                request.scope["path"] = "/mcp/"
        owner_token = None
        claims = getattr(request.state, "oauth_claims", None)
        if isinstance(claims, dict):
            subject = claims.get("sub")
            if isinstance(subject, str) and subject:
                owner_token = set_authenticated_owner_sub(subject)
        try:
            return await call_next(request)
        finally:
            if owner_token is not None:
                reset_authenticated_owner_sub(owner_token)

    # --- Public Health & OAuth 2.1 Protected Resource Metadata (RFC 9728) ---

    @app.get("/")
    async def root() -> RedirectResponse:
        return RedirectResponse(url="/dashboard", status_code=302)

    @app.get("/health/live")
    async def health_live() -> dict[str, str]:
        """Liveness probe: process is running; no dependency calls are made."""
        return {"status": "alive"}

    @app.get("/health/ready")
    async def health_ready() -> Response:
        """Readiness probe: require a successful database round trip."""
        try:
            with get_engine().connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:
            logger.exception("readiness_check_failed dependency=database")
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "database": False},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ready", "database": True},
        )

    @app.get("/health")
    async def health() -> dict[str, Any]:
        current_settings = get_settings()
        db_ok = True
        try:
            with get_engine().connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:
            db_ok = False
        status_code = "ok" if db_ok else "degraded"
        return {
            "status": status_code,
            "database": db_ok,
            "dry_run": current_settings.dry_run,
            "auth_enabled": not current_settings.auth_disabled,
            "execution_mode": current_settings.execution_mode,
        }

    @app.get("/media/{key:path}")
    async def serve_signed_media(
        key: str,
        exp: int = Query(...),
        sig: str = Query(...),
    ) -> Response:
        """Serve R2-stored media only when authorized by a valid expiring HMAC signature."""
        current_settings = get_settings()
        if not verify_signed_media_request(key, exp, sig, current_settings.session_secret):
            raise HTTPException(status_code=403, detail="Invalid or expired media signature.")
        storage = _get_storage()
        if not isinstance(storage, NativeR2Storage):
            raise HTTPException(status_code=404, detail="Signed R2 media delivery is unavailable.")
        try:
            data, content_type = await storage.get_object_with_metadata(
                key, max_bytes=current_settings.max_media_bytes
            )
        except R2Error as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Media object not found.") from exc
        return Response(
            content=data,
            media_type=content_type,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/ops/metrics")
    async def operational_metrics(
        admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        """Return safe operational counters; this endpoint is admin-authenticated."""
        current_settings = get_settings()
        now = utcnow()
        stale_before = now - timedelta(seconds=current_settings.worker_heartbeat_stale_seconds)
        with get_session() as session:
            queue_counts = {
                status.value: int(count)
                for status, count in session.execute(
                    select(PostQueue.status, func.count(PostQueue.id)).group_by(
                        PostQueue.status
                    )
                ).all()
            }
            attempt_counts = {
                state: int(count)
                for state, count in session.execute(
                    select(PublishAttempt.state, func.count(PublishAttempt.id)).group_by(
                        PublishAttempt.state
                    )
                ).all()
            }
            outbox_counts = {
                status.value: int(count)
                for status, count in session.execute(
                    select(PublishOutbox.status, func.count(PublishOutbox.id)).group_by(
                        PublishOutbox.status
                    )
                ).all()
            }
            workers = session.execute(
                select(WorkerHeartbeat).order_by(WorkerHeartbeat.worker_id)
            ).scalars().all()
            worker_status = [
                {
                    "worker_id": worker.worker_id,
                    "last_seen_at": ensure_utc(worker.last_seen_at).isoformat(),
                    "started_at": ensure_utc(worker.started_at).isoformat(),
                    "processed_count": worker.processed_count,
                    "last_error": worker.last_error,
                    "healthy": ensure_utc(worker.last_seen_at) >= stale_before,
                }
                for worker in workers
            ]
        return {
            "generated_at_utc": now.isoformat(),
            "execution_mode": current_settings.execution_mode,
            "queue_by_status": queue_counts,
            "outbox_by_status": outbox_counts,
            "publish_attempts_by_state": attempt_counts,
            "workers": worker_status,
            "worker_stale_after_seconds": current_settings.worker_heartbeat_stale_seconds,
        }

    @app.get("/.well-known/oauth-protected-resource")
    async def oauth_protected_resource() -> dict[str, Any]:
        current_settings = get_settings()
        scopes = (
            [current_settings.oauth_required_scope]
            if current_settings.oauth_required_scope
            else []
        )
        return {
            "resource": current_settings.mcp_resource_url,
            "authorization_servers": [current_settings.oauth_issuer_url.rstrip("/")]
            if current_settings.oauth_issuer_url
            else [],
            "bearer_methods_supported": ["header"],
            "scopes_supported": scopes,
        }

    # --- Admin Authentication ---

    @app.get("/login", response_class=HTMLResponse)
    async def login_page(request: Request) -> Response:
        if _get_admin_session(request):
            return RedirectResponse(url="/dashboard", status_code=303)
        csrf_token = secrets.token_urlsafe(32)
        response = templates.TemplateResponse(
            request, "login.html", {"error": None, "login_csrf_token": csrf_token}
        )
        current_settings = get_settings()
        response.set_cookie(
            LOGIN_CSRF_COOKIE_NAME,
            csrf_token,
            httponly=True,
            samesite="strict",
            secure=current_settings.cookie_secure,
            max_age=600,
            path="/login",
        )
        return response

    @app.post("/login", response_class=HTMLResponse)
    async def login_submit(
        request: Request,
        admin_token: str = Form(...),
        csrf_token: str = Form(...),
    ) -> Response:
        current_settings = get_settings()
        expected_csrf = request.cookies.get(LOGIN_CSRF_COOKIE_NAME, "")
        if not expected_csrf or not secrets.compare_digest(expected_csrf, csrf_token):
            raise HTTPException(status_code=403, detail="Invalid login CSRF token.")
        if not verify_admin_token(admin_token, current_settings.dashboard_admin_token):
            return templates.TemplateResponse(
                request,
                "login.html",
                {"error": "Invalid admin token.", "login_csrf_token": csrf_token},
                status_code=401,
            )
        csrf = secrets.token_urlsafe(24)
        cookie_val = sign_payload(
            {"role": "admin", "csrf": csrf},
            secret=current_settings.session_secret,
            ttl_seconds=86400,
        )
        resp = RedirectResponse(url="/dashboard", status_code=303)
        resp.delete_cookie(LOGIN_CSRF_COOKIE_NAME, path="/login")
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            cookie_val,
            httponly=True,
            samesite="lax",
            secure=current_settings.cookie_secure,
            max_age=86400,
        )
        return resp

    @app.post("/logout")
    async def logout(
        csrf_token: str = Form(...),
        admin: dict[str, Any] = Depends(require_admin),
    ) -> RedirectResponse:
        _verify_csrf(admin, csrf_token)
        resp = RedirectResponse(url="/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE_NAME)
        return resp

    # --- HTMX Review Dashboard ---

    @app.get("/dashboard", response_class=HTMLResponse)
    async def dashboard(
        request: Request,
        status: str = Query(default="pending_review"),
        connected: str | None = Query(default=None),
        error: str | None = Query(default=None),
        page: int = Query(default=1, ge=1, le=10000),
        admin: dict[str, Any] = Depends(require_admin),
    ) -> Response:
        current_settings = get_settings()
        try:
            active_status = QueueStatus(status.lower())
        except ValueError:
            active_status = QueueStatus.PENDING_REVIEW

        with get_session() as session:
            accounts = (
                session.execute(
                    select(SocialAccount).order_by(SocialAccount.platform, SocialAccount.handle)
                )
                .scalars()
                .all()
            )
            posts = (
                session.execute(
                    select(PostQueue)
                    .options(selectinload(PostQueue.account), selectinload(PostQueue.media))
                    .where(PostQueue.status == active_status)
                    .order_by(
                        PostQueue.priority.desc(),
                        PostQueue.scheduled_for_utc.asc(),
                        PostQueue.created_at.asc(),
                        PostQueue.id.asc(),
                    )
                    .offset((page - 1) * 50)
                    .limit(51)
                )
                .scalars()
                .all()
            )
            has_next = len(posts) > 50
            posts = posts[:50]
            queue_counts = dict(
                session.execute(
                    select(PostQueue.status, func.count(PostQueue.id))
                    .group_by(PostQueue.status)
                ).all()
            )
            outbox_counts = dict(
                session.execute(
                    select(PublishOutbox.status, func.count(PublishOutbox.id))
                    .group_by(PublishOutbox.status)
                ).all()
            )
            recent_media = (
                session.execute(
                    select(StagedMedia)
                    .order_by(StagedMedia.created_at.desc(), StagedMedia.id.desc())
                    .limit(6)
                )
                .scalars()
                .all()
            )
            account_cards = [
                {
                    "id": str(a.id),
                    "platform": a.platform.value,
                    "handle": a.handle,
                    "token_health": _token_health(a.token_expires_at),
                    "is_active": a.is_active,
                }
                for a in accounts
            ]
            post_cards = [_serialize_post(p) for p in posts]

        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "active_status": active_status.value,
                "statuses": [s.value for s in QueueStatus],
                "platforms": [p.value for p in Platform],
                "accounts": account_cards,
                "posts": post_cards,
                "queue_counts": {
                    status.value: int(queue_counts.get(status, 0))
                    for status in QueueStatus
                },
                "outbox_counts": {
                    st.value: int(outbox_counts.get(st, 0))
                    for st in OutboxStatus
                },
                "execution_mode": current_settings.execution_mode,
                "recent_media": [
                    {
                        "id": str(media.id),
                        "mime_type": media.mime_type,
                        "media_type": media.media_type.value,
                        "url": media.public_url,
                        "created_at": ensure_utc(media.created_at).isoformat(),
                    }
                    for media in recent_media
                ],
                "page": page,
                "has_previous": page > 1,
                "has_next": has_next,
                "csrf_token": admin["csrf"],
                "dry_run": current_settings.dry_run,
                "connected_msg": connected,
                "error_msg": error,
            },
        )

    @app.post("/dashboard/posts/{queue_id}/approve", response_class=HTMLResponse)
    async def dashboard_approve(
        request: Request,
        queue_id: str,
        csrf_token: str = Form(...),
        tiktok_consent: str | None = Form(default=None),
        admin: dict[str, Any] = Depends(require_admin),
    ) -> Response:
        _verify_csrf(admin, csrf_token)
        with get_session() as session:
            post = session.get(
                PostQueue,
                _parse_queue_uuid(queue_id),
                options=[selectinload(PostQueue.account), selectinload(PostQueue.media)],
            )
            if not post:
                raise HTTPException(status_code=404, detail="Post not found.")
            if post.platform == Platform.TIKTOK.value and tiktok_consent != "confirmed":
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Confirm that this content should be sent to TikTok "
                        "before approving Direct Post."
                    ),
                )
            if post.status != QueueStatus.PENDING_REVIEW:
                raise HTTPException(
                    status_code=409, detail=f"Cannot approve post in status {post.status.value}."
                )
            post.status = QueueStatus.APPROVED
            log_audit(
                session,
                AuditActor.WEB_ADMIN,
                "post_approved",
                queue_id=post.id,
                details={
                    "new_status": post.status.value,
                    "tiktok_direct_post_consent": post.platform == Platform.TIKTOK.value,
                    "tiktok_visibility_policy": (
                        "configured_privacy_level_checked_against_creator_options"
                        if post.platform == Platform.TIKTOK.value
                        else None
                    ),
                },
            )
            card = _serialize_post(post)
        return templates.TemplateResponse(
            request, "_post_card.html", {"post": card, "csrf_token": admin["csrf"]}
        )

    @app.post("/dashboard/posts/{queue_id}/reject", response_class=HTMLResponse)
    async def dashboard_reject(
        request: Request,
        queue_id: str,
        csrf_token: str = Form(...),
        admin: dict[str, Any] = Depends(require_admin),
    ) -> Response:
        _verify_csrf(admin, csrf_token)
        with get_session() as session:
            post = session.get(
                PostQueue,
                _parse_queue_uuid(queue_id),
                options=[selectinload(PostQueue.account), selectinload(PostQueue.media)],
            )
            if not post:
                raise HTTPException(status_code=404, detail="Post not found.")
            if post.status not in {QueueStatus.PENDING_REVIEW, QueueStatus.APPROVED}:
                raise HTTPException(
                    status_code=409, detail=f"Cannot reject post in status {post.status.value}."
                )
            post.status = QueueStatus.REJECTED
            cancel_pending_outbox_for_post(session, post.id, reason="post_rejected")
            log_audit(
                session,
                AuditActor.WEB_ADMIN,
                "post_rejected",
                queue_id=post.id,
                details={"new_status": post.status.value},
            )
            card = _serialize_post(post)
        return templates.TemplateResponse(
            request, "_post_card.html", {"post": card, "csrf_token": admin["csrf"]}
        )

    @app.post("/dashboard/posts/{queue_id}/retry", response_class=HTMLResponse)
    async def dashboard_retry(
        request: Request,
        queue_id: str,
        csrf_token: str = Form(...),
        confirm_not_published: bool = Form(default=False),
        admin: dict[str, Any] = Depends(require_admin),
    ) -> Response:
        _verify_csrf(admin, csrf_token)
        with get_session() as session:
            post = session.get(
                PostQueue,
                _parse_queue_uuid(queue_id),
                options=[selectinload(PostQueue.account), selectinload(PostQueue.media)],
            )
            if not post:
                raise HTTPException(status_code=404, detail="Post not found.")
            if post.status == QueueStatus.RECONCILIATION_REQUIRED and not confirm_not_published:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Verify the destination platform and confirm the post was not published."
                    ),
                )
            if post.status not in {QueueStatus.FAILED, QueueStatus.RECONCILIATION_REQUIRED}:
                raise HTTPException(
                    status_code=409,
                    detail="Only failed or reconciled posts can be retried.",
                )
            reconciled = post.status == QueueStatus.RECONCILIATION_REQUIRED
            if reconciled:
                unresolved_attempts = session.execute(
                    select(PublishAttempt).where(
                        PublishAttempt.queue_id == post.id,
                        PublishAttempt.state == "ambiguous",
                    )
                ).scalars().all()
                for attempt in unresolved_attempts:
                    attempt.state = "reconciled_absent"
                    attempt.error_message = "Administrator verified no public post exists."
            post.status = QueueStatus.APPROVED
            post.retry_count = 0
            post.error_message = None
            post.scheduled_for_utc = utcnow()
            log_audit(
                session,
                AuditActor.WEB_ADMIN,
                "post_retried_after_reconciliation" if reconciled else "post_retried",
                queue_id=post.id,
                details={"operator_confirmed_not_published": reconciled},
            )
            card = _serialize_post(post)
        return templates.TemplateResponse(
            request, "_post_card.html", {"post": card, "csrf_token": admin["csrf"]}
        )

    @app.post(
        "/dashboard/posts/{queue_id}/reconcile-published",
        response_class=HTMLResponse,
    )
    async def dashboard_reconcile_published(
        request: Request,
        queue_id: str,
        csrf_token: str = Form(...),
        platform_post_id: str = Form(...),
        published_url: str = Form(default=""),
        admin: dict[str, Any] = Depends(require_admin),
    ) -> Response:
        _verify_csrf(admin, csrf_token)
        normalized_post_id = platform_post_id.strip()
        normalized_url = published_url.strip() or None
        if not normalized_post_id:
            raise HTTPException(status_code=422, detail="Platform post ID is required.")
        if normalized_url and not normalized_url.startswith("https://"):
            raise HTTPException(status_code=422, detail="Published URL must use HTTPS.")

        with get_session() as session:
            post = session.get(
                PostQueue,
                _parse_queue_uuid(queue_id),
                options=[selectinload(PostQueue.account), selectinload(PostQueue.media)],
            )
            if not post:
                raise HTTPException(status_code=404, detail="Post not found.")
            if post.status != QueueStatus.RECONCILIATION_REQUIRED:
                raise HTTPException(
                    status_code=409,
                    detail="Only posts requiring reconciliation can be marked as published.",
                )
            post.status = QueueStatus.PUBLISHED
            post.platform_post_id = normalized_post_id
            post.published_url = normalized_url
            post.published_at = utcnow()
            post.error_message = None
            unresolved_attempts = session.execute(
                select(PublishAttempt).where(
                    PublishAttempt.queue_id == post.id,
                    PublishAttempt.state.in_({"started", "ambiguous"}),
                ).order_by(PublishAttempt.attempt_number.desc())
            ).scalars().all()
            if unresolved_attempts:
                attempt = unresolved_attempts[0]
                attempt.state = "published"
                attempt.finished_at = utcnow()
                attempt.platform_post_id = normalized_post_id
                attempt.published_url = normalized_url
                attempt.error_message = "Administrator reconciled the provider publication."
            log_audit(
                session,
                AuditActor.WEB_ADMIN,
                "post_marked_published_after_reconciliation",
                queue_id=post.id,
                details={"platform_post_id": normalized_post_id, "published_url": normalized_url},
            )
            card = _serialize_post(post)
        return templates.TemplateResponse(
            request, "_post_card.html", {"post": card, "csrf_token": admin["csrf"]}
        )

    @app.post("/dashboard/posts/{queue_id}/cancel", response_class=HTMLResponse)
    async def dashboard_cancel(
        request: Request,
        queue_id: str,
        csrf_token: str = Form(...),
        admin: dict[str, Any] = Depends(require_admin),
    ) -> Response:
        _verify_csrf(admin, csrf_token)
        with get_session() as session:
            stmt = select(PostQueue).where(PostQueue.id == _parse_queue_uuid(queue_id)).options(
                selectinload(PostQueue.account), selectinload(PostQueue.media)
            )
            if session.get_bind().dialect.name == "postgresql":
                stmt = stmt.with_for_update()
            post = session.execute(stmt).scalar_one_or_none()
            if post is None:
                raise HTTPException(status_code=404, detail="Post not found.")
            if post.status not in {QueueStatus.PENDING_REVIEW, QueueStatus.APPROVED}:
                raise HTTPException(
                    status_code=409,
                    detail=f"Cannot cancel a post in {post.status.value} state.",
                )
            previous_status = post.status.value
            post.status = QueueStatus.CANCELLED
            post.error_message = None
            cancel_pending_outbox_for_post(session, post.id, reason="post_cancelled")
            log_audit(
                session,
                AuditActor.WEB_ADMIN,
                "cancel_queued_post",
                queue_id=post.id,
                details={"previous_status": previous_status},
            )
            card = _serialize_post(post)
        return templates.TemplateResponse(
            request, "_post_card.html", {"post": card, "csrf_token": admin["csrf"]}
        )

    @app.post("/dashboard/posts/{queue_id}/edit", response_class=HTMLResponse)
    async def dashboard_edit(
        request: Request,
        queue_id: str,
        csrf_token: str = Form(...),
        caption: str = Form(...),
        title: str = Form(default=""),
        scheduled_for_utc: str = Form(default=""),
        priority: int = Form(default=0),
        admin: dict[str, Any] = Depends(require_admin),
    ) -> Response:
        _verify_csrf(admin, csrf_token)
        with get_session() as session:
            post = session.get(
                PostQueue,
                _parse_queue_uuid(queue_id),
                options=[selectinload(PostQueue.account), selectinload(PostQueue.media)],
            )
            if not post:
                raise HTTPException(status_code=404, detail="Post not found.")
            if post.status not in {QueueStatus.PENDING_REVIEW, QueueStatus.APPROVED}:
                raise HTTPException(
                    status_code=409, detail=f"Cannot edit post in status {post.status.value}."
                )
            new_title = title.strip() or None
            validation = validate_post_content(
                platform=post.platform,
                caption=caption,
                media=post.media,
                title=new_title,
            )
            if not validation.valid:
                raise HTTPException(status_code=400, detail="; ".join(validation.errors))
            if not 0 <= priority <= 100:
                raise HTTPException(status_code=400, detail="Priority must be between 0 and 100.")
            post.caption = caption
            post.title = new_title
            post.priority = priority
            if scheduled_for_utc.strip():
                try:
                    dt = datetime.fromisoformat(scheduled_for_utc.strip().replace("Z", "+00:00"))
                except ValueError as exc:
                    raise HTTPException(
                        status_code=400, detail="Enter a valid ISO date and time."
                    ) from exc
                if dt.tzinfo is None:
                    # The dashboard field is explicitly labelled UTC; never use server-local time.
                    dt = dt.replace(tzinfo=UTC)
                dt = dt.astimezone(UTC)
                if dt <= utcnow():
                    raise HTTPException(
                        status_code=400, detail="Scheduled time must be in the future."
                    )
                post.scheduled_for_utc = dt
            cancel_pending_outbox_for_post(
                session, post.id, reason="post_edited_or_rescheduled"
            )
            log_audit(
                session,
                AuditActor.WEB_ADMIN,
                "edit_queued_post",
                queue_id=post.id,
                details={
                    "caption_length": len(caption),
                    "title": post.title,
                    "priority": post.priority,
                    "scheduled_for_utc": ensure_utc(post.scheduled_for_utc).isoformat(),
                },
            )
            card = _serialize_post(post)
        return templates.TemplateResponse(
            request, "_post_card.html", {"post": card, "csrf_token": admin["csrf"]}
        )

    @app.get("/dashboard/posts/{queue_id}/audit", response_class=HTMLResponse)
    async def dashboard_audit(
        request: Request,
        queue_id: str,
        admin: dict[str, Any] = Depends(require_admin),
    ) -> Response:
        del admin
        with get_session() as session:
            logs = (
                session.execute(
                    select(AuditLog)
                    .where(AuditLog.queue_id == _parse_queue_uuid(queue_id))
                    .order_by(AuditLog.created_at.desc())
                    .limit(25)
                )
                .scalars()
                .all()
            )
            items = [
                {
                    "actor": entry.actor,
                    "action": entry.action,
                    "details": entry.details,
                    "created_at": ensure_utc(entry.created_at).isoformat(timespec="seconds")
                    if entry.created_at
                    else "",
                }
                for entry in logs
            ]
        return templates.TemplateResponse(request, "_audit_list.html", {"logs": items})

    # --- Social Platform OAuth 2.0 Connect Flows ---

    @app.get("/connect/{platform}")
    async def connect_platform(
        platform: str,
        owner_sub: str | None = Query(default=None),
        admin: dict[str, Any] = Depends(require_admin),
    ) -> RedirectResponse:
        del admin
        current_settings = get_settings()
        tenant_owner_sub = (owner_sub or current_settings.allowed_owner_sub).strip()
        if (
            not tenant_owner_sub
            or len(tenant_owner_sub) > 255
            or any(ord(char) < 32 for char in tenant_owner_sub)
        ):
            raise HTTPException(status_code=400, detail="A valid tenant subject is required.")
        if (
            not current_settings.multi_tenant_enabled
            and tenant_owner_sub != current_settings.allowed_owner_sub
        ):
            raise HTTPException(status_code=403, detail="Tenant selection is disabled.")
        try:
            plat = Platform(platform.lower())
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=f"Unknown platform: {platform}") from exc

        adapter = get_adapter(plat, current_settings)
        verifier, challenge = generate_pkce_pair()
        oauth_state = secrets.token_urlsafe(32)
        state_cookie = sign_payload(
            {
                "state": oauth_state,
                "platform": plat.value,
                "verifier": verifier,
                "owner_sub": tenant_owner_sub,
            },
            secret=current_settings.session_secret,
            ttl_seconds=600,
        )
        redirect_uri = current_settings.oauth_callback_url(plat.value)
        auth_url = adapter.build_auth_url(
            state=oauth_state, code_challenge=challenge, redirect_uri=redirect_uri
        )
        resp = RedirectResponse(url=auth_url, status_code=302)
        resp.set_cookie(
            OAUTH_STATE_COOKIE_NAME,
            state_cookie,
            httponly=True,
            samesite="lax",
            secure=current_settings.cookie_secure,
            max_age=600,
            path="/connect",
        )
        return resp

    @app.get("/connect/{platform}/callback")
    async def connect_platform_callback(
        request: Request,
        platform: str,
        code: str = Query(default=""),
        state: str = Query(default=""),
        error: str | None = Query(default=None),
        admin: dict[str, Any] = Depends(require_admin),
    ) -> RedirectResponse:
        del admin
        current_settings = get_settings()
        if error:
            resp = RedirectResponse(url="/dashboard?error=platform_oauth_denied", status_code=303)
            resp.delete_cookie(OAUTH_STATE_COOKIE_NAME, path="/connect")
            return resp
        try:
            plat = Platform(platform.lower())
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=f"Unknown platform: {platform}") from exc

        state_cookie = request.cookies.get(OAUTH_STATE_COOKIE_NAME, "")
        if not code:
            resp = RedirectResponse(url="/dashboard?error=missing_oauth_code", status_code=303)
            resp.delete_cookie(OAUTH_STATE_COOKIE_NAME, path="/connect")
            return resp
        if not state or not state_cookie:
            resp = RedirectResponse(url="/dashboard?error=invalid_oauth_state", status_code=303)
            resp.delete_cookie(OAUTH_STATE_COOKIE_NAME, path="/connect")
            return resp

        state_data = verify_signed_payload(state_cookie, current_settings.session_secret)
        expected_state = str(state_data.get("state", "")) if state_data else ""
        if (
            not state_data
            or not secrets.compare_digest(state, expected_state)
            or state_data.get("platform") != plat.value
        ):
            resp = RedirectResponse(url="/dashboard?error=expired_oauth_state", status_code=303)
            resp.delete_cookie(OAUTH_STATE_COOKIE_NAME, path="/connect")
            return resp

        tenant_owner_sub = str(state_data.get("owner_sub", "")).strip()
        if (
            not tenant_owner_sub
            or len(tenant_owner_sub) > 255
            or any(ord(char) < 32 for char in tenant_owner_sub)
            or (
                not current_settings.multi_tenant_enabled
                and tenant_owner_sub != current_settings.allowed_owner_sub
            )
        ):
            resp = RedirectResponse(url="/dashboard?error=invalid_oauth_tenant", status_code=303)
            resp.delete_cookie(OAUTH_STATE_COOKIE_NAME, path="/connect")
            return resp

        adapter = get_adapter(plat, current_settings)
        redirect_uri = current_settings.oauth_callback_url(plat.value)
        try:
            auth_result = await adapter.exchange_code(
                code=code,
                code_verifier=str(state_data["verifier"]),
                redirect_uri=redirect_uri,
            )
        except Exception as exc:
            logger.warning(
                "OAuth callback failed for %s (%s)", plat.value, type(exc).__name__
            )
            resp = RedirectResponse(
                url=f"/dashboard?error={plat.value}_oauth_failed", status_code=303
            )
            resp.delete_cookie(OAUTH_STATE_COOKIE_NAME, path="/connect")
            return resp

        cipher = TokenCipher(current_settings.fernet_key)
        with get_session() as session:
            existing = session.execute(
                select(SocialAccount).where(
                    SocialAccount.owner_sub == tenant_owner_sub,
                    SocialAccount.platform == plat,
                    SocialAccount.platform_user_id == auth_result.platform_user_id,
                )
            ).scalar_one_or_none()
            if existing:
                existing.handle = auth_result.handle
                existing.access_token_enc = cipher.encrypt(auth_result.access_token)
                if auth_result.refresh_token:
                    existing.refresh_token_enc = cipher.encrypt(auth_result.refresh_token)
                existing.token_expires_at = auth_result.expires_at
                existing.is_active = True
                if auth_result.extra_metadata:
                    existing.extra_metadata = auth_result.extra_metadata
            else:
                account = SocialAccount(
                    owner_sub=tenant_owner_sub,
                    platform=plat,
                    platform_user_id=auth_result.platform_user_id,
                    handle=auth_result.handle,
                    access_token_enc=cipher.encrypt(auth_result.access_token),
                    refresh_token_enc=cipher.encrypt_optional(auth_result.refresh_token),
                    token_expires_at=auth_result.expires_at,
                    is_active=True,
                    extra_metadata=auth_result.extra_metadata or None,
                )
                session.add(account)

            log_audit(
                session,
                AuditActor.WEB_ADMIN,
                "account_connected",
                details={"platform": plat.value, "handle": auth_result.handle},
            )

        resp = RedirectResponse(url=f"/dashboard?connected={plat.value}", status_code=303)
        resp.delete_cookie(OAUTH_STATE_COOKIE_NAME, path="/connect")
        return resp

    # Mount MCP Streamable HTTP app
    app.mount("/mcp", mcp_app)
    return app


app = create_app()

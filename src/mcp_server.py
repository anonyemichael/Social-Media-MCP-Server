"""MCP interface for safe social account, media, draft, and publishing workflows."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.analytics_tools import register_analytics_tools
from src.config import get_settings
from src.db import (
    AuditActor,
    MediaType,
    PostQueue,
    QueueStatus,
    SocialAccount,
    StagedMedia,
    ensure_utc,
    get_session,
    log_audit,
    utcnow,
)
from src.media_inspect import MediaInspectError
from src.outbox import cancel_pending_outbox_for_post
from src.r2_storage import NativeR2Storage, R2Error, stage_media_from_url_r2
from src.security import SSRFBlockedError
from src.storage import MediaError, S3R2Storage, StorageBackend
from src.storage import stage_media_from_url as _stage_media
from src.tenant import current_owner_sub
from src.validators import validate_post_content

mcp = MCPServer("social-media-mcp-queue")

_storage_override: StorageBackend | None = None


def set_storage_override(storage: StorageBackend | None) -> None:
    """Allow tests to inject an in-memory storage backend."""
    global _storage_override
    _storage_override = storage


def _get_storage() -> StorageBackend:
    if _storage_override is not None:
        return _storage_override
    return S3R2Storage(get_settings())


def _parse_uuid(raw: str, label: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid {label} UUID: {raw!r}") from exc


def _parse_future_iso(iso_str: str) -> datetime:
    cleaned = iso_str.strip()
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Invalid ISO-8601 timestamp: {iso_str!r}. Example: '2026-12-30T15:00:00Z'."
        ) from exc
    dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    if dt <= utcnow():
        raise ValueError("scheduled_for_iso must be a future UTC timestamp.")
    return dt


def _token_health(expires_at: datetime) -> str:
    exp = ensure_utc(expires_at)
    now = utcnow()
    if exp is None or exp <= now:
        return "expired"
    if exp <= now + timedelta(hours=24):
        return "expiring_soon"
    return "ok"


@mcp.tool()
def list_connected_handles() -> list[dict[str, Any]]:
    """List active social accounts belonging only to the authenticated tenant."""
    owner_sub = current_owner_sub()
    with get_session() as session:
        stmt = (
            select(SocialAccount)
            .where(
                SocialAccount.is_active.is_(True),
                SocialAccount.owner_sub == owner_sub,
            )
            .order_by(SocialAccount.platform, SocialAccount.handle)
        )
        accounts = session.execute(stmt).scalars().all()
        return [
            {
                "account_id": str(acct.id),
                "platform": acct.platform.value,
                "handle": acct.handle,
                "token_health": _token_health(acct.token_expires_at),
                "token_expires_at": ensure_utc(acct.token_expires_at).isoformat()
                if acct.token_expires_at
                else None,
            }
            for acct in accounts
        ]


@mcp.tool()
async def stage_media_from_url(
    source_url: str,
    media_type: Literal["image", "video"],
) -> dict[str, Any]:
    """Download media from a public HTTP/HTTPS URL, inspect metadata, and stage in R2/S3."""
    settings = get_settings()
    try:
        owner_sub = current_owner_sub()
        mtype = MediaType(media_type)
        with get_session() as session:
            storage = _get_storage()
            if isinstance(storage, NativeR2Storage):
                staged = await stage_media_from_url_r2(
                    session=session,
                    storage=storage,
                    settings=settings,
                    owner_sub=owner_sub,
                    source_url=source_url,
                    media_type=mtype,
                )
            else:
                staged = await _stage_media(
                    session=session,
                    storage=storage,
                    source_url=source_url,
                    media_type=mtype,
                    max_bytes=settings.max_media_bytes,
                    owner_sub=owner_sub,
                )
            log_audit(
                session,
                AuditActor.MCP_AI,
                "stage_media",
                details={
                    "media_id": str(staged.id),
                    "media_type": staged.media_type.value,
                    "mime_type": staged.mime_type,
                    "file_size_bytes": staged.file_size_bytes,
                },
            )
            return {
                "ok": True,
                "media_id": str(staged.id),
                "media_type": staged.media_type.value,
                "mime_type": staged.mime_type,
                "public_url": staged.public_url,
                "file_size_bytes": staged.file_size_bytes,
                "width": staged.width,
                "height": staged.height,
                "duration_seconds": staged.duration_seconds,
            }
    except (
        SSRFBlockedError,
        MediaError,
        MediaInspectError,
        R2Error,
        ValueError,
        PermissionError,
    ) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def validate_post_draft(
    account_id: str,
    caption: str,
    media_id: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    """Dry-run validate a post draft against platform text, title, and media rules."""
    try:
        owner_sub = current_owner_sub()
        acct_uuid = _parse_uuid(account_id, "account_id")
        media_uuid = _parse_uuid(media_id, "media_id") if media_id else None
    except (ValueError, PermissionError) as exc:
        return {"valid": False, "errors": [str(exc)], "warnings": []}

    with get_session() as session:
        account = session.execute(
            select(SocialAccount).where(
                SocialAccount.id == acct_uuid,
                SocialAccount.owner_sub == owner_sub,
            )
        ).scalar_one_or_none()
        if not account or not account.is_active:
            return {
                "valid": False,
                "errors": [f"Active social account not found for account_id={account_id}"],
                "warnings": [],
            }
        media: StagedMedia | None = None
        if media_uuid is not None:
            media = session.execute(
                select(StagedMedia).where(
                    StagedMedia.id == media_uuid,
                    StagedMedia.owner_sub == owner_sub,
                )
            ).scalar_one_or_none()
            if not media:
                return {
                    "valid": False,
                    "errors": [f"Staged media not found for media_id={media_id}"],
                    "warnings": [],
                }
        result = validate_post_content(
            platform=account.platform,
            caption=caption,
            media=media,
            title=title,
        )
        payload = result.to_dict()
        payload["account_id"] = str(account.id)
        payload["handle"] = account.handle
        return payload


@mcp.tool()
def queue_post_for_review(
    account_id: str,
    caption: str,
    scheduled_for_iso: str,
    media_id: str | None = None,
    title: str | None = None,
    priority: int = 0,
) -> dict[str, Any]:
    """Queue a validated post as 'pending_review' for human approval before publishing."""
    settings = get_settings()
    try:
        owner_sub = current_owner_sub()
        acct_uuid = _parse_uuid(account_id, "account_id")
        media_uuid = _parse_uuid(media_id, "media_id") if media_id else None
        scheduled_dt = _parse_future_iso(scheduled_for_iso)
        if not isinstance(priority, int) or isinstance(priority, bool) or not 0 <= priority <= 100:
            raise ValueError("priority must be an integer between 0 and 100.")
    except (ValueError, PermissionError) as exc:
        return {"ok": False, "error": str(exc)}

    with get_session() as session:
        account = session.execute(
            select(SocialAccount).where(
                SocialAccount.id == acct_uuid,
                SocialAccount.owner_sub == owner_sub,
            )
        ).scalar_one_or_none()
        if not account or not account.is_active:
            return {"ok": False, "error": f"Active social account not found: {account_id}"}

        media: StagedMedia | None = None
        if media_uuid is not None:
            media = session.execute(
                select(StagedMedia).where(
                    StagedMedia.id == media_uuid,
                    StagedMedia.owner_sub == owner_sub,
                )
            ).scalar_one_or_none()
            if not media:
                return {"ok": False, "error": f"Staged media not found: {media_id}"}

        validation = validate_post_content(
            platform=account.platform,
            caption=caption,
            media=media,
            title=title,
        )
        if not validation.valid:
            return {
                "ok": False,
                "error": "Validation failed.",
                "validation": validation.to_dict(),
            }

        account_handle = account.handle
        request_fingerprint = hashlib.sha256(
            "\\0".join(
                [
                    str(account.id),
                    title.strip() if title else "",
                    caption,
                    str(media.id) if media else "",
                    scheduled_dt.isoformat(),
                    str(priority),
                ]
            ).encode()
        ).hexdigest()
        existing = session.execute(
            select(PostQueue).where(PostQueue.request_fingerprint == request_fingerprint)
        ).scalar_one_or_none()
        if existing is not None:
            return {
                "ok": True,
                "duplicate": True,
                "queue_id": str(existing.id),
                "platform": existing.platform,
                "handle": account_handle,
                "status": existing.status.value,
                "scheduled_for_utc": ensure_utc(existing.scheduled_for_utc).isoformat(),
                "review_url": (
                    f"{settings.public_base_url}/dashboard?status=pending_review#post-{existing.id}"
                ),
                "warnings": validation.warnings,
            }

        post = PostQueue(
            account_id=account.id,
            platform=account.platform.value,
            title=title.strip() if title else None,
            caption=caption,
            media_id=media.id if media else None,
            scheduled_for_utc=scheduled_dt,
            status=QueueStatus.PENDING_REVIEW,
            priority=priority,
            request_fingerprint=request_fingerprint,
        )
        session.add(post)
        try:
            session.flush()
        except IntegrityError:
            # A concurrent identical request may win the unique fingerprint insert.
            session.rollback()
            existing = session.execute(
                select(PostQueue).where(
                    PostQueue.request_fingerprint == request_fingerprint
                )
            ).scalar_one_or_none()
            if existing is None:
                raise
            return {
                "ok": True,
                "duplicate": True,
                "queue_id": str(existing.id),
                "platform": existing.platform,
                "handle": account.handle,
                "status": existing.status.value,
                "scheduled_for_utc": ensure_utc(existing.scheduled_for_utc).isoformat(),
                "review_url": (
                    f"{settings.public_base_url}/dashboard?status=pending_review#post-{existing.id}"
                ),
                "warnings": validation.warnings,
            }
        log_audit(
            session,
            AuditActor.MCP_AI,
            "queue_post",
            queue_id=post.id,
            details={
                "platform": post.platform,
                "account_id": str(account.id),
                "scheduled_for_utc": scheduled_dt.isoformat(),
                "has_media": media is not None,
                "priority": priority,
            },
        )
        return {
            "ok": True,
            "queue_id": str(post.id),
            "platform": post.platform,
            "handle": account.handle,
            "status": post.status.value,
            "priority": post.priority,
            "scheduled_for_utc": scheduled_dt.isoformat(),
            "review_url": (
                f"{settings.public_base_url}/dashboard?status=pending_review#post-{post.id}"
            ),
            "warnings": validation.warnings,
        }


@mcp.tool()
def list_review_queue(
    status: str = "pending_review",
    limit: int = 20,
) -> list[dict[str, Any]]:
    """List the authenticated tenant's queued posts filtered by status."""
    owner_sub = current_owner_sub()
    try:
        queue_status = QueueStatus(status.lower())
    except ValueError:
        valid = ", ".join(s.value for s in QueueStatus)
        return [{"error": f"Invalid status {status!r}. Valid values: {valid}"}]

    clamped_limit = max(1, min(limit, 100))
    with get_session() as session:
        stmt = (
            select(PostQueue)
            .join(SocialAccount, SocialAccount.id == PostQueue.account_id)
            .where(
                PostQueue.status == queue_status,
                SocialAccount.owner_sub == owner_sub,
            )
            .order_by(
                PostQueue.priority.desc(),
                PostQueue.scheduled_for_utc.asc(),
                PostQueue.created_at.asc(),
                PostQueue.id.asc(),
            )
            .limit(clamped_limit)
        )
        posts = session.execute(stmt).scalars().all()
        results: list[dict[str, Any]] = []
        for post in posts:
            sched = ensure_utc(post.scheduled_for_utc)
            results.append(
                {
                    "queue_id": str(post.id),
                    "account_id": str(post.account_id),
                    "platform": post.platform,
                    "handle": post.account.handle if post.account else "",
                    "title": post.title,
                    "caption": post.caption,
                    "media_url": post.media.public_url if post.media else None,
                    "media_type": post.media.media_type.value if post.media else None,
                    "scheduled_for_utc": sched.isoformat() if sched else None,
                    "status": post.status.value,
                    "priority": post.priority,
                    "retry_count": post.retry_count,
                    "published_url": post.published_url,
                    "error_message": post.error_message,
                }
            )
        return results


@mcp.tool()
def edit_queued_post(
    queue_id: str,
    caption: str | None = None,
    title: str | None = None,
    scheduled_for_iso: str | None = None,
) -> dict[str, Any]:
    """Edit caption, title, or scheduled time for a post in pending_review or approved state."""
    try:
        owner_sub = current_owner_sub()
        post_uuid = _parse_uuid(queue_id, "queue_id")
        new_sched = _parse_future_iso(scheduled_for_iso) if scheduled_for_iso else None
    except (ValueError, PermissionError) as exc:
        return {"ok": False, "error": str(exc)}

    with get_session() as session:
        post = session.execute(
            select(PostQueue)
            .join(SocialAccount, SocialAccount.id == PostQueue.account_id)
            .where(PostQueue.id == post_uuid, SocialAccount.owner_sub == owner_sub)
        ).scalar_one_or_none()
        if not post:
            return {"ok": False, "error": f"Queued post not found: {queue_id}"}
        if post.status not in {QueueStatus.PENDING_REVIEW, QueueStatus.APPROVED}:
            return {
                "ok": False,
                "error": f"Cannot edit post in status {post.status.value!r}.",
            }

        new_caption = caption if caption is not None else post.caption
        new_title = title.strip() if title is not None else post.title
        validation = validate_post_content(
            platform=post.platform,
            caption=new_caption,
            media=post.media,
            title=new_title,
        )
        if not validation.valid:
            return {
                "ok": False,
                "error": "Validation failed for edited draft.",
                "validation": validation.to_dict(),
            }

        changes: dict[str, Any] = {}
        if caption is not None:
            post.caption = new_caption
            changes["caption_length"] = len(new_caption)
        if title is not None:
            post.title = new_title or None
            changes["title"] = post.title
        if new_sched is not None:
            post.scheduled_for_utc = new_sched
            changes["scheduled_for_utc"] = new_sched.isoformat()
        if changes:
            cancel_pending_outbox_for_post(
                session, post.id, reason="post_edited_or_rescheduled"
            )

        log_audit(
            session,
            AuditActor.MCP_AI,
            "edit_queued_post",
            queue_id=post.id,
            details=changes,
        )
        sched = ensure_utc(post.scheduled_for_utc)
        return {
            "ok": True,
            "queue_id": str(post.id),
            "status": post.status.value,
            "title": post.title,
            "caption": post.caption,
            "scheduled_for_utc": sched.isoformat() if sched else None,
            "warnings": validation.warnings,
        }


@mcp.tool()
def approve_or_reject_post(
    queue_id: str,
    decision: Literal["approve", "reject"],
) -> dict[str, Any]:
    """Approve (eligible for scheduled publishing) or reject a queued post."""
    settings = get_settings()
    if decision == "approve" and not settings.allow_mcp_approval:
        return {
            "ok": False,
            "error": (
                "Direct MCP approval is disabled (ALLOW_MCP_APPROVAL=false). "
                "Please approve this post in the web review dashboard."
            ),
        }

    try:
        owner_sub = current_owner_sub()
        post_uuid = _parse_uuid(queue_id, "queue_id")
    except (ValueError, PermissionError) as exc:
        return {"ok": False, "error": str(exc)}

    with get_session() as session:
        post = session.execute(
            select(PostQueue)
            .join(SocialAccount, SocialAccount.id == PostQueue.account_id)
            .where(PostQueue.id == post_uuid, SocialAccount.owner_sub == owner_sub)
        ).scalar_one_or_none()
        if not post:
            return {"ok": False, "error": f"Queued post not found: {queue_id}"}

        allowed_from = {QueueStatus.PENDING_REVIEW}
        if decision == "reject":
            allowed_from.add(QueueStatus.APPROVED)
        if post.status not in allowed_from:
            return {
                "ok": False,
                "error": f"Cannot {decision} post in status {post.status.value!r}.",
            }

        post.status = QueueStatus.APPROVED if decision == "approve" else QueueStatus.REJECTED
        if decision == "reject":
            cancel_pending_outbox_for_post(session, post.id, reason="post_rejected")
        log_audit(
            session,
            AuditActor.MCP_AI,
            f"post_{decision}d",
            queue_id=post.id,
            details={"new_status": post.status.value},
        )
        sched = ensure_utc(post.scheduled_for_utc)
        return {
            "ok": True,
            "queue_id": str(post.id),
            "platform": post.platform,
            "status": post.status.value,
            "scheduled_for_utc": sched.isoformat() if sched else None,
        }


def _page_bounds(limit: int, offset: int) -> tuple[int, int]:
    """Validate bounded offset pagination shared by read-only MCP tools."""
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer between 1 and 100.")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError("offset must be a non-negative integer.")
    return limit, offset


@mcp.tool()
def get_queued_post(queue_id: str) -> dict[str, Any]:
    """Get one queued post by UUID, including status and safe publishing metadata.

    Returns no OAuth credentials, provider tokens, storage keys, or internal database data.
    """
    try:
        owner_sub = current_owner_sub()
        post_uuid = _parse_uuid(queue_id, "queue_id")
    except (ValueError, PermissionError) as exc:
        return {"ok": False, "error": {"code": "invalid_argument", "message": str(exc)}}

    with get_session() as session:
        post = session.execute(
            select(PostQueue)
            .join(SocialAccount, SocialAccount.id == PostQueue.account_id)
            .where(PostQueue.id == post_uuid, SocialAccount.owner_sub == owner_sub)
        ).scalar_one_or_none()
        if post is None:
            return {
                "ok": False,
                "error": {"code": "not_found", "message": "Queued post was not found."},
            }
        scheduled = ensure_utc(post.scheduled_for_utc)
        published = ensure_utc(post.published_at)
        return {
            "ok": True,
            "data": {
                "queue_id": str(post.id),
                "account_id": str(post.account_id),
                "platform": post.platform,
                "handle": post.account.handle if post.account else None,
                "title": post.title,
                "caption": post.caption,
                "media_url": post.media.public_url if post.media else None,
                "media_type": post.media.media_type.value if post.media else None,
                "status": post.status.value,
                "scheduled_for_utc": scheduled.isoformat() if scheduled else None,
                "published_at_utc": published.isoformat() if published else None,
                "published_url": post.published_url,
                "retry_count": post.retry_count,
                "error_message": post.error_message,
            },
        }


@mcp.tool()
def list_staged_media(limit: int = 20, offset: int = 0) -> dict[str, Any]:
    """List staged media using offset pagination (limit 1-100; offset >= 0).

    Returns media metadata and public delivery URLs only; storage credentials and object keys
    are never exposed. Use the returned media_id when validating or queuing a draft.
    """
    try:
        owner_sub = current_owner_sub()
        page_size, page_offset = _page_bounds(limit, offset)
    except (ValueError, PermissionError) as exc:
        return {"ok": False, "error": {"code": "invalid_argument", "message": str(exc)}}

    with get_session() as session:
        stmt = (
            select(StagedMedia)
            .where(StagedMedia.owner_sub == owner_sub)
            .order_by(StagedMedia.created_at.desc(), StagedMedia.id.desc())
            .offset(page_offset)
            .limit(page_size + 1)
        )
        rows = session.execute(stmt).scalars().all()
        has_more = len(rows) > page_size
        items = rows[:page_size]
        return {
            "ok": True,
            "data": [
                {
                    "media_id": str(item.id),
                    "media_type": item.media_type.value,
                    "mime_type": item.mime_type,
                    "public_url": item.public_url,
                    "file_size_bytes": item.file_size_bytes,
                    "width": item.width,
                    "height": item.height,
                    "duration_seconds": item.duration_seconds,
                    "created_at_utc": ensure_utc(item.created_at).isoformat(),
                }
                for item in items
            ],
            "pagination": {
                "limit": page_size,
                "offset": page_offset,
                "has_more": has_more,
                "next_offset": page_offset + page_size if has_more else None,
            },
        }


@mcp.tool()
def list_post_history(
    status: str | None = None,
    account_id: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """List publishing history with optional status/account filters and offset pagination.

    Status may be any queue status (including published, simulated, failed, and
    reconciliation_required). Results are newest-first. This is operational history,
    not provider analytics; platform metric snapshots are not fabricated.
    """
    try:
        owner_sub = current_owner_sub()
        page_size, page_offset = _page_bounds(limit, offset)
        account_uuid = _parse_uuid(account_id, "account_id") if account_id else None
        queue_status = QueueStatus(status.lower()) if status else None
    except (ValueError, AttributeError, PermissionError) as exc:
        return {"ok": False, "error": {"code": "invalid_argument", "message": str(exc)}}

    with get_session() as session:
        stmt = (
            select(PostQueue)
            .join(SocialAccount, SocialAccount.id == PostQueue.account_id)
            .where(SocialAccount.owner_sub == owner_sub)
        )
        if queue_status is not None:
            stmt = stmt.where(PostQueue.status == queue_status)
        if account_uuid is not None:
            stmt = stmt.where(PostQueue.account_id == account_uuid)
        stmt = (
            stmt.order_by(PostQueue.created_at.desc(), PostQueue.id.desc())
            .offset(page_offset)
            .limit(page_size + 1)
        )
        rows = session.execute(stmt).scalars().all()
        has_more = len(rows) > page_size
        items = rows[:page_size]
        return {
            "ok": True,
            "data": [
                {
                    "queue_id": str(post.id),
                    "account_id": str(post.account_id),
                    "platform": post.platform,
                    "handle": post.account.handle if post.account else None,
                    "title": post.title,
                    "caption": post.caption,
                    "status": post.status.value,
                    "scheduled_for_utc": (
                        ensure_utc(post.scheduled_for_utc).isoformat()
                        if post.scheduled_for_utc else None
                    ),
                    "published_at_utc": (
                        ensure_utc(post.published_at).isoformat()
                        if post.published_at else None
                    ),
                    "published_url": post.published_url,
                    "retry_count": post.retry_count,
                    "error_message": post.error_message,
                }
                for post in items
            ],
            "pagination": {
                "limit": page_size,
                "offset": page_offset,
                "has_more": has_more,
                "next_offset": page_offset + page_size if has_more else None,
            },
        }


@mcp.tool()
def cancel_queued_post(queue_id: str) -> dict[str, Any]:
    """Cancel a post that has not started publishing.

    Cancellation uses a row lock on PostgreSQL to race safely with worker claims.
    Publishing and ambiguous posts cannot be cancelled.
    """
    try:
        owner_sub = current_owner_sub()
        post_uuid = _parse_uuid(queue_id, "queue_id")
    except (ValueError, PermissionError) as exc:
        return {"ok": False, "error": {"code": "invalid_argument", "message": str(exc)}}

    with get_session() as session:
        stmt = (
            select(PostQueue)
            .join(SocialAccount, SocialAccount.id == PostQueue.account_id)
            .where(PostQueue.id == post_uuid, SocialAccount.owner_sub == owner_sub)
        )
        if session.get_bind().dialect.name == "postgresql":
            stmt = stmt.with_for_update()
        post = session.execute(stmt).scalar_one_or_none()
        if post is None:
            return {
                "ok": False,
                "error": {"code": "not_found", "message": "Queued post was not found."},
            }
        if post.status not in {QueueStatus.PENDING_REVIEW, QueueStatus.APPROVED}:
            return {
                "ok": False,
                "error": {
                    "code": "invalid_state",
                    "message": f"Cannot cancel a post in {post.status.value!r} state.",
                },
            }
        previous_status = post.status.value
        post.status = QueueStatus.CANCELLED
        post.error_message = None
        cancel_pending_outbox_for_post(session, post.id, reason="post_cancelled")
        log_audit(
            session,
            AuditActor.MCP_AI,
            "cancel_queued_post",
            queue_id=post.id,
            details={"previous_status": previous_status},
        )
        return {"ok": True, "queue_id": str(post.id), "status": post.status.value}


# Keep platform analytics handlers isolated from the core publishing workflow.
register_analytics_tools(mcp)

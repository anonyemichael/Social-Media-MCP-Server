"""MCP server exposing all 7 social media scheduling and review queue tools."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from sqlalchemy import select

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
from src.security import SSRFBlockedError
from src.storage import MediaError, S3R2Storage, StorageBackend
from src.storage import stage_media_from_url as _stage_media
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
    """List all active connected social media accounts and their OAuth token health."""
    with get_session() as session:
        stmt = (
            select(SocialAccount)
            .where(SocialAccount.is_active.is_(True))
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
        mtype = MediaType(media_type)
        with get_session() as session:
            staged = await _stage_media(
                session=session,
                storage=_get_storage(),
                source_url=source_url,
                media_type=mtype,
                max_bytes=settings.max_media_bytes,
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
    except (SSRFBlockedError, MediaError, ValueError) as exc:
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
        acct_uuid = _parse_uuid(account_id, "account_id")
        media_uuid = _parse_uuid(media_id, "media_id") if media_id else None
    except ValueError as exc:
        return {"valid": False, "errors": [str(exc)], "warnings": []}

    with get_session() as session:
        account = session.get(SocialAccount, acct_uuid)
        if not account or not account.is_active:
            return {
                "valid": False,
                "errors": [f"Active social account not found for account_id={account_id}"],
                "warnings": [],
            }
        media: StagedMedia | None = None
        if media_uuid is not None:
            media = session.get(StagedMedia, media_uuid)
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
) -> dict[str, Any]:
    """Queue a validated post as 'pending_review' for human approval before publishing."""
    settings = get_settings()
    try:
        acct_uuid = _parse_uuid(account_id, "account_id")
        media_uuid = _parse_uuid(media_id, "media_id") if media_id else None
        scheduled_dt = _parse_future_iso(scheduled_for_iso)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    with get_session() as session:
        account = session.get(SocialAccount, acct_uuid)
        if not account or not account.is_active:
            return {"ok": False, "error": f"Active social account not found: {account_id}"}

        media: StagedMedia | None = None
        if media_uuid is not None:
            media = session.get(StagedMedia, media_uuid)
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

        post = PostQueue(
            account_id=account.id,
            platform=account.platform.value,
            title=title.strip() if title else None,
            caption=caption,
            media_id=media.id if media else None,
            scheduled_for_utc=scheduled_dt,
            status=QueueStatus.PENDING_REVIEW,
        )
        session.add(post)
        session.flush()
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
            },
        )
        return {
            "ok": True,
            "queue_id": str(post.id),
            "platform": post.platform,
            "handle": account.handle,
            "status": post.status.value,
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
    """List queued posts filtered by status, ordered by scheduled_for_utc ascending."""
    try:
        queue_status = QueueStatus(status.lower())
    except ValueError:
        valid = ", ".join(s.value for s in QueueStatus)
        return [{"error": f"Invalid status {status!r}. Valid values: {valid}"}]

    clamped_limit = max(1, min(limit, 100))
    with get_session() as session:
        stmt = (
            select(PostQueue)
            .where(PostQueue.status == queue_status)
            .order_by(PostQueue.scheduled_for_utc.asc())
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
        post_uuid = _parse_uuid(queue_id, "queue_id")
        new_sched = _parse_future_iso(scheduled_for_iso) if scheduled_for_iso else None
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    with get_session() as session:
        post = session.get(PostQueue, post_uuid)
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
        post_uuid = _parse_uuid(queue_id, "queue_id")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    with get_session() as session:
        post = session.get(PostQueue, post_uuid)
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


# Register analytics tools separately to keep provider code out of the queue workflow.
from src.analytics_tools import register_analytics_tools

register_analytics_tools(mcp)

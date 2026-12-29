"""MCP analytics tools for collecting and reporting provider measurements."""
from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import select

from src.adapters import get_adapter
from src.adapters.base import AdapterError, ensure_fresh_token
from src.analytics import AnalyticsError, collect_post_metrics
from src.config import get_settings
from src.db import (
    AnalyticsSnapshot,
    Platform,
    PostQueue,
    QueueStatus,
    SocialAccount,
    ensure_utc,
    get_session,
    utcnow,
)
from src.security import TokenCipher
from src.tenant import current_owner_sub


def _uuid(value: str, label: str) -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Invalid {label} UUID.") from exc


def _date_bound(value: str | None, *, end: bool = False) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("Dates must use YYYY-MM-DD format.") from exc
    bound = datetime.combine(parsed, datetime.min.time(), tzinfo=UTC)
    return bound + timedelta(days=1) if end else bound


def register_analytics_tools(mcp: Any) -> None:
    """Register analytics tools on the existing MCP server instance."""

    @mcp.tool()
    async def refresh_post_analytics(
        account_id: str,
        queue_id: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Fetch official analytics for a bounded page of published posts."""
        try:
            account_uuid = _uuid(account_id, "account_id")
            post_uuid = _uuid(queue_id, "queue_id") if queue_id else None
            bounded_offset = max(0, min(int(offset), 5000))
            bounded_limit = max(1, min(int(limit), 50))
        except (ValueError, TypeError) as exc:
            return {"ok": False, "error": str(exc)}

        try:
            owner_sub = current_owner_sub()
        except PermissionError as exc:
            return {"ok": False, "error": str(exc)}
        settings = get_settings()
        cipher = TokenCipher(settings.fernet_key)
        # Phase A: short DB read to load matching posts (no network I/O under DB lock).
        with get_session() as session:
            account = session.execute(
                select(SocialAccount).where(
                    SocialAccount.id == account_uuid,
                    SocialAccount.owner_sub == owner_sub,
                )
            ).scalar_one_or_none()
            if not account or not account.is_active:
                return {"ok": False, "error": "Active social account not found."}
            stmt = (
                select(PostQueue)
                .where(
                    PostQueue.account_id == account.id,
                    PostQueue.status == QueueStatus.PUBLISHED,
                    PostQueue.platform_post_id.is_not(None),
                )
                .order_by(PostQueue.published_at.desc(), PostQueue.created_at.desc())
                .offset(bounded_offset)
                .limit(bounded_limit + 1)
            )
            if post_uuid is not None:
                stmt = stmt.where(PostQueue.id == post_uuid)
            posts = session.execute(stmt).scalars().all()
            has_more = len(posts) > bounded_limit
            posts = posts[:bounded_limit]
            if not posts:
                return {
                    "ok": True, "created": 0, "next_offset": None,
                    "message": "No real published posts matched.",
                }
            account_id_val = account.id
            account_platform = account.platform
            account_extra = dict(account.extra_metadata or {})
            post_targets = [
                (p.id, str(p.platform_post_id), ensure_utc(p.published_at))
                for p in posts
            ]

        adapter = get_adapter(account_platform, settings)
        # Phase B: token refresh inside short DB session.
        with get_session() as session:
            db_account = session.get(SocialAccount, account_id_val)
            if not db_account or not db_account.is_active:
                return {"ok": False, "error": "Active social account not found."}
            try:
                token = await ensure_fresh_token(
                    session, db_account, cipher, adapter, dry_run=False
                )
            except AdapterError:
                return {
                    "ok": False,
                    "error": (
                        "The platform access token could not be refreshed; reconnect the account."
                    ),
                }

        # Phase C: collect metrics from provider API with no DB connection held open.
        collected: list[tuple[uuid.UUID, str, dict[str, Any]]] = []
        for target_post_id, platform_post_id, published_at in post_targets:
            try:
                result = await collect_post_metrics(
                    account_platform,
                    token,
                    platform_post_id,
                    published_at,
                    settings,
                    extra_metadata=account_extra,
                )
            except (AnalyticsError, httpx.HTTPError, ValueError, TypeError, KeyError):
                result = {
                    "status": "error", "metrics": {}, "available_metrics": [],
                    "reason": "The provider analytics response could not be processed.",
                    "source": "official_platform_api",
                }
            collected.append((target_post_id, platform_post_id, result))

        # Phase D: persist immutable analytics snapshots in a short DB transaction.
        created: list[dict[str, Any]] = []
        with get_session() as session:
            for target_post_id, platform_post_id, result in collected:
                snapshot = AnalyticsSnapshot(
                    post_queue_id=target_post_id,
                    account_id=account_id_val,
                    platform=account_platform.value,
                    captured_at=utcnow(),
                    status=result["status"],
                    metrics=result["metrics"],
                    available_metrics=result["available_metrics"],
                    reason=result.get("reason"),
                    source=result["source"],
                )
                session.add(snapshot)
                session.flush()
                created.append({
                    "snapshot_id": str(snapshot.id),
                    "queue_id": str(target_post_id),
                    "platform_post_id": platform_post_id,
                    "status": snapshot.status,
                    "available_metrics": snapshot.available_metrics,
                    "reason": snapshot.reason,
                })
        return {
            "ok": True,
            "created": len(created),
            "snapshots": created,
            "next_offset": bounded_offset + len(created) if has_more else None,
        }

    @mcp.tool()
    def get_analytics_report(
        account_id: str | None = None,
        platform: str | None = None,
        queue_id: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Report analytics by account, platform, post and UTC snapshot date range."""
        try:
            owner_sub = current_owner_sub()
            account_uuid = _uuid(account_id, "account_id") if account_id else None
            post_uuid = _uuid(queue_id, "queue_id") if queue_id else None
            start = _date_bound(start_date)
            end = _date_bound(end_date, end=True)
            selected_platform = Platform(platform.lower()) if platform else None
            if start and end and start >= end:
                raise ValueError("start_date must be on or before end_date.")
        except (ValueError, PermissionError) as exc:
            return {"ok": False, "error": str(exc)}

        stmt = (
            select(AnalyticsSnapshot, PostQueue, SocialAccount)
            .join(PostQueue, AnalyticsSnapshot.post_queue_id == PostQueue.id)
            .join(SocialAccount, AnalyticsSnapshot.account_id == SocialAccount.id)
            .where(SocialAccount.owner_sub == owner_sub)
        )
        if account_uuid:
            stmt = stmt.where(AnalyticsSnapshot.account_id == account_uuid)
        if selected_platform:
            stmt = stmt.where(AnalyticsSnapshot.platform == selected_platform.value)
        if post_uuid:
            stmt = stmt.where(AnalyticsSnapshot.post_queue_id == post_uuid)
        if start:
            stmt = stmt.where(AnalyticsSnapshot.captured_at >= start)
        if end:
            stmt = stmt.where(AnalyticsSnapshot.captured_at < end)

        bounded_limit = max(1, min(int(limit), 200))
        bounded_offset = max(0, min(int(offset), 5000))
        with get_session() as session:
            rows = session.execute(
                stmt.order_by(AnalyticsSnapshot.captured_at.desc())
                .offset(bounded_offset)
                .limit(bounded_limit + 1)
            ).all()

        truncated = len(rows) > bounded_limit
        rows = rows[:bounded_limit]
        latest: dict[str, dict[str, Any]] = {}
        snapshots: list[dict[str, Any]] = []
        for snapshot, post, account in rows:
            captured = ensure_utc(snapshot.captured_at)
            item = {
                "snapshot_id": str(snapshot.id),
                "queue_id": str(post.id),
                "account_id": str(account.id),
                "handle": account.handle,
                "platform": snapshot.platform,
                "platform_post_id": post.platform_post_id,
                "published_url": post.published_url,
                "captured_at": captured.isoformat() if captured else None,
                "status": snapshot.status,
                "metrics": snapshot.metrics,
                "available_metrics": snapshot.available_metrics,
                "reason": snapshot.reason,
            }
            snapshots.append(item)
            key = str(post.id)
            if key not in latest:
                latest[key] = {
                    "queue_id": key,
                    "account_id": str(account.id),
                    "handle": account.handle,
                    "platform": snapshot.platform,
                    "platform_post_id": post.platform_post_id,
                    "published_url": post.published_url,
                    "captured_at": item["captured_at"],
                    "status": snapshot.status,
                    "latest_metrics": snapshot.metrics,
                    "available_metrics": snapshot.available_metrics,
                }

        totals: dict[str, float] = {}
        grouped: dict[str, dict[str, Any]] = {}
        for item in latest.values():
            group_key = f"{item['account_id']}:{item['platform']}"
            group = grouped.setdefault(
                group_key,
                {
                    "account_id": item["account_id"],
                    "handle": item["handle"],
                    "platform": item["platform"],
                    "post_count": 0,
                    "metrics": {},
                },
            )
            group["post_count"] += 1
            for name, value in item["latest_metrics"].items():
                if (
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and name not in {"averageViewDuration", "averageViewPercentage"}
                ):
                    totals[name] = totals.get(name, 0) + value
                    group["metrics"][name] = group["metrics"].get(name, 0) + value

        return {
            "ok": True,
            "filters": {
                "account_id": account_id,
                "platform": selected_platform.value if selected_platform else None,
                "queue_id": queue_id, "start_date": start_date, "end_date": end_date,
                "limit": bounded_limit,
            },
            "snapshot_count": len(snapshots),
            "post_count": len(latest),
            "totals": totals,
            "groups": list(grouped.values()),
            "posts": list(latest.values()),
            "snapshots": snapshots,
            "truncated": truncated,
        }

"""Analytics persistence and reporting regression tests."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from src.analytics import _result
from src.db import AnalyticsSnapshot, Platform, PostQueue, QueueStatus, SocialAccount, get_session, utcnow


def _published_post(account: SocialAccount) -> PostQueue:
    with get_session() as session:
        post = PostQueue(
            account_id=account.id, platform=account.platform.value,
            caption="Published test post", scheduled_for_utc=utcnow(),
            status=QueueStatus.PUBLISHED, platform_post_id="provider-post-123",
            published_at=utcnow(),
        )
        session.add(post)
        session.flush()
        session.expunge(post)
        return post


def test_analytics_snapshots_are_append_only(seeded_accounts):
    account = seeded_accounts[Platform.X]
    post = _published_post(account)
    for value in (4, 9):
        with get_session() as session:
            session.add(AnalyticsSnapshot(
                post_queue_id=post.id, account_id=account.id, platform="x",
                captured_at=utcnow(), status="available",
                metrics={"likes": value}, available_metrics=["likes"],
            ))
    with get_session() as session:
        rows = session.query(AnalyticsSnapshot).filter_by(post_queue_id=post.id).all()
        assert len(rows) == 2
        assert {row.metrics["likes"] for row in rows} == {4, 9}


def test_metric_normalizer_never_fills_missing_values():
    result = _result(Platform.LINKEDIN, {"likes": 12, "views": None, "clicks": "unknown"})
    assert result["metrics"] == {"likes": 12}
    assert result["available_metrics"] == ["likes"]


def test_linkedin_is_explicitly_unavailable_not_fabricated():
    result = _result(Platform.LINKEDIN, {}, status="unavailable", reason="No verified entitlement.")
    assert result["status"] == "unavailable"
    assert result["metrics"] == {}
    assert result["reason"]


def test_report_returns_historical_snapshots(seeded_accounts):
    account = seeded_accounts[Platform.X]
    post = _published_post(account)
    with get_session() as session:
        session.add_all([
            AnalyticsSnapshot(
                post_queue_id=post.id, account_id=account.id, platform="x",
                captured_at=datetime.now(UTC) - timedelta(days=1), status="available",
                metrics={"likes": 2}, available_metrics=["likes"],
            ),
            AnalyticsSnapshot(
                post_queue_id=post.id, account_id=account.id, platform="x",
                captured_at=datetime.now(UTC), status="available",
                metrics={"likes": 5}, available_metrics=["likes"],
            ),
        ])

    class FakeMCP:
        def tool(self):
            return lambda fn: setattr(self, fn.__name__, fn) or fn

    from src.analytics_tools import register_analytics_tools
    fake_mcp = FakeMCP()
    register_analytics_tools(fake_mcp)
    report = fake_mcp.get_analytics_report(account_id=str(account.id), platform="x", limit=10)
    assert report["snapshot_count"] == 2
    assert len(report["posts"]) == 1
    assert report["posts"][0]["latest_metrics"]["likes"] == 5
    assert report["totals"]["likes"] == 5

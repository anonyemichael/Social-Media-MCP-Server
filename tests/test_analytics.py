"""Analytics persistence and reporting regression tests."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx

import src.analytics as analytics_module
from src.adapters.linkedin import LinkedInAdapter
from src.analytics import _request, _result, collect_post_metrics
from src.db import (
    AnalyticsSnapshot,
    Platform,
    PostQueue,
    QueueStatus,
    SocialAccount,
    get_session,
    utcnow,
)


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
    assert report["groups"][0]["metrics"]["likes"] == 5


async def test_tiktok_video_lookup_paginates_until_post_is_found(test_settings):
    seen = []

    def handler(request):
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body.get("cursor"))
        if len(seen) == 1:
            return httpx.Response(200, json={"error": {"code": "ok"}, "data": {
                "videos": [{"id": "another-video", "view_count": 1}],
                "has_more": True, "cursor": 123,
            }})
        return httpx.Response(200, json={"error": {"code": "ok"}, "data": {
            "videos": [{"id": "target-video", "view_count": 99, "like_count": 8,
                        "comment_count": 3, "share_count": 2}],
            "has_more": False, "cursor": 456,
        }})

    result = await collect_post_metrics(
        Platform.TIKTOK, "test-token", "target-video", None, test_settings,
        transport=httpx.MockTransport(handler),
    )
    assert result["status"] == "available"
    assert result["metrics"] == {"views": 99, "likes": 8, "comments": 3, "shares": 2}
    assert seen == [None, 123]


async def test_provider_request_retries_rate_limit(monkeypatch):
    calls = 0

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(analytics_module.asyncio, "sleep", no_sleep)

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        response = await _request(client, "GET", "https://provider.example/metrics")
    assert response.status_code == 200
    assert calls == 2


async def test_linkedin_member_analytics_maps_only_returned_counts(test_settings):
    calls = []

    def handler(request):
        query_type = request.url.params["queryType"]
        calls.append(query_type)
        return httpx.Response(200, json={"elements": [{"count": 7}]})

    result = await collect_post_metrics(
        Platform.LINKEDIN,
        "test-token",
        "urn:li:share:123456",
        None,
        test_settings.model_copy(update={"linkedin_analytics_enabled": True}),
        transport=httpx.MockTransport(handler),
    )
    assert result["status"] == "available"
    assert result["metrics"]["impressions"] == 7
    assert result["metrics"]["clicks"] == 7
    assert result["metrics"]["profile_views"] == 7
    assert len(calls) == 11


def test_linkedin_analytics_scope_is_opt_in(test_settings):
    adapter = LinkedInAdapter(test_settings)
    url = adapter.build_auth_url("state", "challenge", "https://example.com/callback")
    assert "r_member_postAnalytics" not in parse_qs(urlparse(url).query)["scope"][0]

    enabled = LinkedInAdapter(test_settings.model_copy(update={"linkedin_analytics_enabled": True}))
    enabled_url = enabled.build_auth_url("state", "challenge", "https://example.com/callback")
    assert "r_member_postAnalytics" in parse_qs(urlparse(enabled_url).query)["scope"][0]

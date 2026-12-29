"""Tests for the expanded MCP read and reporting tools."""

from __future__ import annotations

from datetime import timedelta

from src.db import PostQueue, QueueStatus, get_session, utcnow
from src.mcp_server import get_queued_post, list_post_history, list_staged_media


def test_list_staged_media_paginates_without_exposing_storage_keys(sample_image):
    first = list_staged_media(limit=1, offset=0)
    assert first["ok"] is True
    assert len(first["data"]) == 1
    assert first["pagination"] == {
        "limit": 1,
        "offset": 0,
        "has_more": False,
        "next_offset": None,
    }
    assert "r2_key" not in first["data"][0]
    assert "access_token" not in str(first)


def test_list_staged_media_rejects_invalid_pagination():
    result = list_staged_media(limit=0, offset=0)
    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_argument"


def test_get_queued_post_returns_safe_not_found_envelope():
    result = get_queued_post("00000000-0000-0000-0000-000000000000")
    assert result == {
        "ok": False,
        "error": {
            "code": "invalid_argument",
            "message": "An authenticated tenant identity is required.",
        },
    }


def test_post_history_filters_and_paginates(seeded_accounts):
    account = next(iter(seeded_accounts.values()))
    with get_session() as session:
        post = PostQueue(
            account_id=account.id,
            platform=account.platform.value,
            caption="A safe history test",
            scheduled_for_utc=utcnow() + timedelta(days=1),
            status=QueueStatus.SIMULATED,
        )
        session.add(post)
        session.flush()
        post_id = str(post.id)

    page = list_post_history(status="simulated", account_id=str(account.id), limit=1)
    assert page["ok"] is True
    assert len(page["data"]) == 1
    assert page["data"][0]["queue_id"] == post_id
    assert page["data"][0]["status"] == "simulated"
    assert page["pagination"]["has_more"] is False


def test_post_history_rejects_unknown_status():
    result = list_post_history(status="not-a-status")
    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_argument"

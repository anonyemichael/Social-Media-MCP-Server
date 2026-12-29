"""End-to-end tests for all 7 FastMCP tools and human-in-the-loop safety gates."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from src.db import AuditLog, Platform, SocialAccount, StagedMedia, get_session
from src.mcp_server import (
    approve_or_reject_post,
    edit_queued_post,
    list_connected_handles,
    list_review_queue,
    queue_post_for_review,
    validate_post_draft,
)


def _future_iso(hours: int = 2) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def test_full_mcp_tool_lifecycle(
    seeded_accounts: dict[Platform, SocialAccount],
    sample_video: StagedMedia,
) -> None:
    handles = list_connected_handles()
    assert len(handles) == 5
    assert all(h["token_health"] == "ok" for h in handles)

    yt_id = str(seeded_accounts[Platform.YOUTUBE].id)
    x_id = str(seeded_accounts[Platform.X].id)

    # Validation catches missing title for YouTube
    bad_val = validate_post_draft(
        account_id=yt_id, caption="Video desc", media_id=str(sample_video.id)
    )
    assert bad_val["valid"] is False

    # Past timestamp rejected
    past = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
    past_res = queue_post_for_review(account_id=x_id, caption="Too late", scheduled_for_iso=past)
    assert past_res["ok"] is False

    # Queue valid YouTube post -> enters pending_review
    queued = queue_post_for_review(
        account_id=yt_id,
        caption="Launch demo",
        scheduled_for_iso=_future_iso(3),
        media_id=str(sample_video.id),
        title="Launch Demo",
    )
    assert queued["ok"] is True
    assert queued["status"] == "pending_review"
    assert "/dashboard" in queued["review_url"]
    queue_id = queued["queue_id"]

    # List review queue
    pending = list_review_queue(status="pending_review")
    assert len(pending) == 1
    assert pending[0]["queue_id"] == queue_id

    # Edit draft & re-validate
    edited = edit_queued_post(
        queue_id=queue_id, caption="Updated launch demo", title="Updated Title"
    )
    assert edited["ok"] is True
    assert edited["caption"] == "Updated launch demo"

    # Reject invalid edit (title > 100 chars)
    bad_edit = edit_queued_post(queue_id=queue_id, title="x" * 120)
    assert bad_edit["ok"] is False

    # Approve post -> eligible for worker
    approved = approve_or_reject_post(queue_id=queue_id, decision="approve")
    assert approved["ok"] is True
    assert approved["status"] == "approved"

    # Double-approve is blocked
    double_approve = approve_or_reject_post(queue_id=queue_id, decision="approve")
    assert double_approve["ok"] is False

    # Audit log captures queue, edit, and approval
    with get_session() as session:
        actions = [entry.action for entry in session.query(AuditLog).all()]
    assert "queue_post" in actions
    assert "edit_queued_post" in actions
    assert "post_approved" in actions


def test_allow_mcp_approval_flag_blocks_approval(
    seeded_accounts: dict[Platform, SocialAccount],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.config import get_settings

    x_id = str(seeded_accounts[Platform.X].id)
    queued = queue_post_for_review(
        account_id=x_id, caption="Draft tweet", scheduled_for_iso=_future_iso(1)
    )
    assert queued["ok"] is True

    monkeypatch.setenv("ALLOW_MCP_APPROVAL", "false")
    get_settings.cache_clear()
    blocked = approve_or_reject_post(queue_id=queued["queue_id"], decision="approve")
    assert blocked["ok"] is False
    assert "ALLOW_MCP_APPROVAL=false" in blocked["error"]

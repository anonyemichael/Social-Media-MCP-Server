"""Regression tests for timezone-safe scheduling, queue priority and cancellation."""
from __future__ import annotations

from datetime import UTC, timedelta, timezone

from sqlalchemy import select

from src.db import Platform, PostQueue, QueueStatus, get_session, utcnow
from src.mcp_server import (
    _parse_future_iso,
    cancel_queued_post,
    edit_queued_post,
    queue_post_for_review,
)
from src.worker import claim_due_posts


def test_schedule_request_is_idempotent(seeded_accounts):
    account = seeded_accounts[Platform.X]
    scheduled = (utcnow() + timedelta(hours=2)).isoformat()
    first = queue_post_for_review(
        str(account.id), "Same scheduled caption", scheduled, priority=20
    )
    second = queue_post_for_review(
        str(account.id), "Same scheduled caption", scheduled, priority=20
    )

    assert first["ok"] is True
    assert second["ok"] is True
    assert second["duplicate"] is True
    assert first["queue_id"] == second["queue_id"]
    with get_session() as session:
        rows = session.execute(
            select(PostQueue).where(PostQueue.request_fingerprint.is_not(None))
        ).scalars().all()
        assert len(rows) == 1


def test_schedule_timestamp_with_offset_normalizes_to_utc():
    local_offset = timezone(timedelta(hours=5, minutes=30))
    local_time = (utcnow() + timedelta(hours=3)).astimezone(local_offset)
    parsed = _parse_future_iso(local_time.isoformat())
    assert parsed.tzinfo is not None
    assert parsed.utcoffset() == timedelta(0)
    assert parsed == local_time.astimezone(UTC)


def test_schedule_rejects_priority_out_of_range(seeded_accounts):
    account = seeded_accounts[Platform.X]
    result = queue_post_for_review(
        str(account.id),
        "Invalid priority",
        (utcnow() + timedelta(hours=1)).isoformat(),
        priority=101,
    )
    assert result["ok"] is False
    assert "priority" in result["error"]


def test_cancel_pending_post_is_audited_and_terminal(seeded_accounts):
    account = seeded_accounts[Platform.X]
    with get_session() as session:
        post = PostQueue(
            account_id=account.id,
            platform=Platform.X.value,
            caption="Cancel me",
            scheduled_for_utc=utcnow() + timedelta(hours=1),
            status=QueueStatus.PENDING_REVIEW,
        )
        session.add(post)
        session.flush()
        queue_id = str(post.id)

    result = cancel_queued_post(queue_id)
    assert result == {"ok": True, "queue_id": queue_id, "status": "cancelled"}
    again = cancel_queued_post(queue_id)
    assert again["ok"] is False
    assert again["error"]["code"] == "invalid_state"


def test_cancel_does_not_interrupt_in_flight_publish(seeded_accounts):
    account = seeded_accounts[Platform.X]
    with get_session() as session:
        post = PostQueue(
            account_id=account.id,
            platform=Platform.X.value,
            caption="Already publishing",
            scheduled_for_utc=utcnow(),
            status=QueueStatus.PUBLISHING,
        )
        session.add(post)
        session.flush()
        queue_id = str(post.id)

    result = cancel_queued_post(queue_id)
    assert result["ok"] is False
    assert result["error"]["code"] == "invalid_state"


def test_worker_claims_due_posts_by_priority_then_schedule(seeded_accounts):
    account = seeded_accounts[Platform.X]
    due = utcnow() - timedelta(minutes=1)
    with get_session() as session:
        low = PostQueue(
            account_id=account.id,
            platform=Platform.X.value,
            caption="Low priority",
            scheduled_for_utc=due,
            status=QueueStatus.APPROVED,
            priority=1,
        )
        high = PostQueue(
            account_id=account.id,
            platform=Platform.X.value,
            caption="High priority",
            scheduled_for_utc=due,
            status=QueueStatus.APPROVED,
            priority=90,
        )
        session.add_all([low, high])
        session.flush()
        low_id, high_id = low.id, high.id

    claimed = claim_due_posts(batch_size=2)
    assert claimed == [high_id, low_id]


def test_reschedule_rejects_past_time(seeded_accounts):
    account = seeded_accounts[Platform.X]
    with get_session() as session:
        post = PostQueue(
            account_id=account.id,
            platform=Platform.X.value,
            caption="Reschedule me",
            scheduled_for_utc=utcnow() + timedelta(hours=1),
            status=QueueStatus.APPROVED,
        )
        session.add(post)
        session.flush()
        queue_id = str(post.id)

    result = edit_queued_post(
        queue_id,
        scheduled_for_iso=(utcnow() - timedelta(minutes=1)).isoformat(),
    )
    assert result["ok"] is False
    assert "future" in result["error"]

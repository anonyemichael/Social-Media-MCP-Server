"""Regression tests for durable publishing attempt records and crash recovery."""
from __future__ import annotations

from datetime import timedelta

import pytest

from src.db import Platform, PostQueue, PublishAttempt, QueueStatus, get_session, utcnow
from src.worker import recover_stale_publishing
from tests.test_worker import _insert_post


def test_stale_recovery_marks_started_attempt_ambiguous(
    test_settings, seeded_accounts
) -> None:
    post = _insert_post(
        seeded_accounts[Platform.X],
        status=QueueStatus.PUBLISHING,
        updated_delta=timedelta(minutes=-60),
    )
    with get_session() as session:
        session.add(PublishAttempt(
            queue_id=post.id,
            attempt_number=1,
            idempotency_key="a" * 64,
            state="started",
        ))

    assert recover_stale_publishing(test_settings) == 1
    with get_session() as session:
        attempt = session.query(PublishAttempt).filter_by(queue_id=post.id).one()
        saved = session.get(PostQueue, post.id)
        assert attempt.state == "ambiguous"
        assert attempt.finished_at is not None
        assert saved is not None
        assert saved.status == QueueStatus.RECONCILIATION_REQUIRED


def test_attempt_history_allows_retry_only_after_prior_attempt_is_terminal(
    test_settings, seeded_accounts
) -> None:
    post = _insert_post(seeded_accounts[Platform.X], status=QueueStatus.PUBLISHING)
    with get_session() as session:
        session.add(PublishAttempt(
            queue_id=post.id, attempt_number=1,
            idempotency_key="b" * 64, state="retryable",
            started_at=utcnow(), finished_at=utcnow(),
        ))
        session.flush()
        session.add(PublishAttempt(
            queue_id=post.id, attempt_number=2,
            idempotency_key="b" * 64, state="started",
            started_at=utcnow(),
        ))
    with get_session() as session:
        attempts = session.query(PublishAttempt).filter_by(queue_id=post.id).order_by(
            PublishAttempt.attempt_number
        ).all()
        assert [item.state for item in attempts] == ["retryable", "started"]
        assert attempts[0].idempotency_key == attempts[1].idempotency_key

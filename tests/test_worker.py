"""Tests for background worker: claiming, DRY_RUN, retries, rate cap, and stale recovery."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
import respx

from src.config import Settings
from src.db import (
    Platform,
    PostQueue,
    PublishAttempt,
    QueueStatus,
    SocialAccount,
    ensure_utc,
    get_session,
    utcnow,
)
from src.security import TokenCipher
from src.worker import (
    _has_account_rate_capacity,
    backoff_seconds,
    recover_stale_publishing,
    run_tick,
)
from tests.conftest import FakeStorage


def _insert_post(
    account: SocialAccount,
    status: QueueStatus = QueueStatus.APPROVED,
    scheduled_delta: timedelta = timedelta(seconds=-5),
    caption: str = "Automated post",
    retry_count: int = 0,
    updated_delta: timedelta = timedelta(seconds=0),
) -> PostQueue:
    now = utcnow()
    with get_session() as session:
        post = PostQueue(
            account_id=account.id,
            platform=account.platform.value,
            caption=caption,
            scheduled_for_utc=now + scheduled_delta,
            status=status,
            retry_count=retry_count,
            updated_at=now + updated_delta,
        )
        session.add(post)
        session.flush()
        return post


@pytest.mark.asyncio
async def test_worker_dry_run_publishes_only_due_approved_posts(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    fake_storage: FakeStorage,
    cipher: TokenCipher,
) -> None:
    x_acct = seeded_accounts[Platform.X]
    due = _insert_post(x_acct, status=QueueStatus.APPROVED, scheduled_delta=timedelta(seconds=-10))
    pending = _insert_post(
        x_acct, status=QueueStatus.PENDING_REVIEW, scheduled_delta=timedelta(seconds=-10)
    )
    future = _insert_post(
        x_acct, status=QueueStatus.APPROVED, scheduled_delta=timedelta(hours=2)
    )

    processed = await run_tick(test_settings, fake_storage, cipher=cipher)
    assert processed == 1

    with get_session() as session:
        db_due = session.get(PostQueue, due.id)
        db_pending = session.get(PostQueue, pending.id)
        db_future = session.get(PostQueue, future.id)
        assert db_due is not None and db_due.status == QueueStatus.SIMULATED
        assert db_due.platform_post_id is not None
        assert db_due.platform_post_id.startswith("dryrun_x_")
        assert db_due.published_url is None
        assert db_due.published_at is None
        assert db_pending is not None and db_pending.status == QueueStatus.PENDING_REVIEW
        assert db_future is not None and db_future.status == QueueStatus.APPROVED


@pytest.mark.asyncio
async def test_worker_transient_retry_and_permanent_failure(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    fake_storage: FakeStorage,
    cipher: TokenCipher,
) -> None:
    live_settings = test_settings.model_copy(update={"dry_run": False, "max_retries": 2})
    x_acct = seeded_accounts[Platform.X]

    # 429 -> schedules retry with backoff
    retry_post = _insert_post(x_acct, status=QueueStatus.APPROVED)
    with respx.mock:
        respx.post("https://api.x.com/2/tweets").mock(
            return_value=httpx.Response(429, text="rate limited")
        )
        await run_tick(live_settings, fake_storage, cipher=cipher)

    with get_session() as session:
        db_retry = session.get(PostQueue, retry_post.id)
        assert db_retry is not None
        assert db_retry.status == QueueStatus.APPROVED
        assert db_retry.retry_count == 1
        attempt = session.query(PublishAttempt).filter_by(queue_id=retry_post.id).one()
        assert attempt.state == "retryable"
        sched = ensure_utc(db_retry.scheduled_for_utc)
        assert sched is not None and sched > utcnow()

    # 403 -> immediately failed without retrying
    perm_post = _insert_post(x_acct, status=QueueStatus.APPROVED)
    with respx.mock:
        respx.post("https://api.x.com/2/tweets").mock(
            return_value=httpx.Response(403, text="forbidden")
        )
        await run_tick(live_settings, fake_storage, cipher=cipher)

    with get_session() as session:
        db_perm = session.get(PostQueue, perm_post.id)
        assert db_perm is not None
        assert db_perm.status == QueueStatus.FAILED
        attempt = session.query(PublishAttempt).filter_by(queue_id=perm_post.id).one()
        assert attempt.state == "permanent_failure"
        assert "403" in (db_perm.error_message or "")


@pytest.mark.asyncio
async def test_worker_rate_cap_defers_and_stale_recovery(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    fake_storage: FakeStorage,
    cipher: TokenCipher,
) -> None:
    capped_settings = test_settings.model_copy(update={"max_posts_per_hour": 1})
    x_acct = seeded_accounts[Platform.X]

    # Already 1 published post in the past hour
    with get_session() as session:
        session.add(
            PostQueue(
                account_id=x_acct.id,
                platform="x",
                caption="Already sent",
                scheduled_for_utc=utcnow() - timedelta(minutes=20),
                status=QueueStatus.PUBLISHED,
                published_at=utcnow() - timedelta(minutes=10),
            )
        )

    deferred = _insert_post(x_acct, status=QueueStatus.APPROVED)
    await run_tick(capped_settings, fake_storage, cipher=cipher)
    with get_session() as session:
        db_def = session.get(PostQueue, deferred.id)
        assert db_def is not None
        assert db_def.status == QueueStatus.APPROVED
        assert db_def.retry_count == 0
        assert "hourly safety cap" in (db_def.error_message or "")

    # Stale publishing lock recovery
    stale = _insert_post(
        x_acct,
        status=QueueStatus.PUBLISHING,
        updated_delta=timedelta(minutes=-60),
    )
    recovered = recover_stale_publishing(test_settings)
    assert recovered == 1
    with get_session() as session:
        db_stale = session.get(PostQueue, stale.id)
        assert db_stale is not None
        assert db_stale.status == QueueStatus.RECONCILIATION_REQUIRED
        assert db_stale.retry_count == 0
        assert "outcome is unknown" in (db_stale.error_message or "")


def test_backoff_is_capped_jittered_and_honors_retry_after() -> None:
    assert backoff_seconds(1, jitter=False) == 30
    assert backoff_seconds(3, jitter=False) == 480
    assert backoff_seconds(10, jitter=False) == 3600
    assert backoff_seconds(1, retry_after_seconds=90, jitter=False) == 90
    assert backoff_seconds(1, retry_after_seconds=90) >= 90
    assert backoff_seconds(1, retry_after_seconds=9000, jitter=False) == 3600
    assert 24 <= backoff_seconds(1) <= 36


@pytest.mark.asyncio
async def test_worker_retries_network_timeouts(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    fake_storage: FakeStorage,
    cipher: TokenCipher,
) -> None:
    live_settings = test_settings.model_copy(update={"dry_run": False, "max_retries": 2})
    post = _insert_post(seeded_accounts[Platform.X], status=QueueStatus.APPROVED)
    with respx.mock:
        respx.post("https://api.x.com/2/tweets").mock(side_effect=httpx.ConnectTimeout("timeout"))
        await run_tick(live_settings, fake_storage, cipher=cipher)

    with get_session() as session:
        saved = session.get(PostQueue, post.id)
        assert saved is not None
        assert saved.status == QueueStatus.APPROVED
        assert saved.retry_count == 1
        assert "retry scheduled" in (saved.error_message or "")


def test_hourly_rate_slots_include_in_flight_posts(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
) -> None:
    account = seeded_accounts[Platform.X]
    first = _insert_post(
        account,
        status=QueueStatus.PUBLISHING,
        updated_delta=timedelta(seconds=-2),
    )
    second = _insert_post(
        account,
        status=QueueStatus.PUBLISHING,
        updated_delta=timedelta(seconds=-1),
    )

    assert _has_account_rate_capacity(first.id, account.id, max_posts_per_hour=1)
    assert not _has_account_rate_capacity(second.id, account.id, max_posts_per_hour=1)


@pytest.mark.asyncio
async def test_worker_reconciles_read_timeout_after_request_may_have_reached_platform(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    fake_storage: FakeStorage,
    cipher: TokenCipher,
) -> None:
    live_settings = test_settings.model_copy(update={"dry_run": False, "max_retries": 2})
    post = _insert_post(seeded_accounts[Platform.X], status=QueueStatus.APPROVED)
    with respx.mock:
        respx.post("https://api.x.com/2/tweets").mock(side_effect=httpx.ReadTimeout("read timeout"))
        await run_tick(live_settings, fake_storage, cipher=cipher)

    with get_session() as session:
        saved = session.get(PostQueue, post.id)
        assert saved is not None
        assert saved.status == QueueStatus.RECONCILIATION_REQUIRED
        attempt = session.query(PublishAttempt).filter_by(queue_id=post.id).one()
        assert attempt.state == "ambiguous"
        assert saved.retry_count == 0
        assert "may have accepted" in (saved.error_message or "")


@pytest.mark.asyncio
async def test_rejected_refresh_token_deactivates_account_until_reconnected(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    fake_storage: FakeStorage,
    cipher: TokenCipher,
) -> None:
    live_settings = test_settings.model_copy(update={"dry_run": False})
    account = seeded_accounts[Platform.X]
    post = _insert_post(account, status=QueueStatus.APPROVED)
    with get_session() as session:
        saved_account = session.get(SocialAccount, account.id)
        assert saved_account is not None
        saved_account.token_expires_at = utcnow() - timedelta(minutes=1)

    with respx.mock:
        respx.post("https://api.x.com/2/oauth2/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        await run_tick(live_settings, fake_storage, cipher=cipher)

    with get_session() as session:
        saved_post = session.get(PostQueue, post.id)
        saved_account = session.get(SocialAccount, account.id)
        assert saved_post is not None and saved_post.status == QueueStatus.FAILED
        assert saved_account is not None and saved_account.is_active is False
        assert "reconnect" in (saved_post.error_message or "").lower()



def test_claim_is_single_use_for_one_due_job(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
) -> None:
    from src.worker import claim_due_posts

    post = _insert_post(seeded_accounts[Platform.X], status=QueueStatus.APPROVED)
    first = claim_due_posts()
    second = claim_due_posts()
    assert post.id in first
    assert post.id not in second



@pytest.mark.asyncio
async def test_active_persistent_attempt_suppresses_duplicate_worker_invocation(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    fake_storage: FakeStorage,
    cipher: TokenCipher,
) -> None:
    from src.worker import process_claimed_post

    post = _insert_post(seeded_accounts[Platform.X], status=QueueStatus.PUBLISHING)
    with get_session() as session:
        session.add(PublishAttempt(
            queue_id=post.id,
            attempt_number=1,
            idempotency_key="e" * 64,
            state="started",
        ))

    status = await process_claimed_post(
        post.id, test_settings, fake_storage, cipher=cipher
    )
    assert status == QueueStatus.PUBLISHING
    with get_session() as session:
        attempts = session.query(PublishAttempt).filter_by(queue_id=post.id).all()
        assert len(attempts) == 1
        assert attempts[0].state == "started"


@pytest.mark.asyncio
async def test_ambiguous_provider_server_error_is_not_automatically_retried(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    fake_storage: FakeStorage,
    cipher: TokenCipher,
) -> None:
    live_settings = test_settings.model_copy(update={"dry_run": False, "max_retries": 2})
    post = _insert_post(seeded_accounts[Platform.X], status=QueueStatus.APPROVED)
    with respx.mock:
        respx.post("https://api.x.com/2/tweets").mock(
            return_value=httpx.Response(500, text="upstream error")
        )
        await run_tick(live_settings, fake_storage, cipher=cipher)

    with get_session() as session:
        saved = session.get(PostQueue, post.id)
        attempt = session.query(PublishAttempt).filter_by(queue_id=post.id).one()
        assert saved is not None
        assert saved.status == QueueStatus.RECONCILIATION_REQUIRED
        assert saved.retry_count == 0
        assert attempt.state == "ambiguous"

"""Background worker: claims approved posts, refreshes tokens, caps rate, and publishes."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import random
import signal
import socket
import uuid
from datetime import timedelta

import httpx
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import selectinload

from src.adapters import get_adapter
from src.adapters.base import (
    PermanentPublishError,
    PublishOutcomeUnknown,
    TokenRefreshError,
    TransientPublishError,
    ensure_fresh_token,
)
from src.config import Settings, get_settings
from src.db import (
    AuditActor,
    PostQueue,
    PublishAttempt,
    QueueStatus,
    SocialAccount,
    WorkerHeartbeat,
    get_session,
    log_audit,
    utcnow,
)
from src.observability import configure_logging, job_id_var
from src.security import TokenCipher
from src.storage import S3R2Storage, StorageBackend

logger = logging.getLogger("social_mcp.worker")
_WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"


def record_worker_heartbeat(
    processed_count: int = 0,
    last_error: str | None = None,
    *,
    starting: bool = False,
) -> None:
    """Persist a worker heartbeat without recording exception messages or secrets."""
    now = utcnow()
    with get_session() as session:
        heartbeat = session.get(WorkerHeartbeat, _WORKER_ID)
        if heartbeat is None:
            heartbeat = WorkerHeartbeat(
                worker_id=_WORKER_ID,
                started_at=now,
                last_seen_at=now,
                processed_count=max(0, processed_count),
                last_error=last_error,
            )
            session.add(heartbeat)
        else:
            heartbeat.last_seen_at = now
            if not starting:
                heartbeat.processed_count += max(0, processed_count)
            if last_error is not None:
                heartbeat.last_error = last_error
            elif processed_count > 0:
                heartbeat.last_error = None



def backoff_seconds(
    retry_count: int,
    retry_after_seconds: int | None = None,
    *,
    jitter: bool = True,
) -> int:
    """Return capped exponential backoff with jitter and provider Retry-After support."""
    delay = min(3600, 30 * (4 ** max(0, retry_count - 1)))
    if jitter:
        delay = int(delay * random.uniform(0.8, 1.2))
    if retry_after_seconds is not None:
        delay = max(delay, min(3600, retry_after_seconds))
    return max(1, min(3600, delay))


def recover_stale_publishing(settings: Settings) -> int:
    """Move stale publishing jobs to manual reconciliation without blind retries."""
    cutoff = utcnow() - timedelta(minutes=settings.publishing_stale_minutes)
    recovered = 0
    with get_session() as session:
        stale_stmt = select(PostQueue).where(
            PostQueue.status == QueueStatus.PUBLISHING,
            PostQueue.updated_at <= cutoff,
        )
        if session.get_bind().dialect.name == "postgresql":
            # Hold the row lock through the status transition and audit write.
            stale_stmt = stale_stmt.with_for_update(skip_locked=True)
        stale_posts = session.execute(stale_stmt).scalars().all()
        for post in stale_posts:
            # Persist uncertainty for the exact provider submission that may have
            # reached the platform before the worker crashed.
            attempts = session.execute(
                select(PublishAttempt).where(
                    PublishAttempt.queue_id == post.id,
                    PublishAttempt.state == "started",
                )
            ).scalars().all()
            for attempt in attempts:
                attempt.state = "ambiguous"
                attempt.finished_at = utcnow()
                attempt.error_type = "WorkerCrashOrStaleLease"
                attempt.error_message = "Worker stopped before the provider outcome was recorded."
            # A platform may have accepted the post before the worker crashed.
            # Never blindly republish an ambiguous outcome: require reconciliation.
            post.status = QueueStatus.RECONCILIATION_REQUIRED
            post.error_message = (
                "Publishing outcome is unknown. Check the destination platform before retrying."
            )
            action = "stale_publish_requires_reconciliation"
            log_audit(
                session,
                AuditActor.WORKER,
                action,
                queue_id=post.id,
                details={
                    "retry_count": post.retry_count,
                    "stale_after_minutes": settings.publishing_stale_minutes,
                },
            )
            recovered += 1
    return recovered


def claim_due_posts(batch_size: int = 1) -> list[uuid.UUID]:
    """Atomically claim due approved posts by transitioning to 'publishing' and committing.

    Uses FOR UPDATE SKIP LOCKED on PostgreSQL so multiple worker replicas never double-publish.
    Never holds database locks across external network uploads/polling.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    now = utcnow()
    claimed_ids: list[uuid.UUID] = []
    with get_session() as session:
        dialect = session.get_bind().dialect.name
        stmt = (
            select(PostQueue)
            .where(
                PostQueue.status == QueueStatus.APPROVED,
                PostQueue.scheduled_for_utc <= now,
            )
            .order_by(
                PostQueue.priority.desc(),
                PostQueue.scheduled_for_utc.asc(),
                PostQueue.created_at.asc(),
                PostQueue.id.asc(),
            )
            .limit(batch_size)
        )
        if dialect == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)

        candidates = session.execute(stmt).scalars().all()
        for post in candidates:
            if dialect == "postgresql":
                post.status = QueueStatus.PUBLISHING
                post.updated_at = now
                claimed_ids.append(post.id)
            else:
                # Guarded atomic update fallback for SQLite unit tests
                res = session.execute(
                    update(PostQueue)
                    .where(
                        PostQueue.id == post.id,
                        PostQueue.status == QueueStatus.APPROVED,
                    )
                    .values(status=QueueStatus.PUBLISHING, updated_at=now)
                )
                if res.rowcount == 1:
                    claimed_ids.append(post.id)
    return claimed_ids


def _has_account_rate_capacity(
    post_id: uuid.UUID,
    account_id: uuid.UUID,
    max_posts_per_hour: int,
) -> bool:
    """Reserve an hourly slot in deterministic claim order across worker replicas."""
    window_start = utcnow() - timedelta(hours=1)
    with get_session() as session:
        account_stmt = select(SocialAccount).where(SocialAccount.id == account_id)
        if session.get_bind().dialect.name == "postgresql":
            account_stmt = account_stmt.with_for_update()
        account = session.execute(account_stmt).scalar_one_or_none()
        if account is None or not account.is_active:
            return False

        current = session.get(PostQueue, post_id)
        if current is None or current.status != QueueStatus.PUBLISHING:
            return False

        published_count = session.execute(
            select(func.count(PostQueue.id)).where(
                PostQueue.account_id == account_id,
                PostQueue.status == QueueStatus.PUBLISHED,
                PostQueue.published_at >= window_start,
            )
        ).scalar_one()
        reserved_count = session.execute(
            select(func.count(PostQueue.id)).where(
                PostQueue.account_id == account_id,
                PostQueue.status.in_(
                    {QueueStatus.PUBLISHING, QueueStatus.RECONCILIATION_REQUIRED}
                ),
                PostQueue.updated_at >= window_start,
                or_(
                    PostQueue.updated_at < current.updated_at,
                    and_(
                        PostQueue.updated_at == current.updated_at,
                        PostQueue.id <= current.id,
                    ),
                ),
            )
        ).scalar_one()
        return int(published_count) + int(reserved_count) <= max_posts_per_hour


async def _process_claimed_post(
    post_id: uuid.UUID,
    settings: Settings,
    storage: StorageBackend,
    cipher: TokenCipher | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> QueueStatus:
    """Process a single post already claimed in 'publishing' status."""
    with get_session() as session:
        post = session.get(
            PostQueue,
            post_id,
            options=[selectinload(PostQueue.account), selectinload(PostQueue.media)],
        )
        if not post:
            return QueueStatus.FAILED
        account: SocialAccount | None = post.account
        media = post.media
        if not account or not account.is_active:
            post.status = QueueStatus.FAILED
            post.error_message = "Associated social account is missing or inactive."
            log_audit(session, AuditActor.WORKER, "publish_failed", queue_id=post.id)
            return QueueStatus.FAILED
        account_id = account.id
        platform = account.platform

    # Reserve an hourly publishing slot; include in-flight claims to prevent
    # concurrent workers from exceeding the per-account safety cap.
    if not _has_account_rate_capacity(post_id, account_id, settings.max_posts_per_hour):
        with get_session() as session:
            post = session.get(PostQueue, post_id)
            if post:
                post.status = QueueStatus.APPROVED
                post.scheduled_for_utc = utcnow() + timedelta(minutes=5)
                post.error_message = (
                    f"Deferred: account reached hourly safety cap "
                    f"({settings.max_posts_per_hour}/hr)."
                )
                log_audit(
                    session,
                    AuditActor.WORKER,
                    "rate_cap_deferred",
                    queue_id=post.id,
                    details={"max_posts_per_hour": settings.max_posts_per_hour},
                )
        return QueueStatus.APPROVED

    # Persist an attempt before any provider-side publish operation. A stable key
    # correlates retries of the same immutable queue payload, but is not advertised
    # as provider-enforced idempotency (the supported APIs differ).
    with get_session() as session:
        claim_stmt = select(PostQueue).where(PostQueue.id == post_id)
        if session.get_bind().dialect.name == "postgresql":
            claim_stmt = claim_stmt.with_for_update()
        db_post = session.execute(claim_stmt).scalar_one_or_none()
        if db_post is None or db_post.status != QueueStatus.PUBLISHING:
            return db_post.status if db_post is not None else QueueStatus.FAILED
        active = session.execute(
            select(PublishAttempt).where(
                PublishAttempt.queue_id == post_id,
                PublishAttempt.state == "started",
            )
        ).scalars().first()
        if active is not None:
            # A second invocation must not submit while a prior attempt is in flight.
            return QueueStatus.PUBLISHING
        payload_fingerprint = hashlib.sha256(
            "\\0".join(
                [str(db_post.account_id), db_post.platform, db_post.title or "",
                 db_post.caption, str(db_post.media_id or "")]
            ).encode("utf-8")
        ).hexdigest()
        stable_key = hashlib.sha256(
            f"social-publish:{db_post.id}:{payload_fingerprint}".encode()
        ).hexdigest()
        previous_number = session.execute(
            select(func.max(PublishAttempt.attempt_number)).where(
                PublishAttempt.queue_id == post_id
            )
        ).scalar_one()
        attempt = PublishAttempt(
            queue_id=post_id,
            attempt_number=(previous_number or 0) + 1,
            idempotency_key=stable_key,
            state="started",
        )
        session.add(attempt)
        session.flush()
        attempt_id = attempt.id

    adapter = get_adapter(platform, settings, transport=transport)
    token_cipher = cipher or TokenCipher(settings.fernet_key)

    try:
        # Phase A: short DB transaction to load state and refresh token if expiring soon.
        # Close the DB session BEFORE performing multi-minute network uploads/polling.
        with get_session() as session:
            post = session.get(
                PostQueue,
                post_id,
                options=[selectinload(PostQueue.account), selectinload(PostQueue.media)],
            )
            assert post is not None
            account = post.account
            media = post.media
            if settings.dry_run:
                access_token = "dry-run-token"
            else:
                access_token = await ensure_fresh_token(
                    session=session,
                    account=account,
                    cipher=token_cipher,
                    adapter=adapter,
                    dry_run=settings.dry_run,
                )
            session.expunge(post)
            session.expunge(account)
            if media is not None:
                session.expunge(media)

        # Phase B: network upload/polling with no DB connection held open.
        result = await adapter.publish_or_dry_run(
            access_token=access_token,
            account=account,
            post=post,
            media=media,
            storage=storage,
        )

        # Phase C: short DB transaction to record publication outcome.
        with get_session() as session:
            db_post = session.get(PostQueue, post_id)
            attempt = session.get(PublishAttempt, attempt_id)
            if db_post and attempt and db_post.status in {
                QueueStatus.PUBLISHING,
                QueueStatus.RECONCILIATION_REQUIRED,
            }:
                if settings.dry_run:
                    db_post.status = QueueStatus.SIMULATED
                    db_post.platform_post_id = result.platform_post_id
                    db_post.published_url = None
                    db_post.published_at = None
                    action = "post_simulated"
                else:
                    db_post.status = QueueStatus.PUBLISHED
                    db_post.platform_post_id = result.platform_post_id
                    db_post.published_url = result.published_url
                    db_post.published_at = utcnow()
                    action = "post_published"
                db_post.error_message = None
                attempt.state = "simulated" if settings.dry_run else "published"
                attempt.finished_at = utcnow()
                attempt.platform_post_id = result.platform_post_id
                attempt.published_url = result.published_url if not settings.dry_run else None
                log_audit(
                    session,
                    AuditActor.WORKER,
                    action,
                    queue_id=db_post.id,
                    details={
                        "platform": db_post.platform,
                        "platform_post_id": result.platform_post_id,
                        "published_url": result.published_url if not settings.dry_run else None,
                        "dry_run": settings.dry_run,
                    },
                )
        return QueueStatus.SIMULATED if settings.dry_run else QueueStatus.PUBLISHED

    except (
        PublishOutcomeUnknown,
        httpx.ReadTimeout,
        httpx.WriteTimeout,
        httpx.ReadError,
        httpx.WriteError,
        httpx.RemoteProtocolError,
        httpx.CloseError,
        httpx.ProxyError,
    ) as exc:
        with get_session() as session:
            post = session.get(PostQueue, post_id)
            if not post:
                return QueueStatus.FAILED
            if post.status != QueueStatus.PUBLISHING:
                return post.status
            post.status = QueueStatus.RECONCILIATION_REQUIRED
            attempt = session.get(PublishAttempt, attempt_id)
            if attempt:
                attempt.state = "ambiguous"
                attempt.finished_at = utcnow()
                attempt.error_type = type(exc).__name__
                attempt.error_message = "Provider outcome could not be confirmed."
            post.error_message = (
                "The platform may have accepted this post, but the worker could not "
                "confirm the result. "
                "Check the destination platform before retrying."
            )
            log_audit(
                session,
                AuditActor.WORKER,
                "publish_outcome_requires_reconciliation",
                queue_id=post.id,
                details={"error_type": type(exc).__name__},
            )
        return QueueStatus.RECONCILIATION_REQUIRED

    except (
        TransientPublishError,
        httpx.ConnectTimeout,
        httpx.ConnectError,
        httpx.PoolTimeout,
    ) as exc:
        with get_session() as session:
            post = session.get(PostQueue, post_id)
            if not post:
                return QueueStatus.FAILED
            if post.status != QueueStatus.PUBLISHING:
                return post.status
            attempt = session.get(PublishAttempt, attempt_id)
            status_code = getattr(exc, "status_code", None)
            if status_code == 408 or (status_code is not None and status_code >= 500):
                post.status = QueueStatus.RECONCILIATION_REQUIRED
                post.error_message = (
                    "Provider server response was ambiguous; reconcile before retrying."
                )
                if attempt:
                    attempt.state = "ambiguous"
                    attempt.finished_at = utcnow()
                    attempt.error_type = type(exc).__name__
                    attempt.error_message = "Provider returned an ambiguous server response."
                log_audit(
                    session, AuditActor.WORKER, "publish_outcome_requires_reconciliation",
                    queue_id=post.id,
                    details={"error_type": type(exc).__name__, "status_code": status_code},
                )
                return QueueStatus.RECONCILIATION_REQUIRED
            if attempt:
                attempt.state = "retryable"
                attempt.finished_at = utcnow()
                attempt.error_type = type(exc).__name__
                attempt.error_message = "Provider rejected or connection failed before acceptance."
            post.retry_count += 1
            if post.retry_count <= settings.max_retries:
                retry_after = getattr(exc, "retry_after_seconds", None)
                delay = backoff_seconds(post.retry_count, retry_after_seconds=retry_after)
                post.status = QueueStatus.APPROVED
                post.scheduled_for_utc = utcnow() + timedelta(seconds=delay)
                post.error_message = (
                    f"Transient error (retry {post.retry_count}/{settings.max_retries}); "
                    f"retry scheduled in {delay}s."
                )
                log_audit(
                    session,
                    AuditActor.WORKER,
                    "publish_retry_scheduled",
                    queue_id=post.id,
                    details={
                        "retry_count": post.retry_count,
                        "delay_seconds": delay,
                        "error_type": type(exc).__name__,
                    },
                )
                return QueueStatus.APPROVED
            post.status = QueueStatus.FAILED
            post.error_message = f"Exceeded max retries ({settings.max_retries})."
            log_audit(
                session,
                AuditActor.WORKER,
                "publish_failed",
                queue_id=post.id,
                details={"error_type": type(exc).__name__, "retry_count": post.retry_count},
            )
            return QueueStatus.FAILED

    except (PermanentPublishError, TokenRefreshError) as exc:
        with get_session() as session:
            post = session.get(PostQueue, post_id)
            if post and post.status == QueueStatus.PUBLISHING:
                post.status = QueueStatus.FAILED
                post.error_message = str(exc)
                attempt = session.get(PublishAttempt, attempt_id)
                if attempt:
                    attempt.state = "permanent_failure"
                    attempt.finished_at = utcnow()
                    attempt.error_type = type(exc).__name__
                    attempt.error_message = str(exc)[:1000]
                if isinstance(exc, TokenRefreshError) and post.account is not None:
                    post.account.is_active = False
                    log_audit(
                        session,
                        AuditActor.WORKER,
                        "social_account_requires_reauthorization",
                        queue_id=post.id,
                        details={"platform": post.account.platform.value},
                    )
                log_audit(
                    session,
                    AuditActor.WORKER,
                    "publish_failed",
                    queue_id=post.id,
                    details={"error_type": type(exc).__name__},
                )
        return QueueStatus.FAILED

    except Exception as exc:
        logger.error(
            "Unexpected error publishing post %s (%s)", post_id, type(exc).__name__
        )
        with get_session() as session:
            post = session.get(PostQueue, post_id)
            if post and post.status == QueueStatus.PUBLISHING:
                # An unexpected exception may occur after the provider accepted the
                # request. Never convert that uncertainty into an automatic retry.
                post.status = QueueStatus.RECONCILIATION_REQUIRED
                post.error_message = (
                    f"Unexpected worker error ({type(exc).__name__}); reconcile the provider "
                    "before any retry."
                )
                attempt = session.get(PublishAttempt, attempt_id)
                if attempt:
                    attempt.state = "ambiguous"
                    attempt.finished_at = utcnow()
                    attempt.error_type = type(exc).__name__
                    attempt.error_message = "Unexpected exception during provider submission."
                log_audit(
                    session,
                    AuditActor.WORKER,
                    "publish_outcome_requires_reconciliation",
                    queue_id=post.id,
                    details={"error_type": type(exc).__name__},
                )
        return QueueStatus.RECONCILIATION_REQUIRED


async def process_claimed_post(
    post_id: uuid.UUID,
    settings: Settings,
    storage: StorageBackend,
    cipher: TokenCipher | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> QueueStatus:
    """Process a claimed post while attaching its ID to all emitted log records."""
    token = job_id_var.set(str(post_id))
    try:
        return await _process_claimed_post(
            post_id=post_id,
            settings=settings,
            storage=storage,
            cipher=cipher,
            transport=transport,
        )
    finally:
        job_id_var.reset(token)


async def run_tick(
    settings: Settings,
    storage: StorageBackend,
    cipher: TokenCipher | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    """Execute one polling cycle: recover stale locks, claim due posts, process each."""
    recover_stale_publishing(settings)
    claimed = claim_due_posts(batch_size=settings.worker_concurrency)
    if not claimed:
        return 0
    await asyncio.gather(
        *(
            process_claimed_post(
                post_id=post_id,
                settings=settings,
                storage=storage,
                cipher=cipher,
                transport=transport,
            )
            for post_id in claimed
        )
    )
    return len(claimed)


async def run_worker_loop() -> None:
    """Main long-running worker loop with graceful signal handling."""
    settings = get_settings()
    configure_logging(settings.log_level)
    storage = S3R2Storage(settings)
    cipher = TokenCipher(settings.fernet_key) if settings.fernet_key else None
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            # Windows event loops don't support add_signal_handler
            signal.signal(sig, lambda *_: stop_event.set())

    record_worker_heartbeat(starting=True)
    logger.info(
        "Worker started (poll=%ss, dry_run=%s, max_posts_per_hour=%s)",
        settings.worker_poll_seconds,
        settings.dry_run,
        settings.max_posts_per_hour,
    )
    while not stop_event.is_set():
        try:
            processed = await run_tick(settings=settings, storage=storage, cipher=cipher)
            record_worker_heartbeat(processed_count=processed)
            if processed:
                logger.info("Processed %d queued post(s).", processed)
                continue
        except Exception as exc:
            record_worker_heartbeat(last_error=type(exc).__name__)
            logger.exception("Error during worker poll tick.")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=settings.worker_poll_seconds)
        except TimeoutError:
            continue

    record_worker_heartbeat()
    logger.info("Worker shut down cleanly.")


if __name__ == "__main__":
    asyncio.run(run_worker_loop())

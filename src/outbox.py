"""Transactional outbox, Cloudflare Queues producer/consumer, and Cron scheduler."""

from __future__ import annotations

import hashlib
import inspect
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.config import Settings
from src.db import (
    AuditActor,
    OutboxStatus,
    PostQueue,
    PublishOutbox,
    QueueStatus,
    WorkerHeartbeat,
    ensure_utc,
    get_session,
    log_audit,
    utcnow,
)
from src.observability import job_id_var
from src.security import TokenCipher
from src.storage import StorageBackend
from src.worker import process_claimed_post, recover_stale_publishing

logger = logging.getLogger("social_mcp.outbox")

MAX_QUEUE_DISPATCH_ATTEMPTS = 5
MAX_QUEUE_RETRY_DELAY_SECONDS = 3600
CRON_WORKER_ID = "cloudflare-cron"


class QueueProducerLike(Protocol):
    """Protocol satisfied by Cloudflare Python Workers Queue producer bindings."""

    def send(self, body: Any, options: Any = None) -> Any: ...


@dataclass(frozen=True)
class QueueConsumeOutcome:
    action: Literal["ack", "retry"]
    reason: str
    delay_seconds: int | None = None
    post_status: str | None = None
    outbox_id: str | None = None
    queue_id: str | None = None


def compute_outbox_idempotency_key(post: PostQueue) -> str:
    """Derive a deterministic idempotency key for one logical scheduled revision."""
    sched = ensure_utc(post.scheduled_for_utc)
    raw = "\x00".join(
        [
            "outbox",
            str(post.id),
            str(post.account_id),
            post.platform,
            post.title or "",
            post.caption,
            str(post.media_id or ""),
            sched.isoformat() if sched else "",
            str(post.retry_count),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def cancel_pending_outbox_for_post(
    session: Session,
    queue_id: uuid.UUID,
    *,
    reason: str = "post_modified_or_cancelled",
) -> int:
    """Invalidate pending/enqueued outbox rows when a post is cancelled, rejected, or edited."""
    now = utcnow()
    result = session.execute(
        update(PublishOutbox)
        .where(
            PublishOutbox.queue_id == queue_id,
            PublishOutbox.status.in_([OutboxStatus.PENDING, OutboxStatus.ENQUEUED]),
        )
        .values(
            status=OutboxStatus.CANCELLED,
            last_error=reason[:500],
            processed_at=now,
            updated_at=now,
        )
    )
    return int(result.rowcount or 0)


def enqueue_due_posts_to_outbox(
    session: Session,
    *,
    now: datetime | None = None,
    batch_size: int = 20,
) -> list[PublishOutbox]:
    """Create transactional outbox rows for due APPROVED posts in UTC priority order.

    Must be called inside an open DB transaction. Dispatch to Cloudflare Queues happens
    only AFTER that transaction commits.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be at least 1")
    current_utc = ensure_utc(now) or utcnow()

    stmt = (
        select(PostQueue)
        .where(
            PostQueue.status == QueueStatus.APPROVED,
            PostQueue.scheduled_for_utc <= current_utc,
        )
        .order_by(
            PostQueue.priority.desc(),
            PostQueue.scheduled_for_utc.asc(),
            PostQueue.created_at.asc(),
            PostQueue.id.asc(),
        )
        .limit(batch_size)
    )
    if session.get_bind().dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)

    due_posts = session.execute(stmt).scalars().all()
    created: list[PublishOutbox] = []

    for post in due_posts:
        idem_key = compute_outbox_idempotency_key(post)
        existing = session.execute(
            select(PublishOutbox).where(PublishOutbox.idempotency_key == idem_key)
        ).scalar_one_or_none()
        if existing is not None:
            continue

        sched = ensure_utc(post.scheduled_for_utc)
        outbox_id = uuid.uuid4()
        payload = {
            "outbox_id": str(outbox_id),
            "queue_id": str(post.id),
            "idempotency_key": idem_key,
            "platform": post.platform,
            "priority": post.priority,
            "scheduled_for_utc": sched.isoformat() if sched else current_utc.isoformat(),
            "retry_count": post.retry_count,
            "enqueued_from": "cron_outbox",
        }
        entry = PublishOutbox(
            id=outbox_id,
            queue_id=post.id,
            idempotency_key=idem_key,
            event_type="publish_post",
            payload=payload,
            status=OutboxStatus.PENDING,
            available_at=current_utc,
        )
        try:
            with session.begin_nested():
                session.add(entry)
                session.flush()
        except IntegrityError:
            continue

        log_audit(
            session,
            AuditActor.CRON,
            "outbox_entry_created",
            queue_id=post.id,
            details={"outbox_id": str(entry.id), "priority": post.priority},
        )
        created.append(entry)

    return created


async def dispatch_pending_outbox(
    producer: QueueProducerLike,
    *,
    now: datetime | None = None,
    batch_size: int = 20,
) -> tuple[int, int]:
    """Send committed pending outbox entries to Cloudflare Queues.

    Returns (dispatched_count, failed_count). Failed sends remain PENDING with backoff.
    """
    current_utc = ensure_utc(now) or utcnow()
    dispatched = 0
    failed = 0

    with get_session() as session:
        stmt = (
            select(PublishOutbox)
            .where(
                PublishOutbox.status == OutboxStatus.PENDING,
                PublishOutbox.available_at <= current_utc,
            )
            .order_by(PublishOutbox.available_at.asc(), PublishOutbox.created_at.asc())
            .limit(batch_size)
        )
        if session.get_bind().dialect.name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)
        rows = session.execute(stmt).scalars().all()
        items = [(row.id, dict(row.payload), row.queue_id, row.attempts) for row in rows]

    for outbox_id, payload, queue_id, prev_attempts in items:
        try:
            send_result = await _maybe_await(producer.send(payload))
            message_id = None
            if isinstance(send_result, dict):
                raw_id = send_result.get("messageId") or send_result.get("id")
                message_id = str(raw_id)[:128] if raw_id else None
            elif hasattr(send_result, "id"):
                message_id = str(send_result.id)[:128]

            with get_session() as session:
                entry = session.get(PublishOutbox, outbox_id)
                if entry is not None and entry.status == OutboxStatus.PENDING:
                    entry.status = OutboxStatus.ENQUEUED
                    entry.enqueued_at = utcnow()
                    entry.attempts = prev_attempts + 1
                    entry.queue_message_id = message_id
                    entry.last_error = None
                    log_audit(
                        session,
                        AuditActor.QUEUE,
                        "outbox_dispatched",
                        queue_id=queue_id,
                        details={"outbox_id": str(outbox_id)},
                    )
            dispatched += 1
        except Exception as exc:
            failed += 1
            attempts = prev_attempts + 1
            backoff_sec = min(900, 15 * (2 ** min(attempts, 6)))
            with get_session() as session:
                entry = session.get(PublishOutbox, outbox_id)
                if entry is not None and entry.status == OutboxStatus.PENDING:
                    entry.attempts = attempts
                    entry.last_error = type(exc).__name__
                    if attempts >= MAX_QUEUE_DISPATCH_ATTEMPTS:
                        entry.status = OutboxStatus.DEAD_LETTER
                        entry.processed_at = utcnow()
                        log_audit(
                            session,
                            AuditActor.QUEUE,
                            "outbox_dispatch_dead_letter",
                            queue_id=queue_id,
                            details={
                                "outbox_id": str(outbox_id),
                                "attempts": attempts,
                                "error_type": type(exc).__name__,
                            },
                        )
                    else:
                        entry.available_at = utcnow() + timedelta(seconds=backoff_sec)
            logger.warning(
                "Outbox dispatch failed outbox_id=%s error=%s",
                outbox_id,
                type(exc).__name__,
            )

    return dispatched, failed


async def consume_publish_message(
    message_body: dict[str, Any],
    settings: Settings,
    storage: StorageBackend,
    *,
    cipher: TokenCipher | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now: datetime | None = None,
) -> QueueConsumeOutcome:
    """Idempotent Cloudflare Queue consumer backed by PostgreSQL state checks.

    Duplicate deliveries, stale schedules, and cancelled/rejected posts are ACKed safely
    without invoking any provider publish API.
    """
    current_utc = ensure_utc(now) or utcnow()
    if not isinstance(message_body, dict):
        return QueueConsumeOutcome(action="ack", reason="invalid_message_body")

    try:
        outbox_id = uuid.UUID(str(message_body["outbox_id"]))
        queue_id = uuid.UUID(str(message_body["queue_id"]))
    except (KeyError, ValueError, TypeError):
        return QueueConsumeOutcome(action="ack", reason="invalid_message_identifiers")

    msg_idem_key = str(message_body.get("idempotency_key", "")).strip()
    msg_scheduled = _parse_iso_utc(message_body.get("scheduled_for_utc"))

    token = job_id_var.set(str(queue_id))
    try:
        with get_session() as session:
            outbox_stmt = select(PublishOutbox).where(PublishOutbox.id == outbox_id)
            post_stmt = select(PostQueue).where(PostQueue.id == queue_id)
            if session.get_bind().dialect.name == "postgresql":
                outbox_stmt = outbox_stmt.with_for_update()
                post_stmt = post_stmt.with_for_update()

            outbox = session.execute(outbox_stmt).scalar_one_or_none()
            post = session.execute(post_stmt).scalar_one_or_none()

            if outbox is None:
                return QueueConsumeOutcome(
                    action="ack",
                    reason="outbox_not_found",
                    outbox_id=str(outbox_id),
                    queue_id=str(queue_id),
                )
            if outbox.queue_id != queue_id:
                outbox.status = OutboxStatus.DEAD_LETTER
                outbox.last_error = "queue_id_mismatch"
                outbox.processed_at = current_utc
                return QueueConsumeOutcome(
                    action="ack",
                    reason="queue_id_mismatch",
                    outbox_id=str(outbox_id),
                    queue_id=str(queue_id),
                )
            if msg_idem_key and outbox.idempotency_key != msg_idem_key:
                outbox.status = OutboxStatus.CANCELLED
                outbox.last_error = "idempotency_key_mismatch"
                outbox.processed_at = current_utc
                return QueueConsumeOutcome(
                    action="ack",
                    reason="idempotency_key_mismatch",
                    outbox_id=str(outbox_id),
                    queue_id=str(queue_id),
                )
            if outbox.status in {
                OutboxStatus.COMPLETED,
                OutboxStatus.CANCELLED,
                OutboxStatus.DEAD_LETTER,
            }:
                return QueueConsumeOutcome(
                    action="ack",
                    reason="duplicate_delivery_ignored",
                    outbox_id=str(outbox_id),
                    queue_id=str(queue_id),
                    post_status=post.status.value if post else None,
                )
            if outbox.status == OutboxStatus.PROCESSING:
                return QueueConsumeOutcome(
                    action="ack",
                    reason="already_processing",
                    outbox_id=str(outbox_id),
                    queue_id=str(queue_id),
                    post_status=post.status.value if post else None,
                )
            if post is None:
                outbox.status = OutboxStatus.CANCELLED
                outbox.last_error = "post_deleted"
                outbox.processed_at = current_utc
                return QueueConsumeOutcome(
                    action="ack",
                    reason="post_deleted",
                    outbox_id=str(outbox_id),
                    queue_id=str(queue_id),
                )

            if post.status in {QueueStatus.PUBLISHED, QueueStatus.SIMULATED}:
                outbox.status = OutboxStatus.COMPLETED
                outbox.processed_at = current_utc
                return QueueConsumeOutcome(
                    action="ack",
                    reason="already_published",
                    post_status=post.status.value,
                    outbox_id=str(outbox_id),
                    queue_id=str(queue_id),
                )

            if post.status != QueueStatus.APPROVED:
                outbox.status = OutboxStatus.CANCELLED
                outbox.last_error = f"post_status_{post.status.value}"
                outbox.processed_at = current_utc
                return QueueConsumeOutcome(
                    action="ack",
                    reason=f"skipped_status_{post.status.value}",
                    post_status=post.status.value,
                    outbox_id=str(outbox_id),
                    queue_id=str(queue_id),
                )

            post_scheduled = ensure_utc(post.scheduled_for_utc)
            if post_scheduled is not None:
                if msg_scheduled is not None and post_scheduled != msg_scheduled:
                    outbox.status = OutboxStatus.CANCELLED
                    outbox.last_error = "post_rescheduled"
                    outbox.processed_at = current_utc
                    return QueueConsumeOutcome(
                        action="ack",
                        reason="stale_rescheduled_message",
                        post_status=post.status.value,
                        outbox_id=str(outbox_id),
                        queue_id=str(queue_id),
                    )
                if post_scheduled > current_utc:
                    outbox.status = OutboxStatus.CANCELLED
                    outbox.last_error = "post_not_due_yet"
                    outbox.processed_at = current_utc
                    return QueueConsumeOutcome(
                        action="ack",
                        reason="not_due_yet",
                        post_status=post.status.value,
                        outbox_id=str(outbox_id),
                        queue_id=str(queue_id),
                    )

            # Atomically claim the post before releasing the DB session.
            post.status = QueueStatus.PUBLISHING
            post.updated_at = current_utc
            outbox.status = OutboxStatus.PROCESSING
            outbox.attempts += 1
            outbox.updated_at = current_utc

        result_status = await process_claimed_post(
            post_id=queue_id,
            settings=settings,
            storage=storage,
            cipher=cipher,
            transport=transport,
        )

        with get_session() as session:
            outbox = session.get(PublishOutbox, outbox_id)
            post = session.get(PostQueue, queue_id)
            finished_at = utcnow()
            if outbox is not None:
                if result_status in {QueueStatus.PUBLISHED, QueueStatus.SIMULATED}:
                    outbox.status = OutboxStatus.COMPLETED
                    outbox.processed_at = finished_at
                    outbox.last_error = None
                    return QueueConsumeOutcome(
                        action="ack",
                        reason=f"post_{result_status.value}",
                        post_status=result_status.value,
                        outbox_id=str(outbox_id),
                        queue_id=str(queue_id),
                    )
                if result_status == QueueStatus.RECONCILIATION_REQUIRED:
                    outbox.status = OutboxStatus.DEAD_LETTER
                    outbox.processed_at = finished_at
                    outbox.last_error = "reconciliation_required"
                    return QueueConsumeOutcome(
                        action="ack",
                        reason="reconciliation_required_no_blind_retry",
                        post_status=result_status.value,
                        outbox_id=str(outbox_id),
                        queue_id=str(queue_id),
                    )
                if result_status == QueueStatus.FAILED:
                    outbox.status = OutboxStatus.DEAD_LETTER
                    outbox.processed_at = finished_at
                    outbox.last_error = "terminal_publish_failure"
                    return QueueConsumeOutcome(
                        action="ack",
                        reason="terminal_failure",
                        post_status=result_status.value,
                        outbox_id=str(outbox_id),
                        queue_id=str(queue_id),
                    )
                if result_status == QueueStatus.APPROVED:
                    # Retryable error or rate cap deferral: mark current outbox row cancelled/done
                    # so the next cron tick creates a fresh outbox row for the updated schedule
                    # without burning Cloudflare Queue retry operations while waiting.
                    next_run = ensure_utc(post.scheduled_for_utc) if post else finished_at
                    delay = max(
                        1,
                        min(
                            MAX_QUEUE_RETRY_DELAY_SECONDS,
                            int(((next_run or finished_at) - finished_at).total_seconds()),
                        ),
                    )
                    outbox.status = OutboxStatus.CANCELLED
                    outbox.processed_at = finished_at
                    outbox.last_error = "deferred_for_scheduled_retry"
                    return QueueConsumeOutcome(
                        action="ack",
                        reason="deferred_to_schedule",
                        delay_seconds=delay,
                        post_status=result_status.value,
                        outbox_id=str(outbox_id),
                        queue_id=str(queue_id),
                    )

        return QueueConsumeOutcome(
            action="ack",
            reason=f"finished_{result_status.value}",
            post_status=result_status.value,
            outbox_id=str(outbox_id),
            queue_id=str(queue_id),
        )
    finally:
        job_id_var.reset(token)


def handle_dlq_message(message_body: Any, *, reason: str = "queue_max_retries_exceeded") -> bool:
    """Persist dead-letter metadata and audit entry for operator review."""
    if not isinstance(message_body, dict):
        return False
    try:
        outbox_id = uuid.UUID(str(message_body["outbox_id"]))
        queue_id = uuid.UUID(str(message_body["queue_id"]))
    except (KeyError, ValueError, TypeError):
        return False

    with get_session() as session:
        entry = session.get(PublishOutbox, outbox_id)
        if entry is not None:
            entry.status = OutboxStatus.DEAD_LETTER
            entry.last_error = reason[:500]
            entry.processed_at = utcnow()
        log_audit(
            session,
            AuditActor.QUEUE,
            "outbox_dead_letter_received",
            queue_id=queue_id,
            details={"outbox_id": str(outbox_id), "reason": reason[:200]},
        )
    return True


def _record_cron_heartbeat(processed_count: int = 0, last_error: str | None = None) -> None:
    now = utcnow()
    with get_session() as session:
        hb = session.get(WorkerHeartbeat, CRON_WORKER_ID)
        if hb is None:
            hb = WorkerHeartbeat(
                worker_id=CRON_WORKER_ID,
                started_at=now,
                last_seen_at=now,
                processed_count=max(0, processed_count),
                last_error=last_error,
            )
            session.add(hb)
        else:
            hb.last_seen_at = now
            hb.processed_count += max(0, processed_count)
            hb.last_error = last_error


async def run_scheduled_tick(
    settings: Settings,
    producer: QueueProducerLike | None,
    *,
    now: datetime | None = None,
    batch_size: int | None = None,
) -> dict[str, int]:
    """Execute one Cloudflare Cron Trigger cycle: recover, enqueue outbox, then dispatch."""
    current_utc = ensure_utc(now) or utcnow()
    effective_batch = batch_size or settings.worker_concurrency
    try:
        recovered = recover_stale_publishing(settings)
        with get_session() as session:
            created = enqueue_due_posts_to_outbox(
                session,
                now=current_utc,
                batch_size=effective_batch,
            )
            created_count = len(created)

        dispatched = 0
        failed = 0
        if producer is not None:
            dispatched, failed = await dispatch_pending_outbox(
                producer,
                now=current_utc,
                batch_size=effective_batch,
            )
        _record_cron_heartbeat(processed_count=dispatched)
        return {
            "recovered_stale": recovered,
            "outbox_created": created_count,
            "dispatched": dispatched,
            "dispatch_failed": failed,
        }
    except Exception as exc:
        _record_cron_heartbeat(last_error=type(exc).__name__)
        raise

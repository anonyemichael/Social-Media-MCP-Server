"""Integrated tests for Cloudflare Workers runtime, R2, outbox, queues, cron, and security."""

from __future__ import annotations

import asyncio
import importlib.util
import struct
import sys
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

import src.config as app_config
from src.adapters import get_adapter
from src.db import (
    AuditLog,
    MediaType,
    OutboxStatus,
    Platform,
    PostQueue,
    PublishAttempt,
    PublishOutbox,
    QueueStatus,
    SocialAccount,
    StagedMedia,
    WorkerHeartbeat,
    get_session,
    utcnow,
)
from src.mcp_server import (
    cancel_queued_post,
    edit_queued_post,
    set_storage_override,
    stage_media_from_url,
)
from src.media_inspect import (
    MediaInspectError,
    inspect_image_bytes,
    inspect_video_bytes_remotely,
)
from src.outbox import (
    MAX_QUEUE_DISPATCH_ATTEMPTS,
    consume_publish_message,
    dispatch_pending_outbox,
    enqueue_due_posts_to_outbox,
    handle_dlq_message,
    run_scheduled_tick,
)
from src.r2_storage import (
    NativeR2Storage,
    R2Error,
    cleanup_orphaned_media_r2,
    stage_media_from_url_r2,
    validate_r2_key,
    verify_signed_media_request,
)
from src.security import SSRFBlockedError
from src.tenant import reset_authenticated_owner_sub, set_authenticated_owner_sub
from src.web_app import create_app


class _FakeR2Object:
    def __init__(self, key: str, data: bytes, content_type: str, custom: dict[str, str]):
        self.key = key
        self._data = data
        self.size = len(data)
        self.etag = f"etag-{len(data)}"
        self.httpMetadata = {"contentType": content_type}
        self.customMetadata = dict(custom)

    async def arrayBuffer(self) -> bytes:
        return self._data


class FakeR2Bucket:
    """Async in-memory fake matching Cloudflare Python Workers R2 binding methods."""

    def __init__(self) -> None:
        self.store: dict[str, _FakeR2Object] = {}

    async def put(self, key: str, value: bytes, options: dict[str, Any] | None = None) -> None:
        opts = options or {}
        http_meta = opts.get("httpMetadata", {})
        custom_meta = opts.get("customMetadata", {})
        content_type = str(http_meta.get("contentType") or "application/octet-stream")
        self.store[key] = _FakeR2Object(key, bytes(value), content_type, custom_meta)

    async def get(self, key: str) -> _FakeR2Object | None:
        return self.store.get(key)

    async def head(self, key: str) -> _FakeR2Object | None:
        return self.store.get(key)

    async def delete(self, key: str) -> None:
        self.store.pop(key, None)

    async def list(self, options: dict[str, Any] | None = None) -> SimpleNamespace:
        opts = options or {}
        prefix = str(opts.get("prefix", ""))
        limit = int(opts.get("limit", 1000))
        objs = [v for k, v in sorted(self.store.items()) if k.startswith(prefix)]
        return SimpleNamespace(objects=objs[:limit], truncated=len(objs) > limit, cursor=None)


class FakeQueueProducer:
    def __init__(self, fail_times: int = 0) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail_times = fail_times

    async def send(self, body: dict[str, Any], options: Any = None) -> dict[str, str]:
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("Queue transiently unavailable")
        self.sent.append(body)
        return {"id": f"msg-{len(self.sent)}"}


def _make_png(width: int = 64, height: int = 48) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def _make_gif(width: int = 32, height: int = 16) -> bytes:
    return b"GIF89a" + struct.pack("<HH", width, height) + b"\x00\x00\x00;"


def _make_jpeg(width: int = 120, height: int = 80) -> bytes:
    sof0 = b"\xff\xc0" + struct.pack(">HBHH", 17, 8, height, width) + (b"\x00" * 12)
    return b"\xff\xd8\xff\xe0\x00\x04ok" + sof0 + b"\xff\xd9"


def _make_webp_vp8x(width: int = 200, height: int = 100) -> bytes:
    payload = (
        b"\x00\x00\x00\x00"
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    return b"RIFF" + struct.pack("<I", 4 + 8 + len(payload)) + b"WEBP" + b"VP8X" + struct.pack(
        "<I", len(payload)
    ) + payload


def _insert_post(
    account: SocialAccount,
    *,
    status: QueueStatus = QueueStatus.APPROVED,
    priority: int = 0,
    scheduled_delta: timedelta = timedelta(minutes=-1),
    media: StagedMedia | None = None,
    caption: str = "Cloudflare integration post",
    title: str | None = "CF Title",
) -> PostQueue:
    with get_session() as session:
        post = PostQueue(
            account_id=account.id,
            platform=account.platform.value,
            title=title,
            caption=caption,
            media_id=media.id if media else None,
            scheduled_for_utc=utcnow() + scheduled_delta,
            status=status,
            priority=priority,
        )
        session.add(post)
        session.flush()
        return post


def _login_admin(client: TestClient, token: str = "test-admin-secret-token") -> str:
    login_page = client.get("/login")
    assert login_page.status_code == 200
    csrf = client.cookies.get("social_mcp_login_csrf", "")
    resp = client.post(
        "/login",
        data={"admin_token": token, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    dash = client.get("/dashboard")
    assert dash.status_code == 200
    marker = 'name="csrf_token" value="'
    return dash.text.split(marker, 1)[1].split('"', 1)[0]


# --- 1. Pure-Python media inspector tests ---


def test_pure_python_image_inspector_formats() -> None:
    png = inspect_image_bytes(_make_png(640, 480), "image/png")
    assert (png.mime_type, png.width, png.height) == ("image/png", 640, 480)

    gif = inspect_image_bytes(_make_gif(128, 64), "image/gif")
    assert (gif.mime_type, gif.width, gif.height) == ("image/gif", 128, 64)

    jpg = inspect_image_bytes(_make_jpeg(800, 600), "image/jpg")
    assert (jpg.mime_type, jpg.width, jpg.height) == ("image/jpeg", 800, 600)

    webp = inspect_image_bytes(_make_webp_vp8x(1080, 1080), "image/webp")
    assert (webp.mime_type, webp.width, webp.height) == ("image/webp", 1080, 1080)


def test_pure_python_image_inspector_rejects_bad_inputs() -> None:
    with pytest.raises(MediaInspectError, match="does not match"):
        inspect_image_bytes(_make_png(10, 10), "image/jpeg")
    with pytest.raises(MediaInspectError, match="Unsupported"):
        inspect_image_bytes(b"not-an-image", "image/png")
    with pytest.raises(MediaInspectError, match="maximum allowed limits"):
        inspect_image_bytes(_make_png(20_000, 20_000), "image/png")


@pytest.mark.asyncio
async def test_video_inspection_fails_closed_without_verifier() -> None:
    with pytest.raises(MediaInspectError, match="MEDIA_VERIFIER_URL"):
        await inspect_video_bytes_remotely(b"fake-video", "video/mp4", verifier_url="")


@pytest.mark.asyncio
async def test_video_inspection_with_verifier_service() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer secret-tok"
        return httpx.Response(
            200,
            json={
                "mime_type": "video/mp4",
                "width": 1080,
                "height": 1920,
                "duration_seconds": 15.5,
            },
        )

    meta = await inspect_video_bytes_remotely(
        b"fake-mp4-bytes",
        "video/mp4",
        verifier_url="https://verifier.example.com/inspect",
        verifier_token="secret-tok",
        transport=httpx.MockTransport(handler),
    )
    assert meta.media_type == MediaType.VIDEO
    assert (meta.mime_type, meta.width, meta.height, meta.duration_seconds) == (
        "video/mp4",
        1080,
        1920,
        15.5,
    )


# --- 2. Native R2 storage, signing, security, and tenant isolation ---


@pytest.mark.parametrize(
    "bad_key",
    ["", "/leading/slash.png", "../escape.png", "a/../b.png", "a\\b.png", "a\x00b.png"],
)
def test_validate_r2_key_blocks_traversal(bad_key: str) -> None:
    with pytest.raises(R2Error):
        validate_r2_key(bad_key)


@pytest.mark.asyncio
async def test_native_r2_crud_limits_and_signed_urls(test_settings) -> None:
    bucket = FakeR2Bucket()
    storage = NativeR2Storage(
        bucket,
        app_base_url="https://example.com",
        signing_secret=test_settings.session_secret,
    )
    png_bytes = _make_png(100, 100)
    url = await storage.put_bytes("staged/image/test.png", png_bytes, "image/png")
    assert url.startswith("https://example.com/media/staged/image/test.png?exp=")

    fetched, ctype = await storage.get_object_with_metadata("staged/image/test.png", max_bytes=1024)
    assert fetched == png_bytes
    assert ctype == "image/png"

    with pytest.raises(R2Error, match="exceeds maximum"):
        await storage.get_bytes("staged/image/test.png", max_bytes=4)

    keys, cursor = await storage.list_keys(prefix="staged/")
    assert keys == ["staged/image/test.png"]
    assert cursor is None

    # Verify HMAC signature and reject tampering / expiry
    query = url.split("?", 1)[1]
    params = dict(part.split("=", 1) for part in query.split("&"))
    assert verify_signed_media_request(
        "staged/image/test.png",
        int(params["exp"]),
        params["sig"],
        test_settings.session_secret,
    )
    assert not verify_signed_media_request(
        "staged/image/other.png",
        int(params["exp"]),
        params["sig"],
        test_settings.session_secret,
    )
    assert not verify_signed_media_request(
        "staged/image/test.png",
        int(time.time()) - 10,
        params["sig"],
        test_settings.session_secret,
    )

    await storage.delete_object_async("staged/image/test.png")
    assert await storage.head_object("staged/image/test.png") is None


@pytest.mark.asyncio
async def test_r2_staging_blocks_ssrf_and_isolates_tenants(test_settings) -> None:
    bucket = FakeR2Bucket()
    storage = NativeR2Storage(
        bucket,
        public_base_url="https://media.example.com",
    )
    png_bytes = _make_png(200, 200)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=png_bytes)

    transport = httpx.MockTransport(handler)
    with get_session() as session:
        with pytest.raises(SSRFBlockedError):
            await stage_media_from_url_r2(
                session,
                storage,
                test_settings,
                "tenant-a",
                "http://127.0.0.1/secret.png",
                MediaType.IMAGE,
                transport=transport,
            )

        media_a = await stage_media_from_url_r2(
            session,
            storage,
            test_settings,
            "tenant-a",
            "https://93.184.216.34/pic.png",
            MediaType.IMAGE,
            transport=transport,
        )
        media_b = await stage_media_from_url_r2(
            session,
            storage,
            test_settings,
            "tenant-b",
            "https://93.184.216.34/pic.png",
            MediaType.IMAGE,
            transport=transport,
        )
        assert media_a.id != media_b.id
        assert media_a.owner_sub == "tenant-a"
        assert media_b.owner_sub == "tenant-b"
        # Same tenant deduplicates cleanly
        media_a2 = await stage_media_from_url_r2(
            session,
            storage,
            test_settings,
            "tenant-a",
            "https://93.184.216.34/pic.png",
            MediaType.IMAGE,
            transport=transport,
        )
        assert media_a2.id == media_a.id


@pytest.mark.asyncio
async def test_r2_orphan_cleanup_only_deletes_unreferenced_old_media(
    test_settings, seeded_accounts
) -> None:
    bucket = FakeR2Bucket()
    storage = NativeR2Storage(bucket, public_base_url="https://media.example.com")
    await storage.put_bytes("staged/image/old-orphan.png", b"x", "image/png")
    await storage.put_bytes("staged/image/old-used.png", b"y", "image/png")

    old_time = utcnow() - timedelta(days=45)
    with get_session() as session:
        orphan = StagedMedia(
            r2_key="staged/image/old-orphan.png",
            public_url="https://media.example.com/staged/image/old-orphan.png",
            media_type=MediaType.IMAGE,
            mime_type="image/png",
            file_size_bytes=1,
            created_at=old_time,
        )
        used = StagedMedia(
            r2_key="staged/image/old-used.png",
            public_url="https://media.example.com/staged/image/old-used.png",
            media_type=MediaType.IMAGE,
            mime_type="image/png",
            file_size_bytes=1,
            created_at=old_time,
        )
        session.add_all([orphan, used])
        session.flush()
        session.add(
            PostQueue(
                account_id=seeded_accounts[Platform.X].id,
                platform=Platform.X.value,
                caption="Keep my media",
                media_id=used.id,
                scheduled_for_utc=utcnow() + timedelta(hours=2),
                status=QueueStatus.PENDING_REVIEW,
            )
        )
        session.flush()
        deleted = await cleanup_orphaned_media_r2(
            session, storage, older_than=utcnow() - timedelta(days=30)
        )

    assert deleted == 1
    assert await storage.head_object("staged/image/old-orphan.png") is None
    assert await storage.head_object("staged/image/old-used.png") is not None


# --- 3. Transactional outbox, Queues, Cron, Recovery, and Concurrency ---


@pytest.mark.asyncio
async def test_outbox_cron_queue_end_to_end_and_duplicate_delivery(
    test_settings, seeded_accounts
) -> None:
    bucket = FakeR2Bucket()
    storage = NativeR2Storage(bucket, public_base_url="https://media.example.com")
    producer = FakeQueueProducer()
    low = _insert_post(seeded_accounts[Platform.X], priority=1, caption="Low")
    high = _insert_post(seeded_accounts[Platform.X], priority=90, caption="High")

    summary = await run_scheduled_tick(test_settings, producer)
    assert summary["outbox_created"] == 2
    assert summary["dispatched"] == 2
    assert [msg["queue_id"] for msg in producer.sent] == [str(high.id), str(low.id)]

    # Consume first message -> simulated (DRY_RUN=true)
    first = await consume_publish_message(producer.sent[0], test_settings, storage)
    assert first.action == "ack"
    assert first.post_status == QueueStatus.SIMULATED.value

    # Duplicate delivery MUST be a strict no-op
    dup = await consume_publish_message(producer.sent[0], test_settings, storage)
    assert dup.action == "ack"
    assert dup.reason == "duplicate_delivery_ignored"

    with get_session() as session:
        attempts = session.query(PublishAttempt).filter_by(queue_id=high.id).all()
        assert len(attempts) == 1
        hb = session.get(WorkerHeartbeat, "cloudflare-cron")
        assert hb is not None and hb.processed_count >= 2


@pytest.mark.asyncio
async def test_cancel_and_reschedule_prevent_stale_queue_publish(
    test_settings, seeded_accounts
) -> None:
    bucket = FakeR2Bucket()
    storage = NativeR2Storage(bucket, public_base_url="https://media.example.com")
    producer = FakeQueueProducer()

    to_cancel = _insert_post(seeded_accounts[Platform.X], caption="Cancel before consume")
    to_move = _insert_post(seeded_accounts[Platform.X], caption="Reschedule before consume")

    await run_scheduled_tick(test_settings, producer)
    assert len(producer.sent) == 2

    # Cancel first post via MCP tool (invalidates pending/enqueued outbox row)
    cancelled = cancel_queued_post(str(to_cancel.id))
    assert cancelled["ok"] is True

    # Reschedule second post via MCP tool (invalidates pending/enqueued outbox row)
    moved = edit_queued_post(
        str(to_move.id),
        scheduled_for_iso=(utcnow() + timedelta(hours=3)).isoformat(),
    )
    assert moved["ok"] is True

    r1 = await consume_publish_message(producer.sent[0], test_settings, storage)
    r2 = await consume_publish_message(producer.sent[1], test_settings, storage)
    assert r1.action == "ack" and r1.reason == "duplicate_delivery_ignored"
    assert r2.action == "ack" and r2.reason == "duplicate_delivery_ignored"

    with get_session() as session:
        assert session.get(PostQueue, to_cancel.id).status == QueueStatus.CANCELLED
        assert session.get(PostQueue, to_move.id).status == QueueStatus.APPROVED


@pytest.mark.asyncio
async def test_dispatch_failure_backoff_and_dlq_handling(test_settings, seeded_accounts) -> None:
    post = _insert_post(seeded_accounts[Platform.X], caption="Queue outage test")
    with get_session() as session:
        entries = enqueue_due_posts_to_outbox(session)
        assert len(entries) == 1
        outbox_id = entries[0].id
        payload = dict(entries[0].payload)

    producer = FakeQueueProducer(fail_times=MAX_QUEUE_DISPATCH_ATTEMPTS + 1)
    for _ in range(MAX_QUEUE_DISPATCH_ATTEMPTS):
        with get_session() as session:
            row = session.get(PublishOutbox, outbox_id)
            row.available_at = utcnow() - timedelta(seconds=1)
        dispatched, failed = await dispatch_pending_outbox(producer)
        assert (dispatched, failed) == (0, 1)

    with get_session() as session:
        row = session.get(PublishOutbox, outbox_id)
        assert row.status == OutboxStatus.DEAD_LETTER

    # DLQ handler records audit log
    assert handle_dlq_message(payload, reason="max_retries_exceeded") is True
    with get_session() as session:
        logs = (
            session.query(AuditLog)
            .filter_by(queue_id=post.id, action="outbox_dead_letter_received")
            .all()
        )
        assert len(logs) == 1


@pytest.mark.asyncio
async def test_ambiguous_provider_error_sends_outbox_to_dead_letter_no_blind_retry(
    test_settings, seeded_accounts, cipher, monkeypatch
) -> None:
    monkeypatch.setenv("DRY_RUN", "false")
    app_config.get_settings.cache_clear()
    live_settings = app_config.get_settings()

    bucket = FakeR2Bucket()
    storage = NativeR2Storage(bucket, public_base_url="https://media.example.com")
    producer = FakeQueueProducer()
    post = _insert_post(seeded_accounts[Platform.X], caption="Ambiguous 500 test")

    await run_scheduled_tick(live_settings, producer)
    with respx.mock:
        respx.post("https://api.x.com/2/tweets").mock(return_value=httpx.Response(503))
        outcome = await consume_publish_message(
            producer.sent[0], live_settings, storage, cipher=cipher
        )

    assert outcome.action == "ack"
    assert outcome.post_status == QueueStatus.RECONCILIATION_REQUIRED.value
    with get_session() as session:
        assert session.get(PostQueue, post.id).status == QueueStatus.RECONCILIATION_REQUIRED
        outbox = session.query(PublishOutbox).filter_by(queue_id=post.id).one()
        assert outbox.status == OutboxStatus.DEAD_LETTER


@pytest.mark.asyncio
async def test_concurrent_queue_consumers_publish_once(test_settings, seeded_accounts) -> None:
    bucket = FakeR2Bucket()
    storage = NativeR2Storage(bucket, public_base_url="https://media.example.com")
    producer = FakeQueueProducer()
    post = _insert_post(seeded_accounts[Platform.X], caption="Concurrency test")
    await run_scheduled_tick(test_settings, producer)
    msg = producer.sent[0]

    outcomes = await asyncio.gather(
        consume_publish_message(msg, test_settings, storage),
        consume_publish_message(msg, test_settings, storage),
        consume_publish_message(msg, test_settings, storage),
    )
    assert all(o.action == "ack" for o in outcomes)
    with get_session() as session:
        assert session.get(PostQueue, post.id).status == QueueStatus.SIMULATED
        assert len(session.query(PublishAttempt).filter_by(queue_id=post.id).all()) == 1


@pytest.mark.asyncio
async def test_dst_boundary_schedule_uses_utc(test_settings, seeded_accounts) -> None:
    producer = FakeQueueProducer()
    # 2026-11-01 01:30 EDT (UTC-4) == 05:30 UTC
    edt = timezone(timedelta(hours=-4))
    scheduled_local = datetime(2026, 11, 1, 1, 30, tzinfo=edt)
    with get_session() as session:
        post = PostQueue(
            account_id=seeded_accounts[Platform.X].id,
            platform=Platform.X.value,
            caption="DST boundary post",
            scheduled_for_utc=scheduled_local.astimezone(UTC),
            status=QueueStatus.APPROVED,
        )
        session.add(post)
        session.flush()
        post_id = post.id

    before = await run_scheduled_tick(
        test_settings, producer, now=datetime(2026, 11, 1, 5, 29, 59, tzinfo=UTC)
    )
    assert before["outbox_created"] == 0
    after = await run_scheduled_tick(
        test_settings, producer, now=datetime(2026, 11, 1, 5, 30, 0, tzinfo=UTC)
    )
    assert after["outbox_created"] == 1
    assert producer.sent[0]["queue_id"] == str(post_id)


# --- 4. All 5 platform adapters work with NativeR2Storage (zero temp files) ---


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", list(Platform))
async def test_all_platform_adapters_work_with_native_r2_without_temp_files(
    test_settings, seeded_accounts, platform: Platform
) -> None:
    bucket = FakeR2Bucket()
    storage = NativeR2Storage(bucket, public_base_url="https://media.example.com")
    is_video = platform in {Platform.YOUTUBE, Platform.TIKTOK}
    key = f"staged/{'video' if is_video else 'image'}/test.{'mp4' if is_video else 'png'}"
    data = b"fake-video-payload" if is_video else _make_png(100, 100)
    mime = "video/mp4" if is_video else "image/png"
    url = await storage.put_bytes(key, data, mime)

    with get_session() as session:
        media = StagedMedia(
            r2_key=key,
            public_url=url,
            media_type=MediaType.VIDEO if is_video else MediaType.IMAGE,
            mime_type=mime,
            file_size_bytes=len(data),
            width=1080,
            height=1920 if is_video else 1080,
            duration_seconds=10.0 if is_video else None,
        )
        session.add(media)
        session.flush()
    post = _insert_post(seeded_accounts[platform], media=media)

    adapter = get_adapter(platform, test_settings)
    result = await adapter.publish_or_dry_run(
        "dry-run-token", seeded_accounts[platform], post, media, storage
    )
    assert result.platform_post_id.startswith(f"dryrun_{platform.value}_")


# --- 5. FastAPI + Signed R2 Media + Dashboard + Metrics + MCP ---


def test_signed_media_route_and_dashboard_outbox_metrics(
    test_settings, seeded_accounts, monkeypatch
) -> None:
    monkeypatch.setenv("EXECUTION_MODE", "cloudflare_queues")
    app_config.get_settings.cache_clear()

    bucket = FakeR2Bucket()
    storage = NativeR2Storage(
        bucket,
        app_base_url="https://example.com",
        signing_secret=test_settings.session_secret,
    )
    png = _make_png(50, 50)
    signed_url = asyncio.run(storage.put_bytes("staged/image/hello.png", png, "image/png"))
    path_and_query = signed_url.removeprefix("https://example.com")
    set_storage_override(storage)

    post = _insert_post(seeded_accounts[Platform.X], caption="Dashboard outbox test")
    with get_session() as session:
        enqueue_due_posts_to_outbox(session)

    app = create_app()
    with TestClient(app) as client:
        # Signed media route succeeds with valid signature
        ok_resp = client.get(path_and_query)
        assert ok_resp.status_code == 200
        assert ok_resp.content == png
        assert ok_resp.headers["content-type"] == "image/png"
        assert ok_resp.headers["x-content-type-options"] == "nosniff"

        # Tampered, missing, or traversal signatures denied
        assert client.get("/media/staged/image/hello.png?exp=9999999999&sig=bad").status_code == 403
        assert client.get("/media/%2e%2e/secret?exp=9999999999&sig=bad").status_code in {400, 403}
        assert client.get("/media/../secret?exp=9999999999&sig=bad").status_code in {400, 403, 404}

        # Health includes execution mode
        health = client.get("/health").json()
        assert health["execution_mode"] == "cloudflare_queues"

        # Dashboard and ops metrics reflect outbox counts
        csrf = _login_admin(client)
        dash = client.get("/dashboard?status=approved")
        assert "Cloudflare Queues" in dash.text
        assert "Outbox pending:" in dash.text

        metrics = client.get("/ops/metrics")
        assert metrics.status_code == 200
        body = metrics.json()
        assert body["execution_mode"] == "cloudflare_queues"
        assert body["outbox_by_status"]["pending"] == 1

        # Rejecting post from dashboard cancels pending outbox row
        rej = client.post(
            f"/dashboard/posts/{post.id}/reject",
            data={"csrf_token": csrf},
        )
        assert rej.status_code == 200
        with get_session() as session:
            outbox = session.query(PublishOutbox).filter_by(queue_id=post.id).one()
            assert outbox.status == OutboxStatus.CANCELLED


@pytest.mark.asyncio
async def test_mcp_stage_media_uses_native_r2_storage(test_settings) -> None:
    bucket = FakeR2Bucket()
    storage = NativeR2Storage(bucket, public_base_url="https://media.example.com")
    set_storage_override(storage)
    png = _make_png(300, 300)

    token = set_authenticated_owner_sub("owner|123")
    try:
        with respx.mock:
            respx.get("https://93.184.216.34/banner.png").mock(
                return_value=httpx.Response(200, headers={"Content-Type": "image/png"}, content=png)
            )
            res = await stage_media_from_url("https://93.184.216.34/banner.png", "image")
    finally:
        reset_authenticated_owner_sub(token)

    assert res["ok"] is True
    assert res["mime_type"] == "image/png"
    assert (res["width"], res["height"]) == (300, 300)
    assert res["public_url"].startswith("https://media.example.com/staged/image/")


# --- 6. Unified WorkerEntrypoint contract test (fetch / queue / scheduled) ---


@pytest.mark.asyncio
async def test_live_adapter_reads_native_r2_bytes_without_temp_files(
    test_settings, seeded_accounts, monkeypatch
) -> None:
    monkeypatch.setenv("DRY_RUN", "false")
    app_config.get_settings.cache_clear()
    live_settings = app_config.get_settings()

    bucket = FakeR2Bucket()
    storage = NativeR2Storage(bucket, public_base_url="https://media.example.com")
    png_bytes = _make_png(120, 120)
    url = await storage.put_bytes("staged/image/x_live.png", png_bytes, "image/png")

    with get_session() as session:
        media = StagedMedia(
            r2_key="staged/image/x_live.png",
            public_url=url,
            media_type=MediaType.IMAGE,
            mime_type="image/png",
            file_size_bytes=len(png_bytes),
            width=120,
            height=120,
        )
        session.add(media)
        session.flush()
    post = _insert_post(seeded_accounts[Platform.X], media=media, caption="Live R2 X post")

    adapter = get_adapter(Platform.X, live_settings)
    with respx.mock:
        respx.post("https://api.x.com/2/media/upload").mock(
            return_value=httpx.Response(200, json={"data": {"id": "media_123"}})
        )
        respx.post("https://api.x.com/2/tweets").mock(
            return_value=httpx.Response(201, json={"data": {"id": "tweet_999"}})
        )
        result = await adapter.publish(
            "tok", seeded_accounts[Platform.X], post, media, storage
        )
    assert result.platform_post_id == "tweet_999"


@pytest.mark.asyncio
async def test_worker_entrypoint_queue_and_scheduled_contract(
    tmp_path: Path, fernet_key: str, seeded_accounts, monkeypatch
) -> None:
    # Stub Cloudflare `workers` SDK and load `cloudflare/worker.py` in isolation.
    fake_workers = ModuleType("workers")

    class _BaseEntrypoint:
        def __init__(self, env: Any = None) -> None:
            self.env = env

    fake_asgi = SimpleNamespace(fetch=lambda app, req, env: None)
    fake_workers.WorkerEntrypoint = _BaseEntrypoint
    fake_workers.asgi = fake_asgi
    monkeypatch.setitem(sys.modules, "workers", fake_workers)
    cf_dir = str(Path(__file__).resolve().parent.parent / "cloudflare")
    monkeypatch.syspath_prepend(cf_dir)

    spec = importlib.util.spec_from_file_location(
        "cf_worker_under_test", Path(cf_dir) / "worker.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    test_cfg = app_config.get_settings()
    orig_get_settings = app_config.get_settings
    try:
        spec.loader.exec_module(mod)

        # Fail closed when HYPERDRIVE binding is missing
        bad_worker = mod.Default(env=SimpleNamespace())
        with pytest.raises(RuntimeError, match="HYPERDRIVE"):
            await bad_worker.scheduled(SimpleNamespace(cron="* * * * *"), SimpleNamespace(), None)

        # Verify queue DLQ handling routes through WorkerEntrypoint.queue()
        acked: list[str] = []
        retried: list[str] = []

        class _FakeMsg:
            def __init__(self, msg_id: str, body: dict[str, Any]) -> None:
                self.id = msg_id
                self.body = body

            def ack(self) -> None:
                acked.append(self.id)

            def retry(self, **kwargs: Any) -> None:
                retried.append(self.id)

        # Patch _build_settings_from_env for local SQLite test settings (no live PG)
        monkeypatch.setattr(mod, "_build_settings_from_env", lambda _env: test_cfg)
        app_config.set_settings_provider(None)
        app_config.get_settings = orig_get_settings

        _insert_post(seeded_accounts[Platform.X], caption="Worker entrypoint DLQ")
        with get_session() as session:
            entry = enqueue_due_posts_to_outbox(session)[0]
            payload = dict(entry.payload)
            outbox_id = entry.id

        env_obj = SimpleNamespace(
            HYPERDRIVE=SimpleNamespace(connection_string="postgres://u:p@h/db"),
            MEDIA_BUCKET=FakeR2Bucket(),
            PUBLISH_QUEUE=FakeQueueProducer(),
        )
        worker = mod.Default(env=env_obj)
        dlq_batch = SimpleNamespace(
            queue="social-media-mcp-publish-dlq",
            messages=[_FakeMsg("m-dlq", payload)],
        )
        await worker.queue(dlq_batch, env_obj, None)
        assert acked == ["m-dlq"]
        assert retried == []
        with get_session() as session:
            assert session.get(PublishOutbox, outbox_id).status == OutboxStatus.DEAD_LETTER

        # Verify normal queue message + scheduled cron trigger through Default entrypoint
        post2 = _insert_post(seeded_accounts[Platform.X], caption="Worker entrypoint cron+queue")
        await worker.scheduled(SimpleNamespace(cron="* * * * *"), env_obj, None)
        assert len(env_obj.PUBLISH_QUEUE.sent) == 1
        normal_batch = SimpleNamespace(
            queue="social-media-mcp-publish",
            messages=[_FakeMsg("m-ok", env_obj.PUBLISH_QUEUE.sent[0])],
        )
        await worker.queue(normal_batch, env_obj, None)
        assert acked == ["m-dlq", "m-ok"]
        with get_session() as session:
            assert session.get(PostQueue, post2.id).status == QueueStatus.SIMULATED
    finally:
        app_config.set_settings_provider(None)
        app_config.get_settings = orig_get_settings

"""Tests for safe media downloading, Pillow/ffprobe inspection, and staging."""

from __future__ import annotations

import gzip
import io
import json
import subprocess
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from PIL import Image

from src.db import MediaType, StagedMedia, get_session, utcnow
from src.security import SSRFBlockedError
from src.storage import (
    MediaDownloadError,
    MediaInspectionError,
    cleanup_orphaned_media,
    download_media_safely,
    inspect_media,
    stage_media_from_url,
)
from tests.conftest import FakeStorage


def _make_png_bytes(width: int = 32, height: int = 48) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=(20, 120, 220)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_stage_image_from_url_round_trip(
    test_settings: object, fake_storage: FakeStorage
) -> None:
    png_bytes = _make_png_bytes(64, 64)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "image/png", "Content-Length": str(len(png_bytes))},
            content=png_bytes,
        )

    transport = httpx.MockTransport(handler)
    with get_session() as session:
        staged = await stage_media_from_url(
            session=session,
            storage=fake_storage,
            source_url="https://93.184.216.34/pic.png",
            media_type=MediaType.IMAGE,
            max_bytes=1024 * 1024,
            resolve_dns=False,
            transport=transport,
        )
        assert staged.media_type == MediaType.IMAGE
        assert staged.mime_type == "image/png"
        assert staged.width == 64
        assert staged.height == 64
        assert staged.r2_key in fake_storage.objects


@pytest.mark.asyncio
async def test_download_blocks_ssrf_redirect_and_oversize() -> None:
    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/admin"})

    with pytest.raises(SSRFBlockedError):
        await download_media_safely(
            source_url="https://93.184.216.34/redirect",
            media_type=MediaType.IMAGE,
            max_bytes=1024,
            resolve_dns=False,
            transport=httpx.MockTransport(redirect_handler),
        )

    def big_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "image/png"},
            content=b"x" * 2048,
        )

    with pytest.raises(MediaDownloadError, match="maximum allowed size"):
        await download_media_safely(
            source_url="https://93.184.216.34/huge.png",
            media_type=MediaType.IMAGE,
            max_bytes=512,
            resolve_dns=False,
            transport=httpx.MockTransport(big_handler),
        )


def test_inspect_video_uses_ffprobe_and_handles_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"mp4data")

    monkeypatch.setattr("src.storage.shutil.which", lambda _: None)
    with pytest.raises(MediaInspectionError, match="ffprobe is not installed"):
        inspect_media(vid, MediaType.VIDEO, "video/mp4")

    monkeypatch.setattr("src.storage.shutil.which", lambda _: "/usr/bin/ffprobe")
    fake_stdout = json.dumps(
        {
            "streams": [{"codec_type": "video", "width": 1080, "height": 1920, "duration": "12.5"}],
            "format": {"duration": "12.5", "format_name": "mov,mp4,m4a,3gp,3g2,mj2"},
        }
    )
    monkeypatch.setattr(
        "src.storage.subprocess.run",
        lambda *a, **kw: subprocess.CompletedProcess(a[0], 0, stdout=fake_stdout, stderr=""),
    )
    meta = inspect_media(vid, MediaType.VIDEO, "video/mp4")
    assert meta.width == 1080
    assert meta.height == 1920
    assert meta.duration_seconds == 12.5


@pytest.mark.asyncio
async def test_duplicate_media_content_reuses_existing_object(
    fake_storage: FakeStorage,
) -> None:
    png_bytes = _make_png_bytes(64, 64)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "image/png", "Content-Length": str(len(png_bytes))},
            content=png_bytes,
        )

    transport = httpx.MockTransport(handler)
    with get_session() as session:
        first = await stage_media_from_url(
            session, fake_storage, "https://93.184.216.34/first.png",
            MediaType.IMAGE, 1024 * 1024, resolve_dns=False, transport=transport,
        )
        second = await stage_media_from_url(
            session, fake_storage, "https://93.184.216.34/second.png",
            MediaType.IMAGE, 1024 * 1024, resolve_dns=False, transport=transport,
        )
        assert first.id == second.id
        assert first.sha256 == second.sha256
        assert len(fake_storage.objects) == 1


def test_dns_pinning_rejects_mixed_public_and_private_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.media_security import resolve_public_ip

    monkeypatch.setattr(
        "src.media_security.socket.getaddrinfo",
        lambda *args, **kwargs: [
            (2, 1, 6, "", ("93.184.216.34", 443)),
            (2, 1, 6, "", ("10.0.0.8", 443)),
        ],
    )
    with pytest.raises(SSRFBlockedError, match="non-public"):
        resolve_public_ip("media.example", 443)


def test_cleanup_removes_only_unreferenced_old_media(
    sample_image: object,
    fake_storage: FakeStorage,
) -> None:
    media_id = sample_image.id
    object_key = sample_image.r2_key
    with get_session() as session:
        media = session.get(StagedMedia, media_id)
        assert media is not None
        media.created_at = utcnow() - timedelta(days=60)
        session.flush()
        deleted = cleanup_orphaned_media(
            session, fake_storage, utcnow() - timedelta(days=30)
        )
        assert deleted == 1
        assert session.get(StagedMedia, media_id) is None
    assert object_key not in fake_storage.objects


@pytest.mark.asyncio
async def test_pinned_transport_rewrites_connection_to_validated_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.media_security import PinnedDNSAsyncTransport

    transport = PinnedDNSAsyncTransport()
    captured: dict[str, httpx.Request] = {}

    async def capture(request: httpx.Request) -> httpx.Response:
        captured["request"] = request
        return httpx.Response(200)

    monkeypatch.setattr("src.media_security.resolve_public_ip", lambda host, port: "93.184.216.34")
    monkeypatch.setattr(transport._inner, "handle_async_request", capture)
    try:
        response = await transport.handle_async_request(
            httpx.Request("GET", "https://media.example.test/assets/image.png")
        )
        assert response.status_code == 200
        pinned_request = captured["request"]
        assert pinned_request.url.host == "93.184.216.34"
        assert pinned_request.headers["host"] == "media.example.test"
        assert pinned_request.extensions["sni_hostname"] == b"media.example.test"
    finally:
        await transport.aclose()


@pytest.mark.asyncio
async def test_download_rejects_compressed_http_body() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "image/png", "Content-Encoding": "gzip"},
            content=gzip.compress(b"compressed"),
        )

    with pytest.raises(MediaDownloadError, match="Compressed HTTP"):
        await download_media_safely(
            "https://93.184.216.34/file.png",
            MediaType.IMAGE,
            1024,
            resolve_dns=False,
            transport=httpx.MockTransport(handler),
        )

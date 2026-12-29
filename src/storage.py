"""Object storage (Cloudflare R2 / AWS S3), safe URL downloading, and media inspection."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import mimetypes
import os
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import urljoin, urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.config import Settings
from src.db import MediaType, PostQueue, StagedMedia
from src.media_security import PinnedDNSAsyncTransport
from src.security import SSRFBlockedError, validate_external_url


class MediaError(Exception):
    """Base error for media downloading, inspection, or storage failures."""


class MediaDownloadError(MediaError):
    """Raised when downloading media from a source URL fails or exceeds size limits."""


class MediaInspectionError(MediaError):
    """Raised when media type/dimensions/duration cannot be verified."""


@dataclass(frozen=True)
class MediaMetadata:
    media_type: MediaType
    mime_type: str
    file_size_bytes: int
    width: int | None
    height: int | None
    duration_seconds: float | None


class StorageBackend(Protocol):
    def upload_file(self, key: str, file_path: Path, content_type: str) -> str: ...
    def upload_bytes(self, key: str, data: bytes, content_type: str) -> str: ...
    def download_to_temp(self, key: str) -> Path: ...
    def get_public_or_signed_url(self, key: str, expires_in: int | None = None) -> str: ...
    def delete_object(self, key: str) -> None: ...


async def read_storage_bytes(
    storage: StorageBackend, key: str, *, max_bytes: int | None = None
) -> bytes:
    """Read object bytes from native R2, S3, or test storage without requiring temp files."""
    get_bytes = getattr(storage, "get_bytes", None)
    if callable(get_bytes):
        data = get_bytes(key, max_bytes=max_bytes)
        if inspect.isawaitable(data):
            data = await data
        return bytes(data)

    read_bytes = getattr(storage, "read_bytes", None)
    if callable(read_bytes):
        data = read_bytes(key, max_bytes=max_bytes)
        if inspect.isawaitable(data):
            data = await data
        return bytes(data)

    temp_path = storage.download_to_temp(key)
    try:
        if max_bytes is not None and temp_path.stat().st_size > max_bytes:
            raise MediaDownloadError(
                f"Stored media exceeds maximum allowed size ({max_bytes} bytes)."
            )
        return temp_path.read_bytes()
    finally:
        temp_path.unlink(missing_ok=True)


class S3R2Storage:
    """S3-compatible object storage wrapper supporting Cloudflare R2 and AWS S3."""

    def __init__(self, settings: Settings) -> None:
        import boto3
        from botocore.config import Config as BotoConfig

        self.bucket = settings.s3_bucket_name
        self.public_base_url = settings.s3_public_base_url.rstrip("/")
        self.default_ttl = settings.s3_presigned_url_ttl_seconds
        client_kwargs: dict[str, object] = {
            "region_name": settings.s3_region or "auto",
            "config": BotoConfig(
                signature_version="s3v4",
                retries={"mode": "standard", "total_max_attempts": 5},
                connect_timeout=10,
                read_timeout=60,
            ),
        }
        if settings.s3_endpoint_url:
            client_kwargs["endpoint_url"] = settings.s3_endpoint_url
        if settings.s3_access_key_id:
            client_kwargs["aws_access_key_id"] = settings.s3_access_key_id
        if settings.s3_secret_access_key:
            client_kwargs["aws_secret_access_key"] = settings.s3_secret_access_key
        self._client = boto3.client("s3", **client_kwargs)

    def upload_file(self, key: str, file_path: Path, content_type: str) -> str:
        from boto3.s3.transfer import TransferConfig

        self._client.upload_file(
            Filename=str(file_path),
            Bucket=self.bucket,
            Key=key,
            ExtraArgs={"ContentType": content_type},
            Config=TransferConfig(
                multipart_threshold=8 * 1024 * 1024,
                multipart_chunksize=8 * 1024 * 1024,
                max_concurrency=3,
                use_threads=True,
            ),
        )
        return self.get_public_or_signed_url(key)

    def upload_bytes(self, key: str, data: bytes, content_type: str) -> str:
        self._client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )
        return self.get_public_or_signed_url(key)

    def read_bytes(self, key: str, max_bytes: int | None = None) -> bytes:
        resp = self._client.get_object(Bucket=self.bucket, Key=key)
        content_length = resp.get("ContentLength")
        if max_bytes is not None and content_length is not None and int(content_length) > max_bytes:
            raise MediaDownloadError(
                f"Stored media exceeds maximum allowed size ({max_bytes} bytes)."
            )
        body = resp["Body"]
        try:
            chunks = bytearray()
            for chunk in iter(lambda: body.read(65_536), b""):
                if max_bytes is not None and len(chunks) + len(chunk) > max_bytes:
                    raise MediaDownloadError(
                        f"Stored media exceeds maximum allowed size ({max_bytes} bytes)."
                    )
                chunks.extend(chunk)
            return bytes(chunks)
        finally:
            if hasattr(body, "close"):
                body.close()

    def download_to_temp(self, key: str) -> Path:
        suffix = Path(key).suffix or ".bin"
        fd, raw_path = tempfile.mkstemp(prefix="social_mcp_", suffix=suffix)
        temp_path = Path(raw_path)
        try:
            with os.fdopen(fd, "wb") as handle:
                self._client.download_fileobj(self.bucket, key, handle)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        return temp_path

    def get_public_or_signed_url(self, key: str, expires_in: int | None = None) -> str:
        if self.public_base_url:
            return f"{self.public_base_url}/{key.lstrip('/')}"
        return self._client.generate_presigned_url(
            "get_object",
            Params={"Bucket": self.bucket, "Key": key},
            ExpiresIn=expires_in or self.default_ttl,
        )

    def delete_object(self, key: str) -> None:
        self._client.delete_object(Bucket=self.bucket, Key=key)

    def abort_incomplete_uploads(self, older_than: datetime) -> int:
        """Abort abandoned multipart uploads older than a UTC cutoff."""
        aborted = 0
        cutoff = (
            older_than.replace(tzinfo=UTC)
            if older_than.tzinfo is None
            else older_than.astimezone(UTC)
        )
        paginator = self._client.get_paginator("list_multipart_uploads")
        for page in paginator.paginate(Bucket=self.bucket):
            for upload in page.get("Uploads", []):
                initiated = upload.get("Initiated")
                if initiated is not None:
                    initiated_utc = (
                        initiated.replace(tzinfo=UTC)
                        if initiated.tzinfo is None
                        else initiated.astimezone(UTC)
                    )
                    if initiated_utc >= cutoff:
                        continue
                    self._client.abort_multipart_upload(
                        Bucket=self.bucket, Key=upload["Key"], UploadId=upload["UploadId"]
                    )
                    aborted += 1
        return aborted


def _guess_extension(content_type: str, source_url: str, media_type: MediaType) -> str:
    ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) if content_type else None
    if ext:
        return ".jpg" if ext == ".jpe" else ext
    url_ext = Path(urlparse(source_url).path).suffix
    if url_ext and len(url_ext) <= 6:
        return url_ext.lower()
    return ".mp4" if media_type == MediaType.VIDEO else ".jpg"


async def _download_media_safely_impl(
    source_url: str,
    media_type: MediaType,
    max_bytes: int,
    timeout_seconds: float = 60.0,
    max_redirects: int = 5,
    resolve_dns: bool = True,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[Path, str]:
    """Download media while enforcing SSRF checks on every redirect hop and max byte limits."""
    current_url = source_url
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=False,
        trust_env=False,
        transport=transport or PinnedDNSAsyncTransport(),
        headers={"Accept-Encoding": "identity"},
    ) as client:
        for _ in range(max_redirects + 1):
            validate_external_url(current_url, resolve_dns=resolve_dns and transport is not None)
            async with client.stream("GET", current_url) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("location")
                    if not location:
                        raise MediaDownloadError("Redirect response missing Location header.")
                    current_url = urljoin(current_url, location)
                    continue

                if resp.status_code >= 400:
                    raise MediaDownloadError(
                        f"Failed to download media: HTTP {resp.status_code} from {current_url}"
                    )

                content_encoding = resp.headers.get("content-encoding", "identity").lower()
                if content_encoding not in {"", "identity"}:
                    raise MediaDownloadError("Compressed HTTP media responses are not accepted.")
                content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                content_length = resp.headers.get("content-length")
                if content_length and not content_length.isdigit():
                    raise MediaDownloadError("Media source returned an invalid Content-Length.")
                if content_length and int(content_length) > max_bytes:
                    raise MediaDownloadError(
                        f"Media file exceeds maximum allowed size ({max_bytes} bytes)."
                    )

                suffix = _guess_extension(content_type, current_url, media_type)
                fd, raw_path = tempfile.mkstemp(prefix="social_stage_", suffix=suffix)
                temp_path = Path(raw_path)
                total = 0
                try:
                    with os.fdopen(fd, "wb") as handle:
                        async for chunk in resp.aiter_bytes(chunk_size=65_536):
                            total += len(chunk)
                            if total > max_bytes:
                                raise MediaDownloadError(
                                    f"Media stream exceeded maximum allowed size "
                                    f"({max_bytes} bytes)."
                                )
                            handle.write(chunk)
                except BaseException:
                    temp_path.unlink(missing_ok=True)
                    raise

                if total == 0:
                    temp_path.unlink(missing_ok=True)
                    raise MediaDownloadError("Downloaded media file is empty.")

                return temp_path, content_type

    raise MediaDownloadError(f"Too many redirects while downloading {source_url}.")



async def download_media_safely(
    source_url: str,
    media_type: MediaType,
    max_bytes: int,
    timeout_seconds: float = 60.0,
    max_redirects: int = 5,
    resolve_dns: bool = True,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[Path, str]:
    """Apply a total wall-clock deadline to the bounded streaming downloader."""
    try:
        return await asyncio.wait_for(
            _download_media_safely_impl(
                source_url=source_url,
                media_type=media_type,
                max_bytes=max_bytes,
                timeout_seconds=timeout_seconds,
                max_redirects=max_redirects,
                resolve_dns=resolve_dns,
                transport=transport,
            ),
            timeout=timeout_seconds,
        )
    except TimeoutError as exc:
        raise MediaDownloadError("Media download exceeded its total time limit.") from exc
    except httpx.HTTPError as exc:
        raise MediaDownloadError("Media source request failed or timed out.") from exc


def _inspect_image(file_path: Path, declared_mime: str) -> MediaMetadata:
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(file_path) as img:
            img.verify()
        with Image.open(file_path) as img:
            width, height = img.size
            fmt = (img.format or "").lower()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError) as exc:
        raise MediaInspectionError(f"Invalid or corrupted image file: {exc}") from exc

    mime_map = {
        "jpeg": "image/jpeg",
        "png": "image/png",
        "gif": "image/gif",
        "webp": "image/webp",
    }
    mime_type = mime_map.get(fmt)
    if mime_type is None:
        raise MediaInspectionError("Unsupported image format.")
    declared = declared_mime.split(";", 1)[0].strip().lower()
    declared = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg"}.get(declared, declared)
    if declared and declared not in {"application/octet-stream", "binary/octet-stream", mime_type}:
        raise MediaInspectionError(
            f"Declared image MIME type {declared!r} does not match detected content {mime_type!r}."
        )
    return MediaMetadata(
        media_type=MediaType.IMAGE,
        mime_type=mime_type,
        file_size_bytes=file_path.stat().st_size,
        width=width,
        height=height,
        duration_seconds=None,
    )


def _inspect_video(file_path: Path, declared_mime: str) -> MediaMetadata:
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        raise MediaInspectionError(
            "ffprobe is not installed on this host. Install ffmpeg to inspect video files."
        )

    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-protocol_whitelist",
        "file,pipe",
        str(file_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise MediaInspectionError("ffprobe could not inspect the supplied video safely.") from exc
    if proc.returncode != 0:
        raise MediaInspectionError(f"ffprobe failed: {proc.stderr.strip() or 'unknown error'}")

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise MediaInspectionError("ffprobe returned invalid JSON output.") from exc

    streams = data.get("streams", [])
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not video_stream:
        raise MediaInspectionError("No video stream found in uploaded file.")

    try:
        width = int(video_stream["width"]) if video_stream.get("width") is not None else None
        height = int(video_stream["height"]) if video_stream.get("height") is not None else None
        fmt_info = data.get("format", {})
        raw_duration = fmt_info.get("duration") or video_stream.get("duration")
        duration = float(raw_duration) if raw_duration is not None else None
    except (KeyError, TypeError, ValueError) as exc:
        raise MediaInspectionError("ffprobe returned invalid media metadata.") from exc

    format_names = set(str(fmt_info.get("format_name", "")).lower().split(","))
    if format_names.intersection({"mp4", "m4a", "3gp", "3g2", "mj2"}):
        mime_type = "video/mp4"
    elif format_names.intersection({"mov", "qt"}):
        mime_type = "video/quicktime"
    elif format_names.intersection({"webm", "matroska"}):
        mime_type = "video/webm"
    elif format_names.intersection({"mpeg", "mpegts"}):
        mime_type = "video/mpeg"
    else:
        raise MediaInspectionError("Unsupported or unrecognized video container format.")
    declared = declared_mime.split(";", 1)[0].strip().lower()
    allowed_declared = {"application/octet-stream", "binary/octet-stream", mime_type}
    if mime_type == "video/mp4":
        allowed_declared.update({"video/x-m4v", "video/quicktime"})
    if declared and declared not in allowed_declared:
        raise MediaInspectionError(
            f"Declared video MIME type {declared!r} does not match detected content {mime_type!r}."
        )
    return MediaMetadata(
        media_type=MediaType.VIDEO,
        mime_type=mime_type,
        file_size_bytes=file_path.stat().st_size,
        width=width,
        height=height,
        duration_seconds=duration,
    )


def inspect_media(file_path: Path, media_type: MediaType, declared_mime: str = "") -> MediaMetadata:
    """Inspect image (Pillow) or video (ffprobe) metadata."""
    if media_type == MediaType.IMAGE:
        return _inspect_image(file_path, declared_mime)
    return _inspect_video(file_path, declared_mime)


async def stage_media_from_url(
    session: Session,
    storage: StorageBackend,
    source_url: str,
    media_type: MediaType,
    max_bytes: int,
    resolve_dns: bool = True,
    transport: httpx.AsyncBaseTransport | None = None,
    owner_sub: str | None = None,
) -> StagedMedia:
    """Download, inspect, upload to R2/S3, and persist a StagedMedia row."""
    temp_path: Path | None = None
    try:
        temp_path, content_type = await download_media_safely(
            source_url=source_url,
            media_type=media_type,
            max_bytes=max_bytes,
            resolve_dns=resolve_dns,
            transport=transport,
        )
        metadata = inspect_media(temp_path, media_type, declared_mime=content_type)
        digest = hashlib.sha256()
        with temp_path.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        fingerprint = digest.hexdigest()
        dedupe_stmt = select(StagedMedia).where(StagedMedia.sha256 == fingerprint)
        if owner_sub is not None:
            dedupe_stmt = dedupe_stmt.where(StagedMedia.owner_sub == owner_sub)
        existing = session.execute(dedupe_stmt).scalar_one_or_none()
        if existing is not None:
            return existing
        stored_fingerprint = fingerprint
        if owner_sub is not None:
            conflict = session.execute(
                select(StagedMedia.id).where(StagedMedia.sha256 == fingerprint)
            ).scalar_one_or_none()
            if conflict is not None:
                stored_fingerprint = hashlib.sha256(
                    f"{owner_sub}:{fingerprint}".encode()
                ).hexdigest()

        media_id = uuid.uuid4()
        extension_by_mime = {
            "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
            "image/webp": ".webp", "video/mp4": ".mp4", "video/quicktime": ".mov",
            "video/webm": ".webm", "video/mpeg": ".mpeg",
        }
        ext = extension_by_mime.get(metadata.mime_type)
        if ext is None:
            raise MediaInspectionError("Detected media type has no safe filename extension.")
        r2_key = f"staged/{media_type.value}/{media_id}{ext}"
        public_url = storage.upload_file(r2_key, temp_path, metadata.mime_type)
        try:
            record = StagedMedia(
                id=media_id,
                r2_key=r2_key,
                public_url=public_url,
                media_type=metadata.media_type,
                mime_type=metadata.mime_type,
                file_size_bytes=metadata.file_size_bytes,
                duration_seconds=metadata.duration_seconds,
                width=metadata.width,
                height=metadata.height,
                sha256=stored_fingerprint,
            )
            if owner_sub is not None:
                record.owner_sub = owner_sub
            session.add(record)
            session.flush()
            return record
        except Exception:
            storage.delete_object(r2_key)
            raise
    except SSRFBlockedError:
        raise
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)



def cleanup_orphaned_media(
    session: Session,
    storage: StorageBackend,
    older_than: datetime,
) -> int:
    """Delete old staged objects only when no queued post references their media row.

    Call from an explicit maintenance task with a conservative retention cutoff.
    """
    referenced = select(PostQueue.id).where(PostQueue.media_id == StagedMedia.id).exists()
    candidates = session.execute(
        select(StagedMedia)
        .where(StagedMedia.created_at < older_than, ~referenced)
        .with_for_update(skip_locked=True)
    ).scalars().all()
    deleted = 0
    for media in candidates:
        storage.delete_object(media.r2_key)
        session.delete(media)
        deleted += 1
    session.flush()
    return deleted

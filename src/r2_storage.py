"""Native Cloudflare R2 binding adapter and Workers-safe media staging helpers."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import inspect
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote, urljoin

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.config import Settings
from src.db import MediaType, PostQueue, StagedMedia
from src.media_inspect import MediaInspectError, inspect_image_bytes, inspect_video_bytes_remotely
from src.security import SSRFBlockedError, validate_external_url

EXTENSION_BY_MIME: dict[str, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/mpeg": ".mpeg",
}


class R2Error(Exception):
    """Raised on invalid R2 keys or bucket operation failures."""


class R2BucketLike(Protocol):
    """Minimal protocol satisfied by Cloudflare Python Workers R2 bindings."""

    def put(self, key: str, value: Any, options: Any = None) -> Any: ...
    def get(self, key: str) -> Any: ...
    def head(self, key: str) -> Any: ...
    def delete(self, keys: Any) -> Any: ...
    def list(self, options: Any = None) -> Any: ...


@dataclass(frozen=True)
class R2ObjectMetadata:
    key: str
    size: int
    content_type: str
    etag: str | None = None
    custom_metadata: dict[str, str] | None = None


def validate_r2_key(key: str) -> str:
    """Reject traversal, leading slashes, backslashes, and control characters."""
    cleaned = (key or "").strip()
    if not cleaned or len(cleaned) > 512:
        raise R2Error("Invalid R2 object key length.")
    if cleaned.startswith("/") or "\\" in cleaned or "\x00" in cleaned:
        raise R2Error("Invalid R2 object key format.")
    if any(ord(ch) < 32 for ch in cleaned):
        raise R2Error("R2 object key contains control characters.")
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise R2Error("R2 object key contains invalid path segments.")
    return cleaned


def _sign_media_key(key: str, expires_at: int, secret: str) -> str:
    payload = f"{key}:{expires_at}".encode()
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def verify_signed_media_request(key: str, exp: int, sig: str, secret: str) -> bool:
    """Constant-time verification for signed R2 media delivery URLs."""
    if not secret or len(secret) < 32 or not sig:
        return False
    try:
        clean_key = validate_r2_key(key)
    except R2Error:
        return False
    if exp <= int(time.time()):
        return False
    expected = _sign_media_key(clean_key, exp, secret)
    return hmac.compare_digest(expected, sig)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


async def _extract_r2_bytes(obj: Any) -> bytes:
    """Convert a Cloudflare R2ObjectBody (or test stub) into raw bytes."""
    if obj is None:
        raise FileNotFoundError("R2 object not found.")
    if isinstance(obj, (bytes, bytearray)):
        return bytes(obj)
    if hasattr(obj, "arrayBuffer"):
        buf = await _maybe_await(obj.arrayBuffer())
        if hasattr(buf, "to_bytes"):
            return bytes(buf.to_bytes())
        return bytes(memoryview(buf))
    if hasattr(obj, "bytes"):
        data = await _maybe_await(obj.bytes())
        return bytes(data)
    body = getattr(obj, "body", None)
    if isinstance(body, (bytes, bytearray)):
        return bytes(body)
    if body is not None and hasattr(body, "read"):
        data = await _maybe_await(body.read())
        return bytes(data)
    raise R2Error("Unable to read R2 object body.")


def _extract_content_type(obj: Any) -> str:
    http_meta = getattr(obj, "httpMetadata", None)
    if isinstance(http_meta, dict):
        return str(http_meta.get("contentType") or "application/octet-stream")
    if http_meta is not None:
        return str(getattr(http_meta, "contentType", None) or "application/octet-stream")
    return "application/octet-stream"


class NativeR2Storage:
    """StorageBackend adapter backed directly by a Cloudflare R2 binding (no boto3)."""

    def __init__(
        self,
        bucket: R2BucketLike,
        *,
        public_base_url: str = "",
        app_base_url: str = "",
        signing_secret: str = "",
        default_ttl: int = 3600,
    ) -> None:
        self._bucket = bucket
        self.public_base_url = public_base_url.rstrip("/")
        self.app_base_url = app_base_url.rstrip("/")
        self.signing_secret = signing_secret
        self.default_ttl = max(60, default_ttl)

    def _url_for_key(self, clean_key: str, expires_in: int | None = None) -> str:
        if self.public_base_url:
            return f"{self.public_base_url}/{quote(clean_key, safe='/')}"
        if self.app_base_url and len(self.signing_secret) >= 32:
            ttl = max(60, int(expires_in or self.default_ttl))
            exp = int(time.time()) + ttl
            sig = _sign_media_key(clean_key, exp, self.signing_secret)
            return f"{self.app_base_url}/media/{quote(clean_key, safe='/')}?exp={exp}&sig={sig}"
        raise R2Error(
            "No public base URL or signing secret configured for R2 media delivery."
        )

    def get_public_or_signed_url(self, key: str, expires_in: int | None = None) -> str:
        return self._url_for_key(validate_r2_key(key), expires_in=expires_in)

    async def put_bytes(
        self,
        key: str,
        data: bytes,
        content_type: str,
        *,
        custom_metadata: dict[str, str] | None = None,
    ) -> str:
        clean_key = validate_r2_key(key)
        options: dict[str, Any] = {"httpMetadata": {"contentType": content_type}}
        if custom_metadata:
            options["customMetadata"] = dict(custom_metadata)
        await _maybe_await(self._bucket.put(clean_key, data, options))
        return self._url_for_key(clean_key)

    async def get_bytes(self, key: str, *, max_bytes: int | None = None) -> bytes:
        clean_key = validate_r2_key(key)
        if max_bytes is not None:
            meta = await self.head_object(clean_key)
            if meta is None:
                raise FileNotFoundError(f"R2 object not found: {clean_key}")
            if meta.size > max_bytes:
                raise R2Error(
                    f"R2 object exceeds maximum allowed size ({meta.size}/{max_bytes} bytes)."
                )
        obj = await _maybe_await(self._bucket.get(clean_key))
        data = await _extract_r2_bytes(obj)
        if max_bytes is not None and len(data) > max_bytes:
            raise R2Error(
                f"R2 object exceeds maximum allowed size ({len(data)}/{max_bytes} bytes)."
            )
        return data

    async def get_object_with_metadata(
        self, key: str, *, max_bytes: int | None = None
    ) -> tuple[bytes, str]:
        clean_key = validate_r2_key(key)
        if max_bytes is not None:
            meta = await self.head_object(clean_key)
            if meta is None:
                raise FileNotFoundError(f"R2 object not found: {clean_key}")
            if meta.size > max_bytes:
                raise R2Error(
                    f"R2 object exceeds maximum allowed size ({meta.size}/{max_bytes} bytes)."
                )
        obj = await _maybe_await(self._bucket.get(clean_key))
        if obj is None:
            raise FileNotFoundError(f"R2 object not found: {clean_key}")
        content_type = _extract_content_type(obj)
        data = await _extract_r2_bytes(obj)
        if max_bytes is not None and len(data) > max_bytes:
            raise R2Error(
                f"R2 object exceeds maximum allowed size ({len(data)}/{max_bytes} bytes)."
            )
        return data, content_type

    async def head_object(self, key: str) -> R2ObjectMetadata | None:
        clean_key = validate_r2_key(key)
        obj = await _maybe_await(self._bucket.head(clean_key))
        if obj is None:
            return None
        custom = getattr(obj, "customMetadata", None)
        return R2ObjectMetadata(
            key=clean_key,
            size=int(getattr(obj, "size", 0)),
            content_type=_extract_content_type(obj),
            etag=getattr(obj, "etag", None),
            custom_metadata=dict(custom) if isinstance(custom, dict) else None,
        )

    async def list_keys(
        self, *, prefix: str = "", limit: int = 1000, cursor: str | None = None
    ) -> tuple[list[str], str | None]:
        options: dict[str, Any] = {"limit": max(1, min(limit, 1000))}
        if prefix:
            options["prefix"] = prefix
        if cursor:
            options["cursor"] = cursor
        listed = await _maybe_await(self._bucket.list(options))
        objects = getattr(listed, "objects", None) or []
        keys = [str(getattr(item, "key", item)) for item in objects]
        truncated = bool(getattr(listed, "truncated", False))
        next_cursor = str(getattr(listed, "cursor", "")) if truncated else None
        return keys, (next_cursor or None)

    async def delete_object_async(self, key: str) -> None:
        clean_key = validate_r2_key(key)
        await _maybe_await(self._bucket.delete(clean_key))

    # --- Synchronous StorageBackend compatibility wrappers ---

    def _run_sync(self, coro: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        raise RuntimeError(
            "NativeR2Storage async binding cannot be awaited synchronously inside a running "
            "event loop. Use the async method (put_bytes/get_bytes/delete_object_async)."
        )

    def upload_bytes(self, key: str, data: bytes, content_type: str) -> str:
        return str(self._run_sync(self.put_bytes(key, data, content_type)))

    def upload_file(self, key: str, file_path: Path, content_type: str) -> str:
        return self.upload_bytes(key, file_path.read_bytes(), content_type)

    def read_bytes(self, key: str, max_bytes: int | None = None) -> bytes:
        return bytes(self._run_sync(self.get_bytes(key, max_bytes=max_bytes)))

    def download_to_temp(self, key: str) -> Path:
        raise NotImplementedError(
            "NativeR2Storage avoids local temporary files; use read_bytes() or get_bytes()."
        )

    def delete_object(self, key: str) -> None:
        self._run_sync(self.delete_object_async(key))


async def download_media_bytes_safely(
    source_url: str,
    max_bytes: int,
    timeout_seconds: float = 60.0,
    max_redirects: int = 5,
    resolve_dns: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bytes, str]:
    """Download media into a bounded buffer with SSRF and redirect-hop enforcement."""
    current_url = source_url
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=False,
        trust_env=False,
        transport=transport,
        headers={"Accept-Encoding": "identity"},
    ) as client:
        for _ in range(max_redirects + 1):
            validate_external_url(current_url, resolve_dns=resolve_dns)
            async with client.stream("GET", current_url) as resp:
                if resp.status_code in {301, 302, 303, 307, 308}:
                    location = resp.headers.get("location")
                    if not location:
                        raise R2Error("Redirect response missing Location header.")
                    current_url = urljoin(current_url, location)
                    continue
                if resp.status_code >= 400:
                    raise R2Error(
                        f"Failed to download media: HTTP {resp.status_code}."
                    )
                content_encoding = resp.headers.get("content-encoding", "identity").lower()
                if content_encoding not in {"", "identity"}:
                    raise R2Error("Compressed HTTP media responses are not accepted.")
                content_type = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                content_length = resp.headers.get("content-length")
                if content_length and not content_length.isdigit():
                    raise R2Error("Media source returned an invalid Content-Length.")
                if content_length and int(content_length) > max_bytes:
                    raise R2Error(
                        f"Media file exceeds maximum allowed size ({max_bytes} bytes)."
                    )
                buf = bytearray()
                async for chunk in resp.aiter_bytes(chunk_size=65_536):
                    if len(buf) + len(chunk) > max_bytes:
                        raise R2Error(
                            f"Media stream exceeded maximum allowed size ({max_bytes} bytes)."
                        )
                    buf.extend(chunk)
                if not buf:
                    raise R2Error("Downloaded media file is empty.")
                return bytes(buf), content_type
    raise R2Error(f"Too many redirects while downloading {source_url}.")


async def stage_media_from_url_r2(
    session: Session,
    storage: NativeR2Storage,
    settings: Settings,
    owner_sub: str,
    source_url: str,
    media_type: MediaType,
    *,
    resolve_dns: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    verifier_transport: httpx.AsyncBaseTransport | None = None,
) -> StagedMedia:
    """Download, verify, upload to native R2, and persist a tenant-scoped StagedMedia row."""
    raw_bytes, declared_mime = await download_media_bytes_safely(
        source_url=source_url,
        max_bytes=settings.max_media_bytes,
        resolve_dns=resolve_dns,
        transport=transport,
    )
    if media_type == MediaType.IMAGE:
        metadata = inspect_image_bytes(raw_bytes, declared_mime=declared_mime)
    else:
        metadata = await inspect_video_bytes_remotely(
            raw_bytes,
            declared_mime=declared_mime,
            verifier_url=settings.media_verifier_url,
            verifier_token=settings.media_verifier_token,
            transport=verifier_transport,
        )

    fingerprint = hashlib.sha256(raw_bytes).hexdigest()
    # Scope deduplication strictly to the authenticated tenant to prevent cross-tenant theft.
    existing = session.execute(
        select(StagedMedia).where(
            StagedMedia.sha256 == fingerprint,
            StagedMedia.owner_sub == owner_sub,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    # Ensure unique sha256 constraint across tenants doesn't collide unexpectedly by salting
    # per-tenant fingerprint when another tenant already stored identical bytes.
    global_conflict = session.execute(
        select(StagedMedia.id).where(StagedMedia.sha256 == fingerprint)
    ).scalar_one_or_none()
    stored_fingerprint = (
        hashlib.sha256(f"{owner_sub}:{fingerprint}".encode()).hexdigest()
        if global_conflict is not None
        else fingerprint
    )

    ext = EXTENSION_BY_MIME.get(metadata.mime_type)
    if ext is None:
        raise MediaInspectError("Detected media type has no safe filename extension.")
    media_id = uuid.uuid4()
    r2_key = f"staged/{media_type.value}/{media_id}{ext}"
    public_url = await storage.put_bytes(
        r2_key,
        raw_bytes,
        metadata.mime_type,
        custom_metadata={"owner_sub": owner_sub, "sha256": fingerprint},
    )
    try:
        record = StagedMedia(
            id=media_id,
            owner_sub=owner_sub,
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
        session.add(record)
        session.flush()
        return record
    except SSRFBlockedError:
        await storage.delete_object_async(r2_key)
        raise
    except Exception:
        await storage.delete_object_async(r2_key)
        raise


async def cleanup_orphaned_media_r2(
    session: Session,
    storage: NativeR2Storage,
    older_than: datetime,
) -> int:
    """Delete unreferenced staged R2 objects older than the retention cutoff."""
    referenced = select(PostQueue.id).where(PostQueue.media_id == StagedMedia.id).exists()
    stmt = select(StagedMedia).where(StagedMedia.created_at < older_than, ~referenced)
    if session.get_bind().dialect.name == "postgresql":
        stmt = stmt.with_for_update(skip_locked=True)
    candidates = session.execute(stmt).scalars().all()
    deleted = 0
    for media in candidates:
        await storage.delete_object_async(media.r2_key)
        session.delete(media)
        deleted += 1
    session.flush()
    return deleted

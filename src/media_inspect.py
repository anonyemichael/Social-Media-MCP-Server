"""Pure-Python media inspection for Workers compatibility (no Pillow/subprocess required)."""

from __future__ import annotations

import struct
from dataclasses import dataclass

import httpx

from src.db import MediaType

MAX_IMAGE_PIXELS = 64_000_000
MAX_DIMENSION = 16_384

_SOF_MARKERS = frozenset(
    {
        0xC0,
        0xC1,
        0xC2,
        0xC3,
        0xC5,
        0xC6,
        0xC7,
        0xC9,
        0xCA,
        0xCB,
        0xCD,
        0xCE,
        0xCF,
    }
)


class MediaInspectError(Exception):
    """Raised when media bytes cannot be safely verified."""


@dataclass(frozen=True)
class InspectedMedia:
    media_type: MediaType
    mime_type: str
    file_size_bytes: int
    width: int | None
    height: int | None
    duration_seconds: float | None


def _normalize_declared_mime(declared_mime: str) -> str:
    declared = (declared_mime or "").split(";", 1)[0].strip().lower()
    return {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg"}.get(declared, declared)


def _validate_dimensions(width: int, height: int) -> None:
    if width <= 0 or height <= 0:
        raise MediaInspectError("Image dimensions must be positive.")
    if width > MAX_DIMENSION or height > MAX_DIMENSION or (width * height) > MAX_IMAGE_PIXELS:
        raise MediaInspectError("Image dimensions exceed maximum allowed limits.")


def _parse_png(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[12:16] != b"IHDR":
        raise MediaInspectError("Invalid PNG header.")
    width, height = struct.unpack(">II", data[16:24])
    _validate_dimensions(width, height)
    return width, height


def _parse_gif(data: bytes) -> tuple[int, int]:
    if len(data) < 10:
        raise MediaInspectError("Invalid GIF header.")
    width, height = struct.unpack("<HH", data[6:10])
    _validate_dimensions(width, height)
    return width, height


def _parse_jpeg(data: bytes) -> tuple[int, int]:
    idx = 2
    length = len(data)
    while idx < length:
        if data[idx] != 0xFF:
            raise MediaInspectError("Malformed JPEG segment marker.")
        while idx < length and data[idx] == 0xFF:
            idx += 1
        if idx >= length:
            break
        marker = data[idx]
        idx += 1
        if marker in {0xD8, 0xD9} or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            continue
        if idx + 2 > length:
            raise MediaInspectError("Truncated JPEG segment length.")
        seg_len = struct.unpack(">H", data[idx : idx + 2])[0]
        if seg_len < 2 or idx + seg_len > length:
            raise MediaInspectError("Invalid JPEG segment length.")
        if marker in _SOF_MARKERS:
            if seg_len < 7:
                raise MediaInspectError("Truncated JPEG SOF header.")
            height, width = struct.unpack(">HH", data[idx + 3 : idx + 7])
            _validate_dimensions(width, height)
            return width, height
        idx += seg_len
    raise MediaInspectError("JPEG dimensions could not be determined.")


def _parse_webp(data: bytes) -> tuple[int, int]:
    if len(data) < 30 or data[8:12] != b"WEBP":
        raise MediaInspectError("Invalid WebP header.")
    chunk_type = data[12:16]
    if chunk_type == b"VP8X":
        if len(data) < 30:
            raise MediaInspectError("Truncated WebP VP8X header.")
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
    elif chunk_type == b"VP8L":
        if len(data) < 25 or data[20] != 0x2F:
            raise MediaInspectError("Invalid WebP VP8L header.")
        bits = int.from_bytes(data[21:25], "little")
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
    elif chunk_type == b"VP8 ":
        if len(data) < 30 or data[23:26] != b"\x9d\x01\x2a":
            raise MediaInspectError("Invalid WebP VP8 header.")
        width = struct.unpack("<H", data[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", data[28:30])[0] & 0x3FFF
    else:
        raise MediaInspectError("Unsupported WebP chunk format.")
    _validate_dimensions(width, height)
    return width, height


def inspect_image_bytes(data: bytes, declared_mime: str = "") -> InspectedMedia:
    """Verify image signature, dimensions, and MIME match without native C extensions."""
    if not data:
        raise MediaInspectError("Image payload is empty.")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime_type = "image/png"
        width, height = _parse_png(data)
    elif data.startswith((b"GIF87a", b"GIF89a")):
        mime_type = "image/gif"
        width, height = _parse_gif(data)
    elif data.startswith(b"\xff\xd8\xff"):
        mime_type = "image/jpeg"
        width, height = _parse_jpeg(data)
    elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        mime_type = "image/webp"
        width, height = _parse_webp(data)
    else:
        raise MediaInspectError("Unsupported or unrecognized image format.")

    declared = _normalize_declared_mime(declared_mime)
    if declared and declared not in {"application/octet-stream", "binary/octet-stream", mime_type}:
        raise MediaInspectError(
            f"Declared image MIME type {declared!r} does not match detected content {mime_type!r}."
        )
    return InspectedMedia(
        media_type=MediaType.IMAGE,
        mime_type=mime_type,
        file_size_bytes=len(data),
        width=width,
        height=height,
        duration_seconds=None,
    )


async def inspect_video_bytes_remotely(
    data: bytes,
    declared_mime: str,
    verifier_url: str,
    verifier_token: str = "",
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_seconds: float = 30.0,
) -> InspectedMedia:
    """Inspect video metadata using an external HTTPS verification service.

    Never silently accepts unverified video when neither a verifier service nor
    ffprobe is configured.
    """
    if not verifier_url:
        raise MediaInspectError(
            "Video verification is unavailable in the Workers runtime without "
            "MEDIA_VERIFIER_URL configured. Refusing to accept unverified video."
        )
    if not data:
        raise MediaInspectError("Video payload is empty.")
    headers = {
        "Content-Type": _normalize_declared_mime(declared_mime) or "application/octet-stream"
    }
    if verifier_token:
        headers["Authorization"] = f"Bearer {verifier_token}"
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        ) as client:
            resp = await client.post(verifier_url, headers=headers, content=data)
    except httpx.HTTPError as exc:
        raise MediaInspectError("Video verification service could not be reached.") from exc
    if resp.status_code != 200:
        raise MediaInspectError(
            f"Video verification service rejected media (HTTP {resp.status_code})."
        )
    try:
        payload = resp.json()
    except ValueError as exc:
        raise MediaInspectError("Video verification service returned invalid JSON.") from exc
    if not isinstance(payload, dict):
        raise MediaInspectError("Video verification response must be a JSON object.")

    mime_type = str(payload.get("mime_type", "")).lower().strip()
    if mime_type not in {"video/mp4", "video/quicktime", "video/webm", "video/mpeg"}:
        raise MediaInspectError("Unsupported or unrecognized video container format.")
    try:
        width = int(payload["width"]) if payload.get("width") is not None else None
        height = int(payload["height"]) if payload.get("height") is not None else None
        duration = (
            float(payload["duration_seconds"])
            if payload.get("duration_seconds") is not None
            else None
        )
    except (TypeError, ValueError) as exc:
        raise MediaInspectError("Video verification service returned invalid metadata.") from exc
    if width is not None and width <= 0:
        raise MediaInspectError("Video width must be positive.")
    if height is not None and height <= 0:
        raise MediaInspectError("Video height must be positive.")
    if duration is not None and duration <= 0:
        raise MediaInspectError("Video duration must be positive.")

    declared = _normalize_declared_mime(declared_mime)
    allowed_declared = {"application/octet-stream", "binary/octet-stream", mime_type}
    if mime_type == "video/mp4":
        allowed_declared.update({"video/x-m4v", "video/quicktime"})
    if declared and declared not in allowed_declared:
        raise MediaInspectError(
            f"Declared video MIME type {declared!r} does not match detected content {mime_type!r}."
        )
    return InspectedMedia(
        media_type=MediaType.VIDEO,
        mime_type=mime_type,
        file_size_bytes=len(data),
        width=width,
        height=height,
        duration_seconds=duration,
    )

"""Per-platform character, title, media, size, duration, and aspect-ratio validators."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from src.db import MediaType, Platform, StagedMedia

MB = 1024 * 1024

PLATFORM_LIMITS: dict[Platform, dict[str, Any]] = {
    Platform.X: {
        "caption_max": 280,
        "title_required": False,
        "title_max": None,
        "media_required": False,
        "allowed_media_types": {MediaType.IMAGE, MediaType.VIDEO},
        "max_image_bytes": 5 * MB,
        "max_gif_bytes": 15 * MB,
        "max_video_bytes": 512 * MB,
        "max_video_seconds": 140.0,
    },
    Platform.LINKEDIN: {
        "caption_max": 3000,
        "title_required": False,
        "title_max": 200,
        "media_required": False,
        "allowed_media_types": {MediaType.IMAGE, MediaType.VIDEO},
        "max_image_bytes": 10 * MB,
        "max_video_bytes": 200 * MB,
        "max_video_seconds": 600.0,
    },
    Platform.INSTAGRAM: {
        "caption_max": 2200,
        "title_required": False,
        "title_max": None,
        "media_required": True,
        "allowed_media_types": {MediaType.IMAGE, MediaType.VIDEO},
        "max_image_bytes": 8 * MB,
        "max_video_bytes": 1024 * MB,
        "min_video_seconds": 3.0,
        "max_video_seconds": 900.0,
        "min_image_ratio": 0.8,   # 4:5 portrait
        "max_image_ratio": 1.91,  # landscape
    },
    Platform.TIKTOK: {
        "caption_max": 2200,
        "title_required": False,
        "title_max": 90,
        "media_required": True,
        "allowed_media_types": {MediaType.IMAGE, MediaType.VIDEO},
        "max_image_bytes": 20 * MB,
        "max_video_bytes": 4096 * MB,
        "min_video_seconds": 3.0,
        "max_video_seconds": 600.0,
    },
    Platform.YOUTUBE: {
        "caption_max": 5000,
        "title_required": True,
        "title_max": 100,
        "media_required": True,
        "allowed_media_types": {MediaType.VIDEO},
    },
}


@dataclass
class ValidationResult:
    valid: bool
    platform: str
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    character_count: int = 0
    character_limit: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalize_platform(platform: Platform | str) -> Platform:
    if isinstance(platform, Platform):
        return platform
    return Platform(platform.lower())


def validate_post_content(
    platform: Platform | str,
    caption: str,
    media: StagedMedia | None = None,
    title: str | None = None,
) -> ValidationResult:
    """Validate caption length, title requirements, and media constraints for a platform."""
    plat = _normalize_platform(platform)
    rules = PLATFORM_LIMITS[plat]
    caption_text = caption or ""
    caption_len = len(caption_text)
    caption_max: int = rules["caption_max"]
    errors: list[str] = []
    warnings: list[str] = []

    # Caption checks
    if caption_len > caption_max:
        errors.append(
            f"{plat.value} caption exceeds maximum length ({caption_len}/{caption_max} chars)."
        )
    if not caption_text.strip() and media is None:
        errors.append("Post cannot be empty: provide a caption or attach media.")

    # Title checks
    title_clean = (title or "").strip()
    if rules["title_required"] and not title_clean:
        errors.append(f"{plat.value} requires a non-empty title.")
    title_max = rules.get("title_max")
    if title_max is not None and title_clean and len(title_clean) > title_max:
        errors.append(
            f"{plat.value} title exceeds maximum length ({len(title_clean)}/{title_max} chars)."
        )

    # Media checks
    if rules["media_required"] and media is None:
        errors.append(f"{plat.value} requires attached media.")

    if media is not None:
        allowed_types: set[MediaType] = rules["allowed_media_types"]
        if media.media_type not in allowed_types:
            allowed_names = ", ".join(sorted(t.value for t in allowed_types))
            errors.append(
                f"{plat.value} does not support {media.media_type.value} media "
                f"(allowed: {allowed_names})."
            )

        if media.media_type == MediaType.IMAGE:
            max_img = (
                rules.get("max_gif_bytes")
                if media.mime_type == "image/gif" and plat == Platform.X
                else rules.get("max_image_bytes")
            )
            if max_img and media.file_size_bytes > max_img:
                errors.append(
                    f"{plat.value} image exceeds max size "
                    f"({media.file_size_bytes / MB:.1f}/{max_img / MB:.0f} MB)."
                )
            if plat == Platform.TIKTOK:
                if media.mime_type not in {"image/jpeg", "image/webp"}:
                    errors.append("TikTok photo posts support JPEG or WebP images only.")
                if (media.width and media.width > 1080) or (media.height and media.height > 1080):
                    errors.append("TikTok photo dimensions must not exceed 1080 pixels.")
            if plat == Platform.INSTAGRAM and media.width and media.height:
                ratio = media.width / media.height
                if ratio < rules["min_image_ratio"] or ratio > rules["max_image_ratio"]:
                    errors.append(
                        f"Instagram image aspect ratio {ratio:.2f} is outside supported range "
                        f"({rules['min_image_ratio']} to {rules['max_image_ratio']})."
                    )

        if media.media_type == MediaType.VIDEO:
            max_vid = rules.get("max_video_bytes")
            if max_vid and media.file_size_bytes > max_vid:
                errors.append(
                    f"{plat.value} video exceeds max size "
                    f"({media.file_size_bytes / MB:.1f}/{max_vid / MB:.0f} MB)."
                )
            min_dur = rules.get("min_video_seconds")
            max_dur = rules.get("max_video_seconds")
            if media.duration_seconds is not None:
                if min_dur is not None and media.duration_seconds < min_dur:
                    errors.append(
                        f"{plat.value} video is too short "
                        f"({media.duration_seconds:.1f}s < {min_dur:.0f}s minimum)."
                    )
                if max_dur is not None and media.duration_seconds > max_dur:
                    errors.append(
                        f"{plat.value} video exceeds max duration "
                        f"({media.duration_seconds:.1f}s > {max_dur:.0f}s maximum)."
                    )

            # Helpful aspect-ratio / format warnings
            if media.width and media.height:
                ratio = media.width / media.height
                if plat in {Platform.TIKTOK, Platform.INSTAGRAM} and ratio > 0.75:
                    warnings.append(
                        f"{plat.value} short-form video performs best in vertical 9:16 "
                        f"(detected {media.width}x{media.height})."
                    )
                if (
                    plat == Platform.YOUTUBE
                    and media.duration_seconds is not None
                    and media.duration_seconds <= 180
                    and ratio <= 1.0
                ):
                    warnings.append("Video qualifies as a YouTube Short (<=180s, vertical/square).")

    return ValidationResult(
        valid=len(errors) == 0,
        platform=plat.value,
        errors=errors,
        warnings=warnings,
        character_count=caption_len,
        character_limit=caption_max,
    )

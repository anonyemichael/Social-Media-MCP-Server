"""Unit tests for per-platform content and media validation rules."""

from __future__ import annotations

from src.db import MediaType, Platform, StagedMedia
from src.validators import MB, validate_post_content


def _media(
    mtype: MediaType,
    size: int = 1024,
    duration: float | None = 30.0,
    width: int = 1080,
    height: int = 1920,
    mime: str | None = None,
) -> StagedMedia:
    return StagedMedia(
        r2_key="staged/test/file",
        public_url="https://cdn.example.com/staged/test/file",
        media_type=mtype,
        mime_type=mime or ("video/mp4" if mtype == MediaType.VIDEO else "image/jpeg"),
        file_size_bytes=size,
        duration_seconds=duration,
        width=width,
        height=height,
    )


def test_x_text_limits_and_optional_media() -> None:
    ok = validate_post_content(Platform.X, "Hello X!" * 10)
    assert ok.valid is True
    assert ok.character_limit == 280

    too_long = validate_post_content(Platform.X, "a" * 281)
    assert too_long.valid is False
    assert any("281/280" in e for e in too_long.errors)

    big_img = _media(MediaType.IMAGE, size=6 * MB, duration=None)
    assert validate_post_content(Platform.X, "pic", media=big_img).valid is False

    ok_gif = _media(MediaType.IMAGE, size=10 * MB, duration=None, mime="image/gif")
    assert validate_post_content(Platform.X, "gif", media=ok_gif).valid is True


def test_linkedin_limits() -> None:
    assert validate_post_content(Platform.LINKEDIN, "x" * 3000).valid is True
    assert validate_post_content(Platform.LINKEDIN, "x" * 3001).valid is False
    assert validate_post_content(Platform.LINKEDIN, "").valid is False


def test_instagram_requires_media_and_checks_ratio() -> None:
    no_media = validate_post_content(Platform.INSTAGRAM, "caption")
    assert no_media.valid is False

    bad_ratio = _media(MediaType.IMAGE, width=1000, height=2000, duration=None)  # 0.5 < 0.8
    assert validate_post_content(Platform.INSTAGRAM, "hi", media=bad_ratio).valid is False

    good_img = _media(MediaType.IMAGE, width=1080, height=1080, duration=None)
    assert validate_post_content(Platform.INSTAGRAM, "hi", media=good_img).valid is True

    short_vid = _media(MediaType.VIDEO, duration=1.5)
    assert validate_post_content(Platform.INSTAGRAM, "reel", media=short_vid).valid is False

    landscape_vid = _media(MediaType.VIDEO, width=1920, height=1080, duration=20.0)
    res = validate_post_content(Platform.INSTAGRAM, "reel", media=landscape_vid)
    assert res.valid is True
    assert any("9:16" in w for w in res.warnings)


def test_tiktok_supports_video_and_verified_domain_photo_media() -> None:
    assert validate_post_content(Platform.TIKTOK, "hi").valid is False
    ok_video = validate_post_content(
        Platform.TIKTOK, "hi", media=_media(MediaType.VIDEO, duration=15.0)
    )
    assert ok_video.valid is True

    ok_photo = _media(MediaType.IMAGE, duration=None, width=1080, height=1080)
    assert validate_post_content(Platform.TIKTOK, "photo", media=ok_photo).valid is True

    unsupported_photo = _media(
        MediaType.IMAGE, duration=None, width=1080, height=1080, mime="image/png"
    )
    assert validate_post_content(Platform.TIKTOK, "photo", media=unsupported_photo).valid is False

    oversized_photo = _media(
        MediaType.IMAGE, size=21 * MB, duration=None, width=1080, height=1080
    )
    assert validate_post_content(Platform.TIKTOK, "photo", media=oversized_photo).valid is False

    oversized_dimensions = _media(
        MediaType.IMAGE, duration=None, width=1200, height=1080
    )
    assert (
        validate_post_content(Platform.TIKTOK, "photo", media=oversized_dimensions).valid
        is False
    )


def test_youtube_requires_title_and_video() -> None:
    vid = _media(MediaType.VIDEO, duration=60.0, width=1080, height=1920)
    assert validate_post_content(Platform.YOUTUBE, "desc", media=vid, title=None).valid is False
    assert (
        validate_post_content(Platform.YOUTUBE, "desc", media=vid, title="t" * 101).valid
        is False
    )
    assert validate_post_content(Platform.YOUTUBE, "d" * 5001, media=vid, title="Ok").valid is False
    assert (
        validate_post_content(
            Platform.YOUTUBE, "desc", media=_media(MediaType.IMAGE, duration=None), title="Ok"
        ).valid
        is False
    )

    short_res = validate_post_content(Platform.YOUTUBE, "desc", media=vid, title="My Short")
    assert short_res.valid is True
    assert any("Short" in w for w in short_res.warnings)

"""Social platform adapter registry."""

from __future__ import annotations

import httpx

from src.adapters.base import BaseSocialAdapter
from src.adapters.instagram import InstagramAdapter
from src.adapters.linkedin import LinkedInAdapter
from src.adapters.tiktok import TikTokAdapter
from src.adapters.x_twitter import XTwitterAdapter
from src.adapters.youtube import YouTubeAdapter
from src.config import Settings
from src.db import Platform

ADAPTER_CLASSES: dict[Platform, type[BaseSocialAdapter]] = {
    Platform.YOUTUBE: YouTubeAdapter,
    Platform.TIKTOK: TikTokAdapter,
    Platform.INSTAGRAM: InstagramAdapter,
    Platform.X: XTwitterAdapter,
    Platform.LINKEDIN: LinkedInAdapter,
}


def get_adapter(
    platform: Platform | str,
    settings: Settings,
    transport: httpx.AsyncBaseTransport | None = None,
) -> BaseSocialAdapter:
    plat = platform if isinstance(platform, Platform) else Platform(platform.lower())
    cls = ADAPTER_CLASSES.get(plat)
    if cls is None:
        raise ValueError(f"Unsupported platform: {platform}")
    return cls(settings=settings, transport=transport)

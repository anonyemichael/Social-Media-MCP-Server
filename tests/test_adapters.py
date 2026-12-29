"""Mocked HTTPX tests for all 5 social platform adapters."""

from __future__ import annotations

import uuid

import httpx
import pytest
import respx

from src.adapters.base import (
    PermanentPublishError,
    PublishOutcomeUnknown,
    TransientPublishError,
    raise_for_platform_response,
)
from src.adapters.instagram import InstagramAdapter
from src.adapters.linkedin import LinkedInAdapter
from src.adapters.tiktok import TikTokAdapter
from src.adapters.x_twitter import XTwitterAdapter
from src.adapters.youtube import YouTubeAdapter
from src.config import Settings
from src.db import Platform, PostQueue, QueueStatus, SocialAccount, StagedMedia, utcnow
from tests.conftest import FakeStorage


def _make_post(
    acct: SocialAccount,
    media: StagedMedia | None,
    caption: str = "Hello!",
    title: str | None = None,
) -> PostQueue:
    return PostQueue(
        id=uuid.uuid4(),
        account_id=acct.id,
        platform=acct.platform.value,
        title=title,
        caption=caption,
        media_id=media.id if media else None,
        scheduled_for_utc=utcnow(),
        status=QueueStatus.PUBLISHING,
    )


@pytest.mark.asyncio
async def test_youtube_resumable_upload(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_video: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    acct = seeded_accounts[Platform.YOUTUBE]
    post = _make_post(acct, sample_video, caption="My YT desc", title="My YT Title")
    adapter = YouTubeAdapter(test_settings)
    upload_uri = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=abc"

    with respx.mock:
        respx.post("https://www.googleapis.com/upload/youtube/v3/videos").mock(
            return_value=httpx.Response(200, headers={"Location": upload_uri})
        )
        respx.put(upload_uri).mock(return_value=httpx.Response(200, json={"id": "yt_vid_123"}))
        res = await adapter.publish("tok", acct, post, sample_video, fake_storage)

    assert res.platform_post_id == "yt_vid_123"
    assert res.published_url == "https://www.youtube.com/watch?v=yt_vid_123"


@pytest.mark.asyncio
async def test_tiktok_file_upload_and_poll(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_video: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    acct = seeded_accounts[Platform.TIKTOK]
    post = _make_post(acct, sample_video, caption="TikTok demo")
    adapter = TikTokAdapter(test_settings)

    with respx.mock:
        respx.post("https://open.tiktokapis.com/v2/post/publish/video/init/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "error": {"code": "ok"},
                    "data": {
                        "publish_id": "pub_123",
                        "upload_url": "https://open-upload.tiktokapis.com/video/123",
                    },
                },
            )
        )
        respx.put("https://open-upload.tiktokapis.com/video/123").mock(
            return_value=httpx.Response(201)
        )
        respx.post("https://open.tiktokapis.com/v2/post/publish/status/fetch/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "status": "PUBLISH_COMPLETE",
                        "publicaly_available_post_id": ["777888"],
                    }
                },
            )
        )
        res = await adapter.publish("tok", acct, post, sample_video, fake_storage)

    assert res.platform_post_id == "777888"
    assert res.published_url == f"https://www.tiktok.com/{acct.handle}/video/777888"


@pytest.mark.asyncio
async def test_instagram_container_poll_and_publish(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_image: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    acct = seeded_accounts[Platform.INSTAGRAM]
    post = _make_post(acct, sample_image, caption="IG post")
    adapter = InstagramAdapter(test_settings)
    base = f"https://graph.facebook.com/{test_settings.meta_graph_api_version}"

    with respx.mock:
        respx.post(f"{base}/{acct.platform_user_id}/media").mock(
            return_value=httpx.Response(200, json={"id": "cont_1"})
        )
        respx.get(f"{base}/cont_1").mock(
            return_value=httpx.Response(200, json={"status_code": "FINISHED"})
        )
        respx.post(f"{base}/{acct.platform_user_id}/media_publish").mock(
            return_value=httpx.Response(200, json={"id": "ig_post_99"})
        )
        respx.get(f"{base}/ig_post_99").mock(
            return_value=httpx.Response(200, json={"permalink": "https://instagram.com/p/abc"})
        )
        res = await adapter.publish("tok", acct, post, sample_image, fake_storage)

    assert res.platform_post_id == "ig_post_99"
    assert res.published_url == "https://instagram.com/p/abc"


@pytest.mark.asyncio
async def test_x_v2_chunked_media_upload_and_tweet(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_video: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    acct = seeded_accounts[Platform.X]
    post = _make_post(acct, sample_video, caption="Tweet with video")
    adapter = XTwitterAdapter(test_settings)
    assert "media.write" in adapter.scopes

    with respx.mock:
        respx.post("https://api.x.com/2/media/upload/initialize").mock(
            return_value=httpx.Response(200, json={"data": {"id": "media_42"}})
        )
        respx.post("https://api.x.com/2/media/upload/media_42/append").mock(
            return_value=httpx.Response(204)
        )
        respx.post("https://api.x.com/2/media/upload/media_42/finalize").mock(
            return_value=httpx.Response(
                200, json={"data": {"processing_info": {"state": "in_progress"}}}
            )
        )
        respx.get("https://api.x.com/2/media/upload").mock(
            return_value=httpx.Response(
                200, json={"data": {"processing_info": {"state": "succeeded"}}}
            )
        )
        respx.post("https://api.x.com/2/tweets").mock(
            return_value=httpx.Response(201, json={"data": {"id": "tweet_101"}})
        )
        res = await adapter.publish("tok", acct, post, sample_video, fake_storage)

    assert res.platform_post_id == "tweet_101"
    assert res.published_url == f"https://x.com/{acct.handle.lstrip('@')}/status/tweet_101"


@pytest.mark.asyncio
async def test_linkedin_headers_image_and_post(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_image: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    acct = seeded_accounts[Platform.LINKEDIN]
    post = _make_post(acct, sample_image, caption="LinkedIn update", title="Slide")
    adapter = LinkedInAdapter(test_settings)
    seen_headers: dict[str, str] = {}

    def capture_post(request: httpx.Request) -> httpx.Response:
        seen_headers["linkedin-version"] = request.headers.get("linkedin-version", "")
        seen_headers["x-restli-protocol-version"] = request.headers.get(
            "x-restli-protocol-version", ""
        )
        return httpx.Response(201, headers={"x-restli-id": "urn:li:share:555"})

    with respx.mock:
        respx.post("https://api.linkedin.com/rest/images").mock(
            return_value=httpx.Response(
                200,
                json={
                    "value": {
                        "uploadUrl": "https://upload.linkedin.com/img/1",
                        "image": "urn:li:image:1",
                    }
                },
            )
        )
        respx.put("https://upload.linkedin.com/img/1").mock(return_value=httpx.Response(201))
        respx.post("https://api.linkedin.com/rest/posts").mock(side_effect=capture_post)
        res = await adapter.publish("tok", acct, post, sample_image, fake_storage)

    assert seen_headers["linkedin-version"] == test_settings.linkedin_api_version
    assert seen_headers["x-restli-protocol-version"] == "2.0.0"
    assert res.platform_post_id == "urn:li:share:555"


def test_platform_retry_after_and_timeout_classification() -> None:
    response = httpx.Response(429, headers={"Retry-After": "90"})
    with pytest.raises(TransientPublishError) as exc_info:
        raise_for_platform_response(response, "X publish")
    assert exc_info.value.retry_after_seconds == 90
    assert exc_info.value.status_code == 429

    with pytest.raises(TransientPublishError):
        raise_for_platform_response(httpx.Response(408), "X publish")

    with pytest.raises(PermanentPublishError):
        raise_for_platform_response(httpx.Response(403), "X publish")


    with pytest.raises(PublishOutcomeUnknown):
        raise_for_platform_response(
            httpx.Response(503),
            "X create tweet",
            ambiguous_on_server_error=True,
        )

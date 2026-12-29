"""Mocked HTTPX tests for all 5 social platform adapters."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from urllib.parse import parse_qs

import httpx
import pytest
import respx

from src.adapters.base import (
    PermanentPublishError,
    PublishOutcomeUnknown,
    TokenRefreshError,
    TransientPublishError,
    raise_for_platform_response,
)
from src.adapters.instagram import InstagramAdapter
from src.adapters.linkedin import LinkedInAdapter
from src.adapters.tiktok import TikTokAdapter
from src.adapters.x_twitter import XTwitterAdapter
from src.adapters.youtube import YouTubeAdapter
from src.config import Settings
from src.db import (
    MediaType,
    Platform,
    PostQueue,
    QueueStatus,
    SocialAccount,
    StagedMedia,
    get_session,
    utcnow,
)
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
    init_metadata: dict[str, object] = {}

    def capture_init(request: httpx.Request) -> httpx.Response:
        init_metadata.update(json.loads(request.content))
        return httpx.Response(200, headers={"Location": upload_uri})

    with respx.mock:
        respx.post("https://www.googleapis.com/upload/youtube/v3/videos").mock(
            side_effect=capture_init
        )
        respx.put(upload_uri).mock(return_value=httpx.Response(200, json={"id": "yt_vid_123"}))
        res = await adapter.publish("tok", acct, post, sample_video, fake_storage)

    assert res.platform_post_id == "yt_vid_123"
    assert res.published_url == "https://www.youtube.com/watch?v=yt_vid_123"
    assert "selfDeclaredMadeForKids" not in init_metadata["status"]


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
        respx.post("https://open.tiktokapis.com/v2/post/publish/creator_info/query/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "privacy_level_options": ["SELF_ONLY", "PUBLIC_TO_EVERYONE"],
                        "max_video_post_duration_sec": 300,
                        "creator_username": "creator_name",
                    },
                    "error": {"code": "ok", "message": ""},
                },
            )
        )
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
    assert res.published_url == "https://www.tiktok.com/@creator_name/video/777888"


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
    assert "pages_read_engagement" in adapter.scopes
    base = f"https://graph.facebook.com/{test_settings.meta_graph_api_version}"
    assert test_settings.meta_graph_api_version == "v27.0"
    seen_auth_params: dict[str, str] = {}

    def capture_container(request: httpx.Request) -> httpx.Response:
        seen_auth_params.update(
            {key: values[0] for key, values in parse_qs(request.content.decode()).items()}
        )
        return httpx.Response(200, json={"id": "cont_1"})

    with respx.mock:
        respx.post(f"{base}/{acct.platform_user_id}/media").mock(
            side_effect=capture_container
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
    expected_proof = hmac.new(
        test_settings.meta_app_secret.encode("utf-8"),
        b"tok",
        hashlib.sha256,
    ).hexdigest()
    assert seen_auth_params["appsecret_proof"] == expected_proof
    assert seen_auth_params["access_token"] == "tok"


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

    assert test_settings.linkedin_api_version == "202611"
    assert seen_headers["linkedin-version"] == "202611"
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


def test_provider_json_errors_are_classified_without_leaking_messages() -> None:
    response = httpx.Response(
        200,
        json={"error": {"code": "rate_limit_exceeded", "message": "private provider detail"}},
    )
    with pytest.raises(TransientPublishError) as transient:
        raise_for_platform_response(response, "TikTok creator info")
    assert "private provider detail" not in str(transient.value)

    response = httpx.Response(
        200,
        json={"error": {"code": "scope_not_authorized", "message": "private provider detail"}},
    )
    with pytest.raises(PermanentPublishError) as permanent:
        raise_for_platform_response(response, "TikTok creator info")
    assert "private provider detail" not in str(permanent.value)

    meta_permission_error = httpx.Response(
        200,
        json={"error": {"code": 200, "message": "permission denied"}},
    )
    with pytest.raises(PermanentPublishError):
        raise_for_platform_response(meta_permission_error, "Instagram account lookup")

    expired_meta_token = httpx.Response(
        200,
        json={"error": {"code": 190, "message": "invalid access token"}},
    )
    with pytest.raises(TokenRefreshError):
        raise_for_platform_response(expired_meta_token, "Instagram account lookup")


@pytest.mark.asyncio
async def test_tiktok_photo_direct_post_uses_verified_domain_and_creator_options(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    fake_storage: FakeStorage,
) -> None:
    settings = test_settings.model_copy(
        update={
            "tiktok_upload_mode": "PULL_FROM_URL",
            "tiktok_verified_domain": "cdn.example.com",
            "tiktok_privacy_level": "SELF_ONLY",
        }
    )
    photo_key = "staged/image/sample.jpg"
    photo_url = fake_storage.upload_bytes(photo_key, b"fake-jpeg-bytes", "image/jpeg")
    with get_session() as session:
        photo_media = StagedMedia(
            r2_key=photo_key,
            public_url=photo_url,
            media_type=MediaType.IMAGE,
            mime_type="image/jpeg",
            file_size_bytes=15,
            duration_seconds=None,
            width=1080,
            height=1080,
        )
        session.add(photo_media)
        session.flush()
    account = seeded_accounts[Platform.TIKTOK]
    post = _make_post(account, photo_media, caption="Photo from the campaign")
    adapter = TikTokAdapter(settings)
    init_payload: dict[str, object] = {}

    def capture_init(request: httpx.Request) -> httpx.Response:
        init_payload.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={"data": {"publish_id": "photo_pub_1"}, "error": {"code": "ok"}},
        )

    with respx.mock:
        respx.post("https://open.tiktokapis.com/v2/post/publish/creator_info/query/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "privacy_level_options": ["SELF_ONLY"],
                        "creator_username": "creator_name",
                    },
                    "error": {"code": "ok"},
                },
            )
        )
        respx.post("https://open.tiktokapis.com/v2/post/publish/content/init/").mock(
            side_effect=capture_init
        )
        respx.post("https://open.tiktokapis.com/v2/post/publish/status/fetch/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "status": "PUBLISH_COMPLETE",
                        "publicaly_available_post_id": ["photo_123"],
                    }
                },
            )
        )
        result = await adapter.publish("tok", account, post, photo_media, fake_storage)

    assert result.platform_post_id == "photo_123"
    assert result.published_url == (
        "https://www.tiktok.com/@creator_name/photo/photo_123"
    )
    assert init_payload["post_mode"] == "DIRECT_POST"
    assert init_payload["media_type"] == "PHOTO"
    assert init_payload["source_info"]["photo_images"] == [
        "https://cdn.example.com/staged/image/sample.jpg"
    ]


@pytest.mark.asyncio
async def test_tiktok_rejects_privacy_level_not_allowed_by_creator(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_video: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    account = seeded_accounts[Platform.TIKTOK]
    post = _make_post(account, sample_video)
    adapter = TikTokAdapter(test_settings)

    with respx.mock:
        respx.post("https://open.tiktokapis.com/v2/post/publish/creator_info/query/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {"privacy_level_options": ["PUBLIC_TO_EVERYONE"]},
                    "error": {"code": "ok"},
                },
            )
        )
        with pytest.raises(PermanentPublishError, match="not available"):
            await adapter.publish("tok", account, post, sample_video, fake_storage)


@pytest.mark.asyncio
async def test_tiktok_video_chunk_upload_obeys_chunk_protocol(
    test_settings: Settings,
) -> None:
    adapter = TikTokAdapter(test_settings)
    total_size = 65 * 1024 * 1024
    data = b"x" * total_size
    observed: list[tuple[int, str, int]] = []

    def capture_chunk(request: httpx.Request) -> httpx.Response:
        content_range = request.headers["content-range"]
        content_length = int(request.headers["content-length"])
        observed.append((content_length, content_range, len(request.content)))
        final_chunk = content_range.split("-")[1].split("/")[0] == str(total_size - 1)
        return httpx.Response(201 if final_chunk else 206)

    with respx.mock:
        respx.put("https://open-upload.tiktokapis.com/video/upload").mock(
            side_effect=capture_chunk
        )
        async with adapter._client(timeout=180.0) as client:
            await adapter._upload_video_chunks(
                client,
                "https://open-upload.tiktokapis.com/video/upload",
                data,
                "video/mp4",
            )

    assert len(observed) == 6
    assert sum(item[0] for item in observed) == total_size
    assert all(item[0] == item[2] for item in observed)
    assert observed[-1][0] == 15 * 1024 * 1024


@pytest.mark.asyncio
async def test_tiktok_oauth_requests_only_basic_profile_fields(
    test_settings: Settings,
) -> None:
    adapter = TikTokAdapter(test_settings)
    assert "video.publish" in adapter.scopes
    assert "video.upload" not in adapter.scopes
    assert "user.info.profile" not in adapter.scopes

    with respx.mock:
        respx.post("https://open.tiktokapis.com/v2/oauth/token/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "access",
                    "refresh_token": "refresh",
                    "open_id": "open_123",
                    "expires_in": 86400,
                },
            )
        )
        user_info = respx.get("https://open.tiktokapis.com/v2/user/info/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {"user": {"open_id": "open_123", "display_name": "Creator"}},
                    "error": {"code": "ok"},
                },
            )
        )
        account = await adapter.exchange_code(
            "authorization-code",
            "pkce-verifier",
            "https://example.com/connect/tiktok/callback",
        )

    assert account.platform_user_id == "open_123"
    assert account.handle == "Creator"
    assert user_info.calls[0].request.url.params["fields"] == "open_id,display_name"


def test_unauthorized_platform_response_requires_reconnection() -> None:
    with pytest.raises(TokenRefreshError, match="reconnect"):
        raise_for_platform_response(httpx.Response(401), "X user lookup")


@pytest.mark.asyncio
async def test_tiktok_draft_inbox_status_is_not_reported_as_published(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_video: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    account = seeded_accounts[Platform.TIKTOK]
    post = _make_post(account, sample_video)
    adapter = TikTokAdapter(test_settings)

    with respx.mock:
        respx.post("https://open.tiktokapis.com/v2/post/publish/creator_info/query/").mock(
            return_value=httpx.Response(
                200,
                json={"data": {"privacy_level_options": ["SELF_ONLY"]}, "error": {"code": "ok"}},
            )
        )
        respx.post("https://open.tiktokapis.com/v2/post/publish/video/init/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "publish_id": "draft_pub_1",
                        "upload_url": "https://open-upload.tiktokapis.com/video/draft",
                    },
                    "error": {"code": "ok"},
                },
            )
        )
        respx.put("https://open-upload.tiktokapis.com/video/draft").mock(
            return_value=httpx.Response(201)
        )
        respx.post("https://open.tiktokapis.com/v2/post/publish/status/fetch/").mock(
            return_value=httpx.Response(
                200,
                json={"data": {"status": "SEND_TO_USER_INBOX"}},
            )
        )
        with pytest.raises(PermanentPublishError, match="SEND_TO_USER_INBOX"):
            await adapter.publish("tok", account, post, sample_video, fake_storage)


@pytest.mark.asyncio
async def test_tiktok_pull_from_url_requires_the_configured_verified_domain(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_video: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    settings = test_settings.model_copy(update={"tiktok_upload_mode": "PULL_FROM_URL"})
    account = seeded_accounts[Platform.TIKTOK]
    post = _make_post(account, sample_video)
    adapter = TikTokAdapter(settings)

    with respx.mock:
        respx.post("https://open.tiktokapis.com/v2/post/publish/creator_info/query/").mock(
            return_value=httpx.Response(
                200,
                json={"data": {"privacy_level_options": ["SELF_ONLY"]}, "error": {"code": "ok"}},
            )
        )
        with pytest.raises(PermanentPublishError, match="verified domain"):
            await adapter.publish("tok", account, post, sample_video, fake_storage)


@pytest.mark.asyncio
async def test_youtube_resumable_upload_resumes_from_acknowledged_byte_range(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.adapters import youtube as youtube_module

    monkeypatch.setattr(youtube_module, "UPLOAD_CHUNK_SIZE", 16)
    adapter = YouTubeAdapter(test_settings)
    upload_uri = "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=resumable"
    file_bytes = b"abcdefghijklmnopqrstuvwxyz"
    seen_ranges: list[str] = []

    def capture_chunk(request: httpx.Request) -> httpx.Response:
        seen_ranges.append(request.headers["content-range"])
        if len(seen_ranges) == 1:
            assert request.content == file_bytes[:16]
            return httpx.Response(308, headers={"Range": "bytes=0-15"})
        assert request.content == file_bytes[16:]
        return httpx.Response(201, json={"id": "resumed_video_1"})

    with respx.mock:
        respx.put(upload_uri).mock(side_effect=capture_chunk)
        async with adapter._client(timeout=180.0) as client:
            response = await adapter._upload_resumable(
                client,
                upload_uri,
                "access-token",
                file_bytes,
                "video/mp4",
            )

    assert seen_ranges == ["bytes 0-15/26", "bytes 16-25/26"]
    assert response.json()["id"] == "resumed_video_1"


@pytest.mark.asyncio
async def test_x_small_image_uses_single_request_media_upload(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_image: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    account = seeded_accounts[Platform.X]
    post = _make_post(account, sample_image, caption="Image post")
    adapter = XTwitterAdapter(test_settings)
    sample_image.mime_type = "image/jpeg"

    with respx.mock:
        image_upload = respx.post("https://api.x.com/2/media/upload").mock(
            return_value=httpx.Response(200, json={"data": {"id": "image_media_1"}})
        )
        respx.post("https://api.x.com/2/tweets").mock(
            return_value=httpx.Response(201, json={"data": {"id": "image_tweet_1"}})
        )
        result = await adapter.publish("tok", account, post, sample_image, fake_storage)

    assert image_upload.called
    assert result.platform_post_id == "image_tweet_1"


@pytest.mark.asyncio
async def test_linkedin_video_upload_requires_etag_for_every_part(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_video: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    account = seeded_accounts[Platform.LINKEDIN]
    adapter = LinkedInAdapter(test_settings)
    author_urn = adapter._author_urn(account)

    with respx.mock:
        respx.post("https://api.linkedin.com/rest/videos?action=initializeUpload").mock(
            return_value=httpx.Response(
                200,
                json={
                    "value": {
                        "video": "urn:li:video:123",
                        "uploadToken": "upload-token",
                        "uploadInstructions": [
                            {
                                "firstByte": 0,
                                "lastByte": sample_video.file_size_bytes - 1,
                                "uploadUrl": "https://upload.linkedin.com/video/part/1",
                            }
                        ],
                    }
                },
            )
        )
        respx.put("https://upload.linkedin.com/video/part/1").mock(
            return_value=httpx.Response(201)
        )
        with pytest.raises(TransientPublishError, match="ETag"):
            await adapter._upload_video("tok", author_urn, sample_video, fake_storage)


def test_linkedin_rejects_untrusted_upload_hosts() -> None:
    with pytest.raises(PermanentPublishError, match="invalid media upload URL"):
        LinkedInAdapter._validated_upload_url("https://evil.example/upload")


@pytest.mark.asyncio
async def test_youtube_rejects_untrusted_resumable_upload_location(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_video: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    account = seeded_accounts[Platform.YOUTUBE]
    post = _make_post(account, sample_video, title="Video")
    adapter = YouTubeAdapter(test_settings)

    with respx.mock:
        respx.post("https://www.googleapis.com/upload/youtube/v3/videos").mock(
            return_value=httpx.Response(
                200,
                headers={"Location": "https://evil.example/upload?token=bad"},
            )
        )
        with pytest.raises(PermanentPublishError, match="invalid resumable upload URL"):
            await adapter.publish("tok", account, post, sample_video, fake_storage)


@pytest.mark.asyncio
async def test_tiktok_rejects_untrusted_binary_upload_location(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_video: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    account = seeded_accounts[Platform.TIKTOK]
    post = _make_post(account, sample_video)
    adapter = TikTokAdapter(test_settings)

    with respx.mock:
        respx.post("https://open.tiktokapis.com/v2/post/publish/creator_info/query/").mock(
            return_value=httpx.Response(
                200,
                json={"data": {"privacy_level_options": ["SELF_ONLY"]}, "error": {"code": "ok"}},
            )
        )
        respx.post("https://open.tiktokapis.com/v2/post/publish/video/init/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "publish_id": "bad_upload",
                        "upload_url": "https://open-upload.tiktokapis.com.evil.example/video",
                    },
                    "error": {"code": "ok"},
                },
            )
        )
        with pytest.raises(PermanentPublishError, match="invalid video upload URL"):
            await adapter.publish("tok", account, post, sample_video, fake_storage)


@pytest.mark.asyncio
async def test_tiktok_direct_post_respects_creator_interaction_restrictions(
    test_settings: Settings,
    seeded_accounts: dict[Platform, SocialAccount],
    sample_video: StagedMedia,
    fake_storage: FakeStorage,
) -> None:
    account = seeded_accounts[Platform.TIKTOK]
    post = _make_post(account, sample_video, caption="Respect creator controls")
    adapter = TikTokAdapter(test_settings)
    init_payload: dict[str, object] = {}

    def capture_init(request: httpx.Request) -> httpx.Response:
        init_payload.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "data": {
                    "publish_id": "restricted_creator_post",
                    "upload_url": "https://open-upload.tiktokapis.com/video/restricted",
                },
                "error": {"code": "ok"},
            },
        )

    with respx.mock:
        respx.post("https://open.tiktokapis.com/v2/post/publish/creator_info/query/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "privacy_level_options": ["SELF_ONLY"],
                        "max_video_post_duration_sec": 300,
                        "comment_disabled": True,
                        "duet_disabled": True,
                        "stitch_disabled": True,
                    },
                    "error": {"code": "ok"},
                },
            )
        )
        respx.post("https://open.tiktokapis.com/v2/post/publish/video/init/").mock(
            side_effect=capture_init
        )
        respx.put("https://open-upload.tiktokapis.com/video/restricted").mock(
            return_value=httpx.Response(201)
        )
        respx.post("https://open.tiktokapis.com/v2/post/publish/status/fetch/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "status": "PUBLISH_COMPLETE",
                        "publicly_available_post_id": ["restricted_123"],
                    },
                    "error": {"code": "ok"},
                },
            )
        )
        result = await adapter.publish("tok", account, post, sample_video, fake_storage)

    post_info = init_payload["post_info"]
    assert post_info["privacy_level"] == "SELF_ONLY"
    assert post_info["disable_comment"] is True
    assert post_info["disable_duet"] is True
    assert post_info["disable_stitch"] is True
    assert result.platform_post_id == "restricted_123"


def test_platform_scopes_do_not_claim_unimplemented_capabilities(
    test_settings: Settings,
) -> None:
    instagram = InstagramAdapter(test_settings)
    linkedin = LinkedInAdapter(test_settings)

    # Facebook Login remains the active Instagram flow; Instagram Login is not
    # silently substituted because it uses a separate product and token model.
    assert "instagram_content_publish" in instagram.scopes
    assert "instagram_business_content_publishing" not in instagram.scopes

    # Organization publishing is not advertised until the app has the approved
    # organization scope and the UI can select an authorized organization.
    assert "w_member_social" in linkedin.scopes
    assert "w_organization_social" not in linkedin.scopes


def test_provider_compliance_errors_have_actionable_messages() -> None:
    missing_scope = httpx.Response(
        200,
        json={"error": {"code": "scope_not_authorized", "message": "missing scope"}},
    )
    with pytest.raises(PermanentPublishError, match="required platform permission"):
        raise_for_platform_response(missing_scope, "TikTok Direct Post")

    unaudited = httpx.Response(
        200,
        json={
            "error": {
                "code": "unaudited_client_can_only_post_to_private_accounts",
                "message": "audit pending",
            }
        },
    )
    with pytest.raises(PermanentPublishError, match="restricted.*private visibility"):
        raise_for_platform_response(unaudited, "TikTok Direct Post")

    denied = httpx.Response(403)
    with pytest.raises(PermanentPublishError, match="API product.*approved scopes"):
        raise_for_platform_response(denied, "LinkedIn create post")

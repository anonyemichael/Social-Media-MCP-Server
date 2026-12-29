"""TikTok Content Posting API v2 adapter (FILE_UPLOAD and PULL_FROM_URL)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode, urlparse

from src.adapters.base import (
    AccountAuthResult,
    BaseSocialAdapter,
    PermanentPublishError,
    PublishOutcomeUnknown,
    PublishResult,
    RefreshedTokens,
    TransientPublishError,
    poll_until_ready,
    raise_for_platform_response,
)
from src.db import MediaType, Platform, PostQueue, SocialAccount, StagedMedia, utcnow
from src.storage import StorageBackend

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
USER_INFO_URL = "https://open.tiktokapis.com/v2/user/info/"
VIDEO_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"
CREATOR_INFO_URL = "https://open.tiktokapis.com/v2/post/publish/creator_info/query/"
PUBLISH_STATUS_URL = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"


class TikTokAdapter(BaseSocialAdapter):
    platform = Platform.TIKTOK
    scopes = ("user.info.basic", "video.publish", "video.list")

    def build_auth_url(self, state: str, code_challenge: str, redirect_uri: str) -> str:
        params = {
            "client_key": self.settings.tiktok_client_key,
            "scope": ",".join(self.scopes),
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    async def exchange_code(
        self, code: str, code_verifier: str, redirect_uri: str
    ) -> AccountAuthResult:
        async with self._client() as client:
            tok_resp = await client.post(
                TOKEN_URL,
                data={
                    "client_key": self.settings.tiktok_client_key,
                    "client_secret": self.settings.tiktok_client_secret,
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect_uri,
                    "code_verifier": code_verifier,
                },
            )
            raise_for_platform_response(tok_resp, "TikTok OAuth token exchange")
            tok = tok_resp.json()
            access_token = tok["access_token"]
            open_id = tok.get("open_id", "")

            info_resp = await client.get(
                USER_INFO_URL,
                params={"fields": "open_id,display_name"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            raise_for_platform_response(info_resp, "TikTok user info")
            user = info_resp.json().get("data", {}).get("user", {})
            handle = user.get("display_name") or open_id

        expires_at = utcnow() + timedelta(seconds=int(tok.get("expires_in", 86400)))
        return AccountAuthResult(
            platform_user_id=user.get("open_id") or open_id,
            handle=handle,
            access_token=access_token,
            refresh_token=tok.get("refresh_token"),
            expires_at=expires_at,
        )

    async def refresh_access_token(self, refresh_token: str) -> RefreshedTokens:
        async with self._client() as client:
            resp = await client.post(
                TOKEN_URL,
                data={
                    "client_key": self.settings.tiktok_client_key,
                    "client_secret": self.settings.tiktok_client_secret,
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                },
            )
            raise_for_platform_response(resp, "TikTok token refresh")
            data = resp.json()
        expires_at = utcnow() + timedelta(seconds=int(data.get("expires_in", 86400)))
        return RefreshedTokens(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            expires_at=expires_at,
        )

    def _verified_media_url(self, storage: StorageBackend, media: StagedMedia) -> str:
        url = storage.get_public_or_signed_url(media.r2_key)
        parsed = urlparse(url)
        verified_domain = self.settings.tiktok_verified_domain.strip().lower().rstrip(".")
        host = (parsed.hostname or "").lower().rstrip(".")
        if (
            parsed.scheme != "https"
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or not verified_domain
            or not (host == verified_domain or host.endswith(f".{verified_domain}"))
        ):
            raise PermanentPublishError(
                "TikTok PULL_FROM_URL requires an HTTPS media URL on the app's verified domain. "
                "Use FILE_UPLOAD or configure TIKTOK_VERIFIED_DOMAIN."
            )
        return url

    async def _creator_info(self, client: object, headers: dict[str, str]) -> dict[str, object]:
        response = await client.post(CREATOR_INFO_URL, headers=headers, json={})
        raise_for_platform_response(response, "TikTok creator info")
        data = response.json().get("data", {})
        if not isinstance(data, dict):
            raise PermanentPublishError("TikTok creator info returned an invalid response.")
        privacy_options = data.get("privacy_level_options")
        if not isinstance(privacy_options, list) or not privacy_options:
            raise PermanentPublishError(
                "TikTok did not return any available privacy levels for this creator."
            )
        if self.settings.tiktok_privacy_level not in privacy_options:
            raise PermanentPublishError(
                "Configured TikTok privacy level is not available for this creator. "
                "Update TIKTOK_PRIVACY_LEVEL to one of the creator's allowed options."
            )
        return data

    async def _upload_video_chunks(
        self,
        client: object,
        upload_url: str,
        video_bytes: bytes,
        mime_type: str,
    ) -> None:
        size = len(video_bytes)
        if size <= 0:
            raise PermanentPublishError("TikTok cannot upload an empty video.")
        chunk_size = size if size <= 64 * 1024 * 1024 else 10 * 1024 * 1024
        chunk_count = size // chunk_size
        for chunk_index in range(chunk_count):
            offset = chunk_index * chunk_size
            end_exclusive = size if chunk_index == chunk_count - 1 else offset + chunk_size
            chunk = video_bytes[offset:end_exclusive]
            end = end_exclusive - 1
            response = await client.put(
                upload_url,
                headers={
                    "Content-Type": mime_type,
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end}/{size}",
                },
                content=chunk,
            )
            raise_for_platform_response(
                response,
                "TikTok video binary upload",
                ambiguous_on_server_error=end == size - 1,
            )
            expected_status = 201 if end == size - 1 else 206
            if response.status_code != expected_status:
                raise TransientPublishError(
                    "TikTok acknowledged an unexpected video chunk status; "
                    "upload progress is uncertain."
                )

    async def publish(
        self,
        access_token: str,
        account: SocialAccount,
        post: PostQueue,
        media: StagedMedia | None,
        storage: StorageBackend,
    ) -> PublishResult:
        if media is None:
            raise PermanentPublishError("TikTok requires staged video or photo media.")

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        }
        mode = self.settings.tiktok_upload_mode
        temp_path: Path | None = None

        try:
            async with self._client(timeout=180.0) as client:
                creator = await self._creator_info(client, headers)
                if (
                    media.media_type == MediaType.VIDEO
                    and media.duration_seconds is not None
                    and creator.get("max_video_post_duration_sec") is not None
                    and media.duration_seconds > float(creator["max_video_post_duration_sec"])
                ):
                    raise PermanentPublishError(
                        "Video exceeds the maximum duration allowed by this TikTok creator account."
                    )

                if media.media_type == MediaType.VIDEO:
                    if media.mime_type not in {
                        "video/mp4",
                        "video/quicktime",
                        "video/webm",
                    }:
                        raise PermanentPublishError(
                            "TikTok video uploads support MP4, QuickTime MOV, or WebM."
                        )
                    if media.file_size_bytes > 4 * 1024 * 1024 * 1024:
                        raise PermanentPublishError("TikTok videos must not exceed 4 GB.")

                if media.media_type == MediaType.IMAGE:
                    if media.width and media.width > 1080 or media.height and media.height > 1080:
                        raise PermanentPublishError(
                            "TikTok photo dimensions must not exceed 1080 pixels."
                        )
                    if mode != "PULL_FROM_URL":
                        raise PermanentPublishError(
                            "TikTok photo posts require PULL_FROM_URL and a verified media domain."
                        )
                    if media.mime_type not in {"image/jpeg", "image/webp"}:
                        raise PermanentPublishError(
                            "TikTok photo posts support JPEG or WebP images."
                        )
                    if media.file_size_bytes > 20 * 1024 * 1024:
                        raise PermanentPublishError("TikTok photos must not exceed 20 MB.")
                    photo_url = self._verified_media_url(storage, media)
                    init_payload = {
                        "post_info": {
                            "title": (post.title or post.caption)[:90],
                            "description": post.caption[:2200],
                            "privacy_level": self.settings.tiktok_privacy_level,
                            "disable_comment": bool(creator.get("comment_disabled", False)),
                        },
                        "source_info": {
                            "source": "PULL_FROM_URL",
                            "photo_images": [photo_url],
                            "photo_cover_index": 0,
                        },
                        "post_mode": "DIRECT_POST",
                        "media_type": "PHOTO",
                    }
                    init_endpoint = "https://open.tiktokapis.com/v2/post/publish/content/init/"
                elif media.media_type == MediaType.VIDEO:
                    if mode == "PULL_FROM_URL":
                        source_info: dict[str, object] = {
                            "source": "PULL_FROM_URL",
                            "video_url": self._verified_media_url(storage, media),
                        }
                        video_bytes = b""
                    else:
                        temp_path = storage.download_to_temp(media.r2_key)
                        video_bytes = temp_path.read_bytes()
                        if len(video_bytes) <= 0:
                            raise PermanentPublishError("TikTok cannot upload an empty video.")
                        if len(video_bytes) > 4 * 1024 * 1024 * 1024:
                            raise PermanentPublishError("TikTok videos must not exceed 4 GB.")
                        chunk_size = (
                            len(video_bytes)
                            if len(video_bytes) <= 64 * 1024 * 1024
                            else 10 * 1024 * 1024
                        )
                        source_info = {
                            "source": "FILE_UPLOAD",
                            "video_size": len(video_bytes),
                            "chunk_size": chunk_size,
                            "total_chunk_count": len(video_bytes) // chunk_size,
                        }
                    init_payload = {
                        "post_info": {
                            "title": post.caption[:2200],
                            "privacy_level": self.settings.tiktok_privacy_level,
                            "disable_duet": bool(creator.get("duet_disabled", False)),
                            "disable_comment": bool(creator.get("comment_disabled", False)),
                            "disable_stitch": bool(creator.get("stitch_disabled", False)),
                        },
                        "source_info": source_info,
                    }
                    init_endpoint = VIDEO_INIT_URL
                else:
                    raise PermanentPublishError("TikTok media type is not supported.")

                init_resp = await client.post(
                    init_endpoint, headers=headers, json=init_payload
                )
                raise_for_platform_response(
                    init_resp, "TikTok post initialization", ambiguous_on_server_error=True
                )
                init_data = init_resp.json().get("data", {})
                publish_id = init_data.get("publish_id")
                if not publish_id:
                    raise PermanentPublishError(
                        "TikTok post initialization did not return a publish ID."
                    )

                if media.media_type == MediaType.VIDEO and mode == "FILE_UPLOAD":
                    upload_url = init_data.get("upload_url")
                    parsed_upload_url = urlparse(str(upload_url or ""))
                    if (
                        parsed_upload_url.scheme != "https"
                        or parsed_upload_url.username is not None
                        or parsed_upload_url.password is not None
                        or parsed_upload_url.port is not None
                        or (parsed_upload_url.hostname or "").lower()
                        != "open-upload.tiktokapis.com"
                    ):
                        raise PermanentPublishError(
                            "TikTok returned an invalid video upload URL."
                        )
                    await self._upload_video_chunks(
                        client, str(upload_url), video_bytes, media.mime_type
                    )

                async def check_status() -> tuple[str, dict[str, object]]:
                    st_resp = await client.post(
                        PUBLISH_STATUS_URL,
                        headers=headers,
                        json={"publish_id": publish_id},
                    )
                    raise_for_platform_response(st_resp, "TikTok publish status")
                    payload = st_resp.json()
                    status = payload.get("data", {}).get("status", "PROCESSING_UPLOAD")
                    return str(status), payload

                final_payload = await poll_until_ready(
                    check_status,
                    ready_states={"PUBLISH_COMPLETE"},
                    failed_states={"FAILED", "SEND_TO_USER_INBOX"},
                    timeout_seconds=self.settings.media_poll_timeout_seconds,
                    context="TikTok direct post",
                )

            post_data = final_payload.get("data", {})
            post_ids = (
                post_data.get("publicaly_available_post_id")
                or post_data.get("publicly_available_post_id")
                or []
            )
            resolved_id = str(post_ids[0]) if post_ids else ""
            if not resolved_id:
                raise PublishOutcomeUnknown(
                    "TikTok reported completion but did not return a public post ID."
                )
            username = str(creator.get("creator_username") or "").strip().lstrip("@")
            if not username and account.handle.startswith("@"):
                username = account.handle.lstrip("@")
            content_type = "photo" if media.media_type == MediaType.IMAGE else "video"
            content_url = (
                f"https://www.tiktok.com/@{username}/{content_type}/{resolved_id}"
                if username
                else None
            )
            return PublishResult(
                platform_post_id=resolved_id,
                published_url=content_url,
                raw_response=final_payload,
            )
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

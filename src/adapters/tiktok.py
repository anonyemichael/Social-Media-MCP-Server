"""TikTok Content Posting API v2 adapter (FILE_UPLOAD and PULL_FROM_URL)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

from src.adapters.base import (
    AccountAuthResult,
    BaseSocialAdapter,
    PermanentPublishError,
    PublishResult,
    RefreshedTokens,
    poll_until_ready,
    raise_for_platform_response,
)
from src.db import Platform, PostQueue, SocialAccount, StagedMedia, utcnow
from src.storage import StorageBackend

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
USER_INFO_URL = "https://open.tiktokapis.com/v2/user/info/"
VIDEO_INIT_URL = "https://open.tiktokapis.com/v2/post/publish/video/init/"
PUBLISH_STATUS_URL = "https://open.tiktokapis.com/v2/post/publish/status/fetch/"


class TikTokAdapter(BaseSocialAdapter):
    platform = Platform.TIKTOK
    scopes = ("user.info.basic", "video.publish", "video.upload")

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
                params={"fields": "open_id,display_name,username"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            raise_for_platform_response(info_resp, "TikTok user info")
            user = info_resp.json().get("data", {}).get("user", {})
            handle = user.get("username") or user.get("display_name") or open_id
            if handle and not handle.startswith("@") and user.get("username"):
                handle = f"@{handle}"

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

    async def publish(
        self,
        access_token: str,
        account: SocialAccount,
        post: PostQueue,
        media: StagedMedia | None,
        storage: StorageBackend,
    ) -> PublishResult:
        if media is None:
            raise PermanentPublishError("TikTok requires a staged video file.")

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        }
        mode = self.settings.tiktok_upload_mode
        temp_path: Path | None = None

        try:
            async with self._client(timeout=180.0) as client:
                if mode == "PULL_FROM_URL":
                    video_url = storage.get_public_or_signed_url(media.r2_key)
                    source_info: dict[str, object] = {
                        "source": "PULL_FROM_URL",
                        "video_url": video_url,
                    }
                    video_bytes = b""
                else:
                    temp_path = storage.download_to_temp(media.r2_key)
                    video_bytes = temp_path.read_bytes()
                    size = len(video_bytes)
                    source_info = {
                        "source": "FILE_UPLOAD",
                        "video_size": size,
                        "chunk_size": size,
                        "total_chunk_count": 1,
                    }

                init_payload = {
                    "post_info": {
                        "title": post.caption[:2200],
                        "privacy_level": self.settings.tiktok_privacy_level,
                        "disable_duet": False,
                        "disable_comment": False,
                        "disable_stitch": False,
                    },
                    "source_info": source_info,
                }
                init_resp = await client.post(VIDEO_INIT_URL, headers=headers, json=init_payload)
                raise_for_platform_response(
                    init_resp, "TikTok video init", ambiguous_on_server_error=True
                )
                init_body = init_resp.json()
                err = init_body.get("error", {})
                if err.get("code") not in (None, "ok"):
                    raise PermanentPublishError(f"TikTok init error: {err}")

                init_data = init_body.get("data", {})
                publish_id = init_data.get("publish_id")
                if not publish_id:
                    raise PermanentPublishError(f"TikTok init missing publish_id: {init_body}")

                if mode != "PULL_FROM_URL":
                    upload_url = init_data.get("upload_url")
                    if not upload_url:
                        raise PermanentPublishError(
                            f"TikTok FILE_UPLOAD init missing upload_url: {init_body}"
                        )
                    size = len(video_bytes)
                    put_resp = await client.put(
                        upload_url,
                        headers={
                            "Content-Type": media.mime_type or "video/mp4",
                            "Content-Length": str(size),
                            "Content-Range": f"bytes 0-{size - 1}/{size}",
                        },
                        content=video_bytes,
                    )
                    raise_for_platform_response(
                        put_resp, "TikTok video binary upload", ambiguous_on_server_error=True
                    )

                async def check_status() -> tuple[str, dict[str, object]]:
                    st_resp = await client.post(
                        PUBLISH_STATUS_URL,
                        headers=headers,
                        json={"publish_id": publish_id},
                    )
                    raise_for_platform_response(
                        st_resp, "TikTok publish status", ambiguous_on_server_error=True
                    )
                    payload = st_resp.json()
                    status = payload.get("data", {}).get("status", "PROCESSING_UPLOAD")
                    return str(status), payload

                final_payload = await poll_until_ready(
                    check_status,
                    ready_states={"PUBLISH_COMPLETE", "SEND_TO_USER_INBOX"},
                    failed_states={"FAILED"},
                    timeout_seconds=self.settings.media_poll_timeout_seconds,
                    context="TikTok video publish",
                )

            post_ids = final_payload.get("data", {}).get("publicaly_available_post_id") or []
            resolved_id = str(post_ids[0]) if post_ids else str(publish_id)
            url = (
                f"https://www.tiktok.com/{account.handle}/video/{resolved_id}"
                if post_ids and account.handle.startswith("@")
                else None
            )
            return PublishResult(
                platform_post_id=resolved_id,
                published_url=url,
                raw_response=final_payload,
            )
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

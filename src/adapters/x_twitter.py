"""X (Twitter) API v2 adapter using v2 chunked media upload endpoints and media.write scope."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

from src.adapters.base import (
    AccountAuthResult,
    BaseSocialAdapter,
    PermanentPublishError,
    PublishOutcomeUnknown,
    PublishResult,
    RefreshedTokens,
    poll_until_ready,
    raise_for_platform_response,
)
from src.db import MediaType, Platform, PostQueue, SocialAccount, StagedMedia, utcnow
from src.storage import StorageBackend

AUTH_URL = "https://x.com/i/oauth2/authorize"
TOKEN_URL = "https://api.x.com/2/oauth2/token"
USERS_ME_URL = "https://api.x.com/2/users/me"
TWEETS_URL = "https://api.x.com/2/tweets"
MEDIA_INIT_URL = "https://api.x.com/2/media/upload/initialize"
MEDIA_SIMPLE_UPLOAD_URL = "https://api.x.com/2/media/upload"
MEDIA_UPLOAD_URL = "https://api.x.com/2/media/upload"
CHUNK_SIZE = 4 * 1024 * 1024  # 4 MB per segment (under X 5 MB chunk limit)


class XTwitterAdapter(BaseSocialAdapter):
    platform = Platform.X
    scopes = ("tweet.read", "tweet.write", "users.read", "media.write", "offline.access")

    def build_auth_url(self, state: str, code_challenge: str, redirect_uri: str) -> str:
        params = {
            "response_type": "code",
            "client_id": self.settings.x_client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(self.scopes),
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    def _basic_auth(self) -> tuple[str, str] | None:
        if self.settings.x_client_id and self.settings.x_client_secret:
            return (self.settings.x_client_id, self.settings.x_client_secret)
        return None

    async def exchange_code(
        self, code: str, code_verifier: str, redirect_uri: str
    ) -> AccountAuthResult:
        async with self._client() as client:
            tok_resp = await client.post(
                TOKEN_URL,
                auth=self._basic_auth(),
                data={
                    "code": code,
                    "grant_type": "authorization_code",
                    "client_id": self.settings.x_client_id,
                    "redirect_uri": redirect_uri,
                    "code_verifier": code_verifier,
                },
            )
            raise_for_platform_response(tok_resp, "X OAuth token exchange")
            tok = tok_resp.json()
            access_token = tok["access_token"]

            me_resp = await client.get(
                USERS_ME_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            raise_for_platform_response(me_resp, "X user lookup")
            user = me_resp.json().get("data", {})
            username = user.get("username") or user.get("id", "unknown")

        expires_at = utcnow() + timedelta(seconds=int(tok.get("expires_in", 7200)))
        return AccountAuthResult(
            platform_user_id=str(user["id"]),
            handle=f"@{username.lstrip('@')}",
            access_token=access_token,
            refresh_token=tok.get("refresh_token"),
            expires_at=expires_at,
        )

    async def refresh_access_token(self, refresh_token: str) -> RefreshedTokens:
        async with self._client() as client:
            resp = await client.post(
                TOKEN_URL,
                auth=self._basic_auth(),
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self.settings.x_client_id,
                },
            )
            raise_for_platform_response(resp, "X token refresh")
            data = resp.json()
        expires_at = utcnow() + timedelta(seconds=int(data.get("expires_in", 7200)))
        return RefreshedTokens(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            expires_at=expires_at,
        )

    @staticmethod
    def _media_category(media: StagedMedia) -> str:
        if media.media_type == MediaType.VIDEO:
            return "tweet_video"
        if media.mime_type == "image/gif":
            return "tweet_gif"
        return "tweet_image"

    async def _upload_media(
        self, access_token: str, media: StagedMedia, storage: StorageBackend
    ) -> str:
        auth_headers = {"Authorization": f"Bearer {access_token}"}
        temp_path: Path | None = None
        try:
            temp_path = storage.download_to_temp(media.r2_key)
            raw = temp_path.read_bytes()
            async with self._client(timeout=120.0) as client:
                if media.media_type == MediaType.IMAGE and media.mime_type != "image/gif":
                    if len(raw) > 5 * 1024 * 1024:
                        raise PermanentPublishError(
                            "X single-request image uploads must not exceed 5 MB."
                        )
                    image_resp = await client.post(
                        MEDIA_SIMPLE_UPLOAD_URL,
                        headers=auth_headers,
                        data={"media_category": "tweet_image"},
                        files={"media": ("upload", raw, media.mime_type)},
                    )
                    raise_for_platform_response(image_resp, "X image upload")
                    image_data = image_resp.json()
                    image_id = (
                        image_data.get("data", {}).get("id")
                        or image_data.get("media_id_string")
                        or str(image_data.get("media_id", ""))
                    )
                    if not image_id:
                        raise PermanentPublishError(
                            "X image upload did not return a media ID."
                        )
                    return str(image_id)

                init_resp = await client.post(
                    MEDIA_INIT_URL,
                    headers={**auth_headers, "Content-Type": "application/json"},
                    json={
                        "total_bytes": len(raw),
                        "media_type": media.mime_type,
                        "media_category": self._media_category(media),
                    },
                )
                raise_for_platform_response(init_resp, "X media initialize")
                init_data = init_resp.json()
                media_id = (
                    init_data.get("data", {}).get("id")
                    or init_data.get("media_id_string")
                    or str(init_data.get("media_id", ""))
                )
                if not media_id:
                    raise PermanentPublishError(f"X media init missing media_id: {init_data}")

                for seg_idx, offset in enumerate(range(0, len(raw), CHUNK_SIZE)):
                    chunk = raw[offset : offset + CHUNK_SIZE]
                    app_resp = await client.post(
                        f"{MEDIA_UPLOAD_URL}/{media_id}/append",
                        headers=auth_headers,
                        data={"segment_index": str(seg_idx)},
                        files={"media": ("chunk", chunk, media.mime_type)},
                    )
                    raise_for_platform_response(app_resp, f"X media append segment {seg_idx}")

                fin_resp = await client.post(
                    f"{MEDIA_UPLOAD_URL}/{media_id}/finalize",
                    headers={**auth_headers, "Content-Type": "application/json"},
                    json={},
                )
                raise_for_platform_response(fin_resp, "X media finalize")
                fin_data = fin_resp.json()
                proc_info = (
                    fin_data.get("data", {}).get("processing_info")
                    or fin_data.get("processing_info")
                )

                if proc_info:
                    async def check_status() -> tuple[str, dict[str, object]]:
                        st_resp = await client.get(
                            MEDIA_UPLOAD_URL,
                            headers=auth_headers,
                            params={"command": "STATUS", "media_id": media_id},
                        )
                        raise_for_platform_response(st_resp, "X media status")
                        payload = st_resp.json()
                        info = (
                            payload.get("data", {}).get("processing_info")
                            or payload.get("processing_info")
                            or {}
                        )
                        return str(info.get("state", "in_progress")), payload

                    await poll_until_ready(
                        check_status,
                        ready_states={"succeeded"},
                        failed_states={"failed"},
                        timeout_seconds=self.settings.media_poll_timeout_seconds,
                        context="X media processing",
                    )

            return media_id
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    async def publish(
        self,
        access_token: str,
        account: SocialAccount,
        post: PostQueue,
        media: StagedMedia | None,
        storage: StorageBackend,
    ) -> PublishResult:
        tweet_payload: dict[str, object] = {"text": post.caption[:280]}
        if media is not None:
            media_id = await self._upload_media(access_token, media, storage)
            tweet_payload["media"] = {"media_ids": [media_id]}

        async with self._client() as client:
            resp = await client.post(
                TWEETS_URL,
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/json",
                },
                json=tweet_payload,
            )
            raise_for_platform_response(resp, "X create tweet", ambiguous_on_server_error=True)
            data = resp.json()

        tweet_id = str(data.get("data", {}).get("id", ""))
        if not tweet_id:
            raise PublishOutcomeUnknown("X may have created the post but returned no tweet ID.")
        handle_clean = account.handle.lstrip("@")
        return PublishResult(
            platform_post_id=tweet_id,
            published_url=f"https://x.com/{handle_clean}/status/{tweet_id}",
            raw_response=data,
        )

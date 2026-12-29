"""YouTube Data API v3 adapter (OAuth 2.0 + resumable video upload)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

import httpx

from src.adapters.base import (
    AccountAuthResult,
    BaseSocialAdapter,
    PermanentPublishError,
    PublishOutcomeUnknown,
    PublishResult,
    RefreshedTokens,
    raise_for_platform_response,
)
from src.db import Platform, PostQueue, SocialAccount, StagedMedia, utcnow
from src.storage import StorageBackend

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"


class YouTubeAdapter(BaseSocialAdapter):
    platform = Platform.YOUTUBE
    scopes = (
        "https://www.googleapis.com/auth/youtube.upload",
        "https://www.googleapis.com/auth/youtube.readonly",
    )

    def build_auth_url(self, state: str, code_challenge: str, redirect_uri: str) -> str:
        params = {
            "client_id": self.settings.youtube_client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "access_type": "offline",
            "prompt": "consent",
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
                    "client_id": self.settings.youtube_client_id,
                    "client_secret": self.settings.youtube_client_secret,
                    "code": code,
                    "code_verifier": code_verifier,
                    "grant_type": "authorization_code",
                    "redirect_uri": redirect_uri,
                },
            )
            raise_for_platform_response(tok_resp, "YouTube OAuth token exchange")
            tok = tok_resp.json()
            access_token = tok["access_token"]

            ch_resp = await client.get(
                CHANNELS_URL,
                params={"part": "snippet", "mine": "true"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            raise_for_platform_response(ch_resp, "YouTube channel lookup")
            items = ch_resp.json().get("items", [])
            if not items:
                raise PermanentPublishError("No YouTube channel found for this Google account.")
            channel = items[0]
            snippet = channel.get("snippet", {})
            handle = snippet.get("customUrl") or snippet.get("title") or channel["id"]

        expires_at = utcnow() + timedelta(seconds=int(tok.get("expires_in", 3600)))
        return AccountAuthResult(
            platform_user_id=channel["id"],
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
                    "client_id": self.settings.youtube_client_id,
                    "client_secret": self.settings.youtube_client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            raise_for_platform_response(resp, "YouTube token refresh")
            data = resp.json()
        expires_at = utcnow() + timedelta(seconds=int(data.get("expires_in", 3600)))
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
            raise PermanentPublishError("YouTube requires a staged video file.")

        temp_path: Path | None = None
        try:
            temp_path = storage.download_to_temp(media.r2_key)
            file_bytes = temp_path.read_bytes()
            metadata = {
                "snippet": {
                    "title": (post.title or "Untitled Video")[:100],
                    "description": post.caption[:5000],
                    "categoryId": "22",
                },
                "status": {
                    "privacyStatus": self.settings.youtube_privacy_status,
                    "selfDeclaredMadeForKids": False,
                },
            }

            async with self._client(timeout=180.0) as client:
                init_resp = await client.post(
                    UPLOAD_URL,
                    params={"uploadType": "resumable", "part": "snippet,status"},
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Content-Type": "application/json; charset=UTF-8",
                        "X-Upload-Content-Length": str(len(file_bytes)),
                        "X-Upload-Content-Type": media.mime_type,
                    },
                    json=metadata,
                )
                raise_for_platform_response(init_resp, "YouTube resumable upload init")
                upload_uri = init_resp.headers.get("location")
                if not upload_uri:
                    raise PermanentPublishError(
                        "YouTube resumable upload init did not return a Location header."
                    )

                try:
                    put_resp = await client.put(
                        upload_uri,
                        headers={
                            "Authorization": f"Bearer {access_token}",
                            "Content-Type": media.mime_type,
                            "Content-Length": str(len(file_bytes)),
                        },
                        content=file_bytes,
                    )
                except (httpx.ReadTimeout, httpx.WriteTimeout) as exc:
                    raise PublishOutcomeUnknown(
                        "YouTube upload timed out; the remote upload outcome is unknown."
                    ) from exc
                raise_for_platform_response(
                    put_resp, "YouTube video binary upload", ambiguous_on_server_error=True
                )
                data = put_resp.json()

            video_id = str(data.get("id", ""))
            if not video_id:
                raise PublishOutcomeUnknown(
                    "YouTube may have created the video but returned no video ID."
                )
            return PublishResult(
                platform_post_id=video_id,
                published_url=f"https://www.youtube.com/watch?v={video_id}",
                raw_response=data,
            )
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

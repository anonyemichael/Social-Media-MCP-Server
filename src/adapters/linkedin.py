"""LinkedIn REST Posts API adapter (/rest/posts, /rest/images, /rest/videos)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from urllib.parse import quote, urlencode, urlparse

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

AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
USERINFO_URL = "https://api.linkedin.com/v2/userinfo"
API_BASE = "https://api.linkedin.com/rest"


class LinkedInAdapter(BaseSocialAdapter):
    platform = Platform.LINKEDIN
    scopes = ("openid", "profile", "w_member_social")

    @staticmethod
    def _validated_upload_url(value: str) -> str:
        parsed = urlparse(value)
        host = (parsed.hostname or "").lower()
        allowed_host = (
            host == "linkedin.com"
            or host.endswith(".linkedin.com")
            or host == "licdn.com"
            or host.endswith(".licdn.com")
        )
        if (
            parsed.scheme != "https"
            or not allowed_host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port is not None
        ):
            raise PermanentPublishError("LinkedIn returned an invalid media upload URL.")
        return value

    def _rest_headers(self, access_token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {access_token}",
            "Linkedin-Version": self.settings.linkedin_api_version,
            "X-Restli-Protocol-Version": "2.0.0",
            "Content-Type": "application/json",
        }

    def build_auth_url(self, state: str, code_challenge: str, redirect_uri: str) -> str:
        params = {
            "response_type": "code",
            "client_id": self.settings.linkedin_client_id,
            "redirect_uri": redirect_uri,
            "state": state,
            "scope": " ".join(
                self.scopes
                + (
                    ("r_member_postAnalytics",)
                    if self.settings.linkedin_analytics_enabled
                    else ()
                )
            ),
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    async def exchange_code(
        self, code: str, code_verifier: str, redirect_uri: str
    ) -> AccountAuthResult:
        async with self._client() as client:
            tok_resp = await client.post(
                TOKEN_URL,
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": self.settings.linkedin_client_id,
                    "client_secret": self.settings.linkedin_client_secret,
                    "redirect_uri": redirect_uri,
                },
            )
            raise_for_platform_response(tok_resp, "LinkedIn OAuth token exchange")
            tok = tok_resp.json()
            access_token = tok["access_token"]

            info_resp = await client.get(
                USERINFO_URL,
                headers={"Authorization": f"Bearer {access_token}"},
            )
            raise_for_platform_response(info_resp, "LinkedIn userinfo lookup")
            info = info_resp.json()
            sub = str(info["sub"])
            handle = info.get("name") or sub

        expires_at = utcnow() + timedelta(seconds=int(tok.get("expires_in", 60 * 86400)))
        return AccountAuthResult(
            platform_user_id=sub,
            handle=handle,
            access_token=access_token,
            refresh_token=tok.get("refresh_token"),
            expires_at=expires_at,
            extra_metadata={"author_urn": f"urn:li:person:{sub}"},
        )

    async def refresh_access_token(self, refresh_token: str) -> RefreshedTokens:
        async with self._client() as client:
            resp = await client.post(
                TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": self.settings.linkedin_client_id,
                    "client_secret": self.settings.linkedin_client_secret,
                },
            )
            raise_for_platform_response(resp, "LinkedIn token refresh")
            data = resp.json()
        expires_at = utcnow() + timedelta(seconds=int(data.get("expires_in", 60 * 86400)))
        return RefreshedTokens(
            access_token=data["access_token"],
            refresh_token=data.get("refresh_token"),
            expires_at=expires_at,
        )

    @staticmethod
    def _author_urn(account: SocialAccount) -> str:
        if account.extra_metadata and account.extra_metadata.get("author_urn"):
            return str(account.extra_metadata["author_urn"])
        if account.platform_user_id.startswith("urn:li:"):
            return account.platform_user_id
        return f"urn:li:person:{account.platform_user_id}"

    async def _upload_image(
        self, access_token: str, author_urn: str, media: StagedMedia, storage: StorageBackend
    ) -> str:
        temp_path: Path | None = None
        try:
            temp_path = storage.download_to_temp(media.r2_key)
            raw = temp_path.read_bytes()
            async with self._client(timeout=120.0) as client:
                init_resp = await client.post(
                    f"{API_BASE}/images?action=initializeUpload",
                    headers=self._rest_headers(access_token),
                    json={"initializeUploadRequest": {"owner": author_urn}},
                )
                raise_for_platform_response(init_resp, "LinkedIn image init")
                val = init_resp.json().get("value", {})
                upload_url = val.get("uploadUrl")
                image_urn = val.get("image")
                if not upload_url or not image_urn:
                    raise PermanentPublishError(
                        "LinkedIn image init returned incomplete upload details."
                    )
                upload_url = self._validated_upload_url(str(upload_url))

                put_resp = await client.put(
                    upload_url,
                    headers={
                        "Authorization": f"Bearer {access_token}",
                        "Content-Type": media.mime_type,
                    },
                    content=raw,
                )
                raise_for_platform_response(put_resp, "LinkedIn image binary upload")
            return str(image_urn)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    async def _upload_video(
        self, access_token: str, author_urn: str, media: StagedMedia, storage: StorageBackend
    ) -> str:
        temp_path: Path | None = None
        try:
            temp_path = storage.download_to_temp(media.r2_key)
            raw = temp_path.read_bytes()
            headers = self._rest_headers(access_token)
            async with self._client(timeout=180.0) as client:
                init_resp = await client.post(
                    f"{API_BASE}/videos?action=initializeUpload",
                    headers=headers,
                    json={
                        "initializeUploadRequest": {
                            "owner": author_urn,
                            "fileSizeBytes": len(raw),
                            "uploadCaptions": False,
                            "uploadThumbnail": False,
                        }
                    },
                )
                raise_for_platform_response(init_resp, "LinkedIn video init")
                val = init_resp.json().get("value", {})
                video_urn = val.get("video")
                upload_token = val.get("uploadToken", "")
                instructions = val.get("uploadInstructions", [])
                if not video_urn or not instructions:
                    raise PermanentPublishError(f"LinkedIn video init invalid response: {val}")

                etags: list[str] = []
                for part in instructions:
                    start = int(part["firstByte"])
                    end = int(part["lastByte"]) + 1
                    chunk = raw[start:end]
                    upload_url = self._validated_upload_url(str(part["uploadUrl"]))
                    put_resp = await client.put(
                        upload_url,
                        headers={
                            "Authorization": f"Bearer {access_token}",
                            "Content-Type": "application/octet-stream",
                        },
                        content=chunk,
                    )
                    raise_for_platform_response(put_resp, "LinkedIn video chunk upload")
                    etag = put_resp.headers.get("etag", "")
                    if not etag:
                        raise TransientPublishError(
                            "LinkedIn video part upload did not return its required ETag."
                        )
                    etags.append(etag)

                fin_resp = await client.post(
                    f"{API_BASE}/videos?action=finalizeUpload",
                    headers=headers,
                    json={
                        "finalizeUploadRequest": {
                            "video": video_urn,
                            "uploadToken": upload_token,
                            "uploadedPartIds": etags,
                        }
                    },
                )
                raise_for_platform_response(fin_resp, "LinkedIn video finalize")

                encoded_urn = quote(video_urn, safe="")

                async def check_video() -> tuple[str, dict[str, object]]:
                    st_resp = await client.get(
                        f"{API_BASE}/videos/{encoded_urn}",
                        headers=headers,
                    )
                    raise_for_platform_response(st_resp, "LinkedIn video status")
                    payload = st_resp.json()
                    return str(payload.get("status", "PROCESSING")), payload

                await poll_until_ready(
                    check_video,
                    ready_states={"AVAILABLE"},
                    failed_states={"PROCESSING_FAILED"},
                    timeout_seconds=self.settings.media_poll_timeout_seconds,
                    context="LinkedIn video processing",
                )

            return str(video_urn)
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
        author_urn = self._author_urn(account)
        body: dict[str, object] = {
            "author": author_urn,
            "commentary": post.caption[:3000],
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }

        if media is not None:
            if media.media_type == MediaType.VIDEO:
                urn = await self._upload_video(access_token, author_urn, media, storage)
            else:
                urn = await self._upload_image(access_token, author_urn, media, storage)
            media_block: dict[str, str] = {"id": urn}
            if post.title:
                media_block["title"] = post.title[:200]
            body["content"] = {"media": media_block}

        async with self._client() as client:
            resp = await client.post(
                f"{API_BASE}/posts",
                headers=self._rest_headers(access_token),
                json=body,
            )
            raise_for_platform_response(
                resp, "LinkedIn create post", ambiguous_on_server_error=True
            )

        post_urn = resp.headers.get("x-restli-id", "") or resp.headers.get("X-RestLi-Id", "")
        if not post_urn:
            raise PublishOutcomeUnknown(
                "LinkedIn may have created the post but returned no post ID."
            )
        return PublishResult(
            platform_post_id=post_urn,
            published_url=f"https://www.linkedin.com/feed/update/{post_urn}",
            raw_response={"x-restli-id": post_urn},
        )

"""Instagram (Meta Graph API) adapter: container creation, status polling, and publish."""

from __future__ import annotations

import hashlib
import hmac
from datetime import timedelta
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


class InstagramAdapter(BaseSocialAdapter):
    platform = Platform.INSTAGRAM
    scopes = (
        "instagram_basic",
        "instagram_content_publish",
        "pages_show_list",
        "pages_read_engagement",
        "instagram_manage_insights",
    )

    def _auth_params(self, access_token: str) -> dict[str, str]:
        proof = hmac.new(
            self.settings.meta_app_secret.encode("utf-8"),
            access_token.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return {"access_token": access_token, "appsecret_proof": proof}

    @property
    def _graph_base(self) -> str:
        return f"https://graph.facebook.com/{self.settings.meta_graph_api_version}"

    def build_auth_url(self, state: str, code_challenge: str, redirect_uri: str) -> str:
        params = {
            "client_id": self.settings.meta_app_id,
            "redirect_uri": redirect_uri,
            "scope": ",".join(self.scopes),
            "response_type": "code",
            "state": state,
        }
        return (
            f"https://www.facebook.com/{self.settings.meta_graph_api_version}"
            f"/dialog/oauth?{urlencode(params)}"
        )

    async def exchange_code(
        self, code: str, code_verifier: str, redirect_uri: str
    ) -> AccountAuthResult:
        async with self._client() as client:
            short_resp = await client.get(
                f"{self._graph_base}/oauth/access_token",
                params={
                    "client_id": self.settings.meta_app_id,
                    "client_secret": self.settings.meta_app_secret,
                    "redirect_uri": redirect_uri,
                    "code": code,
                },
            )
            raise_for_platform_response(short_resp, "Meta OAuth token exchange")
            short_token = short_resp.json()["access_token"]

            long_resp = await client.get(
                f"{self._graph_base}/oauth/access_token",
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": self.settings.meta_app_id,
                    "client_secret": self.settings.meta_app_secret,
                    "fb_exchange_token": short_token,
                },
            )
            raise_for_platform_response(long_resp, "Meta long-lived token exchange")
            long_tok = long_resp.json()
            access_token = long_tok["access_token"]

            pages_resp = await client.get(
                f"{self._graph_base}/me/accounts",
                params={
                    "fields": "id,name,instagram_business_account{id,username}",
                    **self._auth_params(access_token),
                },
            )
            raise_for_platform_response(pages_resp, "Meta linked IG account lookup")
            pages = pages_resp.json().get("data", [])
            ig_page = next((p for p in pages if p.get("instagram_business_account")), None)
            if not ig_page:
                raise PermanentPublishError(
                    "No Instagram Business/Creator account linked to a Facebook Page was found."
                )
            ig_acct = ig_page["instagram_business_account"]
            username = ig_acct.get("username") or ig_acct["id"]

        expires_at = utcnow() + timedelta(seconds=int(long_tok.get("expires_in", 60 * 86400)))
        return AccountAuthResult(
            platform_user_id=ig_acct["id"],
            handle=f"@{username.lstrip('@')}",
            access_token=access_token,
            refresh_token=access_token,
            expires_at=expires_at,
            extra_metadata={"fb_page_id": ig_page["id"]},
        )

    async def refresh_access_token(self, refresh_token: str) -> RefreshedTokens:
        async with self._client() as client:
            resp = await client.get(
                f"{self._graph_base}/oauth/access_token",
                params={
                    "grant_type": "fb_exchange_token",
                    "client_id": self.settings.meta_app_id,
                    "client_secret": self.settings.meta_app_secret,
                    "fb_exchange_token": refresh_token,
                },
            )
            raise_for_platform_response(resp, "Meta token refresh")
            data = resp.json()
        expires_at = utcnow() + timedelta(seconds=int(data.get("expires_in", 60 * 86400)))
        return RefreshedTokens(
            access_token=data["access_token"],
            refresh_token=data["access_token"],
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
            raise PermanentPublishError("Instagram requires staged image or video media.")

        ig_user_id = account.platform_user_id
        media_url = storage.get_public_or_signed_url(media.r2_key)
        container_params: dict[str, str] = {
            "caption": post.caption[:2200],
            **self._auth_params(access_token),
        }
        if media.media_type == MediaType.VIDEO:
            container_params["media_type"] = "REELS"
            container_params["video_url"] = media_url
        else:
            container_params["image_url"] = media_url

        async with self._client(timeout=60.0) as client:
            create_resp = await client.post(
                f"{self._graph_base}/{ig_user_id}/media",
                data=container_params,
            )
            raise_for_platform_response(create_resp, "Instagram media container creation")
            creation_id = create_resp.json().get("id")
            if not creation_id:
                raise PermanentPublishError(
                    f"Instagram container creation failed (HTTP {create_resp.status_code})."
                )

            async def check_container() -> tuple[str, dict[str, object]]:
                st_resp = await client.get(
                    f"{self._graph_base}/{creation_id}",
                    params={"fields": "status_code,status", **self._auth_params(access_token)},
                )
                raise_for_platform_response(st_resp, "Instagram container status")
                payload = st_resp.json()
                return str(payload.get("status_code", "IN_PROGRESS")), payload

            await poll_until_ready(
                check_container,
                ready_states={"FINISHED"},
                failed_states={"ERROR", "EXPIRED"},
                timeout_seconds=self.settings.media_poll_timeout_seconds,
                context="Instagram media container",
            )

            pub_resp = await client.post(
                f"{self._graph_base}/{ig_user_id}/media_publish",
                data={"creation_id": creation_id, **self._auth_params(access_token)},
            )
            raise_for_platform_response(
                pub_resp, "Instagram media publish", ambiguous_on_server_error=True
            )
            pub_data = pub_resp.json()
            media_id = str(pub_data.get("id", ""))
            if not media_id:
                raise PublishOutcomeUnknown(
                    "Instagram may have published the media but returned no post ID."
                )

            permalink: str | None = None
            perm_resp = await client.get(
                f"{self._graph_base}/{media_id}",
                params={"fields": "permalink", **self._auth_params(access_token)},
            )
            if perm_resp.status_code < 400:
                permalink = perm_resp.json().get("permalink")

        return PublishResult(
            platform_post_id=media_id,
            published_url=permalink,
            raw_response=pub_data,
        )

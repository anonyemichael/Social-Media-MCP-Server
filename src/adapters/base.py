"""Abstract base adapter, exceptions, token refresh helper, and DRY_RUN publishing."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from sqlalchemy.orm import Session

from src.config import Settings
from src.db import Platform, PostQueue, SocialAccount, StagedMedia, ensure_utc, utcnow
from src.security import TokenCipher
from src.storage import StorageBackend


class AdapterError(Exception):
    """Base error raised by social platform adapters."""


class PermanentPublishError(AdapterError):
    """Non-retryable error (4xx validation/permission/media errors)."""


class TransientPublishError(AdapterError):
    """Retryable error (429 rate limits, 5xx upstream errors, timeouts)."""

    def __init__(
        self,
        message: str,
        retry_after_seconds: int | None = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds
        self.status_code = status_code


class PublishOutcomeUnknown(AdapterError):
    """The platform may have accepted a publish request but its result was not confirmed."""


class TokenRefreshError(AdapterError):
    """Raised when an access token cannot be refreshed and user re-auth is required."""


@dataclass
class RefreshedTokens:
    access_token: str
    refresh_token: str | None
    expires_at: datetime


@dataclass
class AccountAuthResult:
    platform_user_id: str
    handle: str
    access_token: str
    refresh_token: str | None
    expires_at: datetime
    extra_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class PublishResult:
    platform_post_id: str
    published_url: str | None
    raw_response: dict[str, Any] = field(default_factory=dict)


def raise_for_platform_response(
    resp: httpx.Response,
    context: str,
    *,
    ambiguous_on_server_error: bool = False,
) -> None:
    """Classify HTTP and provider-level errors without leaking response bodies."""
    if resp.status_code < 400:
        if resp.content:
            try:
                payload = resp.json()
            except ValueError:
                payload = None
            if isinstance(payload, dict):
                error = payload.get("error")
                provider_errors = payload.get("errors")
                if isinstance(error, dict):
                    code = str(error.get("code", "")).strip().lower()
                    message_text = str(error.get("message", "")).strip()
                    if error and (
                        code not in {"ok", "0"}
                        or (message_text and code not in {"ok", "0"})
                    ):
                        if code in {
                            "190",
                            "invalid_token",
                            "token_expired",
                            "access_token_expired",
                        }:
                            raise TokenRefreshError(
                                f"{context} rejected the access token; "
                                "reconnect the social account."
                            )
                        if code == "scope_not_authorized":
                            raise PermanentPublishError(
                                f"{context} is missing a required platform permission. "
                                "Ask the app administrator to enable the approved scope, "
                                "then reconnect the account."
                            )
                        if code == "unaudited_client_can_only_post_to_private_accounts":
                            raise PermanentPublishError(
                                "TikTok currently restricts this app's Direct Posts to a restricted "
                                "private visibility until its Content Posting API audit is passed."
                            )
                        if code == "privacy_level_option_mismatch":
                            raise PermanentPublishError(
                                "The configured TikTok visibility is unavailable for this creator. "
                                "Choose a privacy level returned by the latest "
                                "creator-info response."
                            )
                        if code == "url_ownership_unverified":
                            raise PermanentPublishError(
                                "TikTok rejected this media URL because its domain or URL prefix "
                                "is not verified for this app."
                            )
                        if code in {"reached_active_user_cap", "spam_risk_too_many_posts"}:
                            raise PermanentPublishError(
                                "The platform's daily publishing limit has been reached. "
                                "Wait until the limit resets before trying again."
                            )
                        if error.get("is_transient") or any(
                            token in code
                            for token in ("rate_limit", "temporarily", "internal", "server")
                        ):
                            raise TransientPublishError(
                                f"{context} returned a temporary provider error."
                            )
                        raise PermanentPublishError(
                            f"{context} returned a provider error (code={code or 'unknown'})."
                        )
                elif isinstance(error, str) and error.strip():
                    raise PermanentPublishError(f"{context} returned a provider error.")
                if isinstance(provider_errors, list) and provider_errors:
                    raise PermanentPublishError(f"{context} returned provider validation errors.")
        return
    if resp.status_code == 401:
        raise TokenRefreshError(
            f"{context} rejected the access token; reconnect the social account."
        )
    if resp.status_code == 403:
        raise PermanentPublishError(
            f"{context} was denied by the platform (HTTP 403). Check that the app has "
            "the required API product, approved scopes, and account permissions. "
            "Reconnect only after the required access has been configured."
        )
    message = f"{context} failed (HTTP {resp.status_code})."
    if ambiguous_on_server_error and (resp.status_code == 408 or resp.status_code >= 500):
        raise PublishOutcomeUnknown(
            f"{context} returned HTTP {resp.status_code}; outcome is unknown."
        )
    if resp.status_code in {408, 425, 429} or resp.status_code >= 500:
        retry_after: int | None = None
        header = resp.headers.get("Retry-After")
        if header:
            try:
                retry_after = max(0, int(header))
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(header)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=UTC)
                    retry_after = max(
                        0, int((retry_at - datetime.now(UTC)).total_seconds())
                    )
                except (TypeError, ValueError, OverflowError):
                    retry_after = None
        raise TransientPublishError(
            message,
            retry_after_seconds=retry_after,
            status_code=resp.status_code,
        )
    raise PermanentPublishError(message)


async def poll_until_ready(
    check_fn: Callable[[], Awaitable[tuple[str, dict[str, Any]]]],
    ready_states: set[str],
    failed_states: set[str],
    timeout_seconds: int = 300,
    initial_delay: float = 2.0,
    max_delay: float = 30.0,
    context: str = "media processing",
) -> dict[str, Any]:
    """Poll an async platform processing endpoint with exponential backoff."""
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    delay = initial_delay
    while True:
        state, payload = await check_fn()
        if state in ready_states:
            return payload
        if state in failed_states:
            raise PermanentPublishError(f"{context} failed with state={state!r}.")
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TransientPublishError(
                f"{context} timed out after {timeout_seconds}s (last state={state!r})."
            )
        await asyncio.sleep(min(delay, remaining))
        delay = min(delay * 1.8, max_delay)


class BaseSocialAdapter(ABC):
    """Contract implemented by each social platform adapter."""

    platform: Platform
    scopes: tuple[str, ...] = ()

    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self._transport = transport

    def _client(self, timeout: float = 60.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=httpx.Timeout(timeout), transport=self._transport)

    @abstractmethod
    def build_auth_url(self, state: str, code_challenge: str, redirect_uri: str) -> str:
        """Return platform OAuth authorization URL."""

    @abstractmethod
    async def exchange_code(
        self, code: str, code_verifier: str, redirect_uri: str
    ) -> AccountAuthResult:
        """Exchange OAuth authorization code for tokens and account profile info."""

    @abstractmethod
    async def refresh_access_token(self, refresh_token: str) -> RefreshedTokens:
        """Refresh an expiring OAuth access token."""

    @abstractmethod
    async def publish(
        self,
        access_token: str,
        account: SocialAccount,
        post: PostQueue,
        media: StagedMedia | None,
        storage: StorageBackend,
    ) -> PublishResult:
        """Publish a post (and optional staged media) to the target platform."""

    async def publish_or_dry_run(
        self,
        access_token: str,
        account: SocialAccount,
        post: PostQueue,
        media: StagedMedia | None,
        storage: StorageBackend,
    ) -> PublishResult:
        """Respect global DRY_RUN mode before invoking the real platform API."""
        if self.settings.dry_run:
            fake_id = f"dryrun_{self.platform.value}_{post.id.hex[:12]}"
            return PublishResult(
                platform_post_id=fake_id,
                published_url=f"https://dry-run.local/{self.platform.value}/{fake_id}",
                raw_response={"dry_run": True, "platform": self.platform.value},
            )
        return await self.publish(access_token, account, post, media, storage)


async def ensure_fresh_token(
    session: Session,
    account: SocialAccount,
    cipher: TokenCipher,
    adapter: BaseSocialAdapter,
    buffer_minutes: int = 5,
    dry_run: bool = False,
) -> str:
    """Return a valid plaintext access token, refreshing atomically if expiring soon."""
    if session.get_bind().dialect.name == "postgresql":
        # Serialize refresh-token rotation so replicas cannot race and invalidate
        # one another when a provider rotates refresh tokens.
        session.refresh(account, with_for_update=True)
    expires_at = ensure_utc(account.token_expires_at)
    threshold = utcnow() + timedelta(minutes=buffer_minutes)
    if expires_at is not None and expires_at > threshold:
        return cipher.decrypt(account.access_token_enc)

    if dry_run:
        return cipher.decrypt(account.access_token_enc)

    refresh_token = cipher.decrypt_optional(account.refresh_token_enc)
    if not refresh_token:
        raise TokenRefreshError(
            f"{account.platform.value} token expired and no refresh token is stored "
            f"for {account.handle}."
        )

    try:
        refreshed = await adapter.refresh_access_token(refresh_token)
    except TransientPublishError as exc:
        if exc.status_code == 408 or (exc.status_code is not None and exc.status_code >= 500):
            raise TokenRefreshError(
                "OAuth token refresh outcome is uncertain; reconnect the social account."
            ) from exc
        raise
    except PermanentPublishError as exc:
        raise TokenRefreshError(
            f"{account.platform.value} authorization was rejected; reconnect this social account."
        ) from exc
    except (
        httpx.ReadTimeout,
        httpx.WriteTimeout,
        httpx.ReadError,
        httpx.WriteError,
        httpx.RemoteProtocolError,
        httpx.CloseError,
        httpx.ProxyError,
    ) as exc:
        raise TokenRefreshError(
            "OAuth token refresh could not be confirmed; reconnect the social account."
        ) from exc
    account.access_token_enc = cipher.encrypt(refreshed.access_token)
    if refreshed.refresh_token:
        account.refresh_token_enc = cipher.encrypt(refreshed.refresh_token)
    account.token_expires_at = (
        refreshed.expires_at
        if refreshed.expires_at.tzinfo is not None
        else refreshed.expires_at.replace(tzinfo=UTC)
    )
    session.add(account)
    session.commit()
    return refreshed.access_token

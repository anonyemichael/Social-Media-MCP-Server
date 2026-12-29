"""Application configuration loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache
from typing import Any, Literal
from urllib.parse import urlparse

from cryptography.fernet import Fernet
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Strongly typed runtime settings validated by Pydantic."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    public_domain: str = "localhost"
    public_base_url: str = "http://localhost:8000"
    environment: Literal["development", "staging", "production", "test"] = "development"
    log_level: str = "INFO"
    dry_run: bool = True
    allow_mcp_approval: bool = False
    auth_disabled: bool = False
    database_url: str = "sqlite:///./dev.db"

    fernet_key: str = ""
    session_secret: str = ""
    dashboard_admin_token: str = ""
    cookie_secure: bool = False

    oauth_issuer_url: str = ""
    oauth_jwks_url: str = ""
    oauth_audience: str = ""
    allowed_owner_sub: str = ""
    multi_tenant_enabled: bool = False
    oauth_required_scope: str = ""
    oauth_jwks_cache_seconds: int = Field(default=300, ge=30, le=86400)

    s3_endpoint_url: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_bucket_name: str = "social-mcp-media"
    s3_region: str = "auto"
    s3_public_base_url: str = ""
    s3_presigned_url_ttl_seconds: int = Field(default=3600, ge=60, le=604800)
    r2_public_base_url: str = ""
    media_verifier_url: str = ""
    media_verifier_token: str = ""
    max_media_bytes: int = Field(default=262_144_000, ge=1024)

    execution_mode: Literal["polling", "cloudflare_queues"] = "polling"
    worker_poll_seconds: int = Field(default=15, ge=1, le=300)
    worker_concurrency: int = Field(default=4, ge=1, le=32)
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=100)
    db_pool_timeout_seconds: int = Field(default=30, ge=1, le=300)
    db_pool_recycle_seconds: int = Field(default=1800, ge=60, le=86400)
    db_use_null_pool: bool = False
    worker_heartbeat_stale_seconds: int = Field(default=90, ge=15, le=900)
    max_posts_per_hour: int = Field(default=10, ge=1, le=1000)
    max_retries: int = Field(default=3, ge=0, le=10)
    publishing_stale_minutes: int = Field(default=45, ge=5, le=240)
    media_poll_timeout_seconds: int = Field(default=300, ge=10, le=1800)
    media_orphan_retention_days: int = Field(default=30, ge=7, le=365)

    youtube_privacy_status: Literal["private", "unlisted", "public"] = "private"
    tiktok_privacy_level: Literal[
        "SELF_ONLY", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "PUBLIC_TO_EVERYONE"
    ] = "SELF_ONLY"
    tiktok_upload_mode: Literal["FILE_UPLOAD", "PULL_FROM_URL"] = "FILE_UPLOAD"
    tiktok_verified_domain: str = ""
    linkedin_api_version: str = "202611"
    linkedin_analytics_enabled: bool = False
    meta_graph_api_version: str = "v27.0"

    youtube_client_id: str = ""
    youtube_client_secret: str = ""
    tiktok_client_key: str = ""
    tiktok_client_secret: str = ""
    meta_app_id: str = ""
    meta_app_secret: str = ""
    x_client_id: str = ""
    x_client_secret: str = ""
    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""

    @field_validator("tiktok_verified_domain")
    @classmethod
    def normalize_tiktok_verified_domain(cls, value: str) -> str:
        domain = value.strip().lower().rstrip(".")
        if domain and (
            "/" in domain
            or ":" in domain
            or "@" in domain
            or " " in domain
        ):
            raise ValueError("TIKTOK_VERIFIED_DOMAIN must be a hostname only")
        return domain

    @field_validator("public_base_url", "s3_public_base_url", "r2_public_base_url")
    @classmethod
    def strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("media_verifier_url")
    @classmethod
    def validate_media_verifier_url(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlparse(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("MEDIA_VERIFIER_URL must be an absolute HTTPS URL")
        return value.rstrip("/")

    @field_validator("oauth_issuer_url", "oauth_jwks_url")
    @classmethod
    def validate_oauth_urls(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlparse(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("OAuth issuer and JWKS URLs must be absolute HTTPS URLs")
        return value

    @field_validator("s3_public_base_url", "r2_public_base_url")
    @classmethod
    def validate_s3_public_base_url(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlparse(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "S3_PUBLIC_BASE_URL must be an absolute HTTPS CDN URL without credentials"
            )
        return value

    @field_validator("public_base_url")
    @classmethod
    def validate_public_base_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError(
                "PUBLIC_BASE_URL must be a valid absolute HTTP(S) URL without credentials"
            )
        return value

    @model_validator(mode="after")
    def validate_security_configuration(self) -> Settings:
        if self.environment == "production":
            errors: list[str] = []
            if self.auth_disabled:
                errors.append("AUTH_DISABLED must be false in production")
            if self.allow_mcp_approval:
                errors.append("ALLOW_MCP_APPROVAL must be false in production")
            if not self.cookie_secure:
                errors.append("COOKIE_SECURE must be true in production")
            if not self.public_base_url.startswith("https://"):
                errors.append("PUBLIC_BASE_URL must use HTTPS in production")
            if not self.s3_public_base_url and not self.r2_public_base_url:
                errors.append(
                    "S3_PUBLIC_BASE_URL must be configured in production to avoid "
                    "exposing private object-store endpoints"
                )
            if len(self.session_secret) < 32:
                errors.append("SESSION_SECRET must contain at least 32 characters")
            if len(self.dashboard_admin_token) < 32:
                errors.append("DASHBOARD_ADMIN_TOKEN must contain at least 32 characters")
            try:
                Fernet(self.fernet_key.encode("utf-8"))
            except (ValueError, TypeError):
                errors.append("FERNET_KEY must be a valid Fernet key")
            if not self.oauth_issuer_url.startswith("https://"):
                errors.append("OAUTH_ISSUER_URL must be configured with HTTPS")
            if not self.oauth_jwks_url.startswith("https://"):
                errors.append("OAUTH_JWKS_URL must be configured with HTTPS")
            if not self.oauth_audience:
                errors.append("OAUTH_AUDIENCE must be configured")
            if not self.allowed_owner_sub and not self.multi_tenant_enabled:
                errors.append(
                    "ALLOWED_OWNER_SUB must be configured unless MULTI_TENANT_ENABLED=true"
                )
            endpoint_host = (
                urlparse(self.s3_endpoint_url).hostname if self.s3_endpoint_url else None
            )
            public_host = (
                urlparse(self.s3_public_base_url).hostname if self.s3_public_base_url else None
            )
            if endpoint_host and public_host and endpoint_host.lower() == public_host.lower():
                errors.append(
                    "S3_PUBLIC_BASE_URL must use a CDN/custom hostname, "
                    "not the private S3 endpoint"
                )
            if errors:
                raise ValueError("Invalid production security configuration: " + "; ".join(errors))
        elif self.auth_disabled and self.environment not in {"development", "test"}:
            raise ValueError("AUTH_DISABLED is permitted only in development or test")
        return self

    @property
    def allowed_hosts(self) -> list[str]:
        """Host allowlist for FastMCP transport security."""
        hosts: set[str] = {"localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "testserver"}
        if self.public_domain:
            hosts.add(self.public_domain)
            hosts.add(f"{self.public_domain}:*")
        parsed = urlparse(self.public_base_url)
        if parsed.hostname:
            hosts.add(parsed.hostname)
            hosts.add(f"{parsed.hostname}:*")
        return sorted(hosts)

    @property
    def mcp_resource_url(self) -> str:
        return f"{self.public_base_url}/mcp"

    @property
    def resource_metadata_url(self) -> str:
        return f"{self.public_base_url}/.well-known/oauth-protected-resource"

    def oauth_callback_url(self, platform: str) -> str:
        return f"{self.public_base_url}/connect/{platform}/callback"


_settings_provider: Any = None


def set_settings_provider(provider: Any) -> None:
    """Register a dynamic settings provider (used by Cloudflare Workers runtime)."""
    global _settings_provider
    _settings_provider = provider


@lru_cache(maxsize=1)
def _cached_settings() -> Settings:
    return Settings()


def get_settings() -> Settings:
    """Return active Settings instance (Worker override if registered, else cached env)."""
    if _settings_provider is not None:
        return _settings_provider()
    return _cached_settings()


get_settings.cache_clear = _cached_settings.cache_clear  # type: ignore[attr-defined]

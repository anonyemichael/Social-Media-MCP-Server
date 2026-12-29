"""Application configuration loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Strongly typed runtime settings validated via pydantic-settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Core application
    public_domain: str = "localhost"
    public_base_url: str = "http://localhost:8000"
    environment: Literal["development", "staging", "production", "test"] = "development"
    log_level: str = "INFO"

    dry_run: bool = True
    allow_mcp_approval: bool = True
    auth_disabled: bool = False

    # Database
    database_url: str = "sqlite:///./dev.db"

    # Security & dashboard auth
    fernet_key: str = ""
    session_secret: str = "dev-insecure-session-secret-change-in-prod"
    dashboard_admin_token: str = "dev-admin-token"
    cookie_secure: bool = False

    # OAuth 2.1 Resource Server (/mcp)
    oauth_issuer_url: str = ""
    oauth_jwks_url: str = ""
    oauth_audience: str = ""
    allowed_owner_sub: str = ""
    oauth_required_scope: str = ""
    oauth_jwks_cache_seconds: int = Field(default=300, ge=30, le=86400)

    # Object storage (Cloudflare R2 / AWS S3)
    s3_endpoint_url: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_bucket_name: str = "social-mcp-media"
    s3_region: str = "auto"
    s3_public_base_url: str = ""
    s3_presigned_url_ttl_seconds: int = Field(default=3600, ge=60, le=604800)
    max_media_bytes: int = Field(default=262_144_000, ge=1024)  # 250 MB

    # Worker & safety controls
    worker_poll_seconds: int = Field(default=15, ge=1, le=300)
    max_posts_per_hour: int = Field(default=10, ge=1, le=1000)
    max_retries: int = Field(default=3, ge=0, le=10)
    publishing_stale_minutes: int = Field(default=15, ge=1, le=180)
    media_poll_timeout_seconds: int = Field(default=300, ge=10, le=1800)

    # Platform defaults
    youtube_privacy_status: Literal["private", "unlisted", "public"] = "private"
    tiktok_privacy_level: Literal[
        "SELF_ONLY", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "PUBLIC_TO_EVERYONE"
    ] = "SELF_ONLY"
    tiktok_upload_mode: Literal["FILE_UPLOAD", "PULL_FROM_URL"] = "FILE_UPLOAD"
    linkedin_api_version: str = "202601"
    meta_graph_api_version: str = "v21.0"

    # Platform OAuth credentials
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

    @field_validator("public_base_url", "s3_public_base_url")
    @classmethod
    def strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @property
    def allowed_hosts(self) -> list[str]:
        """Host allowlist for FastMCP TransportSecuritySettings (avoids 421 behind Caddy)."""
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


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()

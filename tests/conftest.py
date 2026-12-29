"""Shared pytest fixtures for offline SQLite + fake storage testing."""

from __future__ import annotations

import tempfile
from collections.abc import Generator
from datetime import timedelta
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from src.config import Settings, get_settings
from src.db import (
    Base,
    MediaType,
    Platform,
    SocialAccount,
    StagedMedia,
    configure_database,
    get_engine,
    get_session,
    utcnow,
)
from src.mcp_server import set_storage_override
from src.security import TokenCipher
from src.web_app import set_jwt_verifier_override


class FakeStorage:
    """In-memory storage backend implementing StorageBackend protocol."""

    def __init__(self, base_url: str = "https://cdn.example.com") -> None:
        self.base_url = base_url.rstrip("/")
        self.objects: dict[str, tuple[bytes, str]] = {}

    def upload_file(self, key: str, file_path: Path, content_type: str) -> str:
        self.objects[key] = (file_path.read_bytes(), content_type)
        return self.get_public_or_signed_url(key)

    def upload_bytes(self, key: str, data: bytes, content_type: str) -> str:
        self.objects[key] = (data, content_type)
        return self.get_public_or_signed_url(key)

    def download_to_temp(self, key: str) -> Path:
        data, _ = self.objects[key]
        suffix = Path(key).suffix or ".bin"
        fd, raw_path = tempfile.mkstemp(prefix="fake_s3_", suffix=suffix)
        path = Path(raw_path)
        with open(fd, "wb") as handle:
            handle.write(data)
        return path

    def get_public_or_signed_url(self, key: str, expires_in: int | None = None) -> str:
        return f"{self.base_url}/{key.lstrip('/')}"

    def delete_object(self, key: str) -> None:
        self.objects.pop(key, None)


@pytest.fixture()
def fernet_key() -> str:
    return Fernet.generate_key().decode("utf-8")


@pytest.fixture()
def cipher(fernet_key: str) -> TokenCipher:
    return TokenCipher(fernet_key)


@pytest.fixture()
def test_settings(
    tmp_path: Path, fernet_key: str, monkeypatch: pytest.MonkeyPatch
) -> Generator[Settings, None, None]:
    db_file = tmp_path / "test_social_mcp.db"
    db_url = f"sqlite:///{db_file.as_posix()}"

    env_overrides = {
        "PUBLIC_DOMAIN": "example.com",
        "PUBLIC_BASE_URL": "https://example.com",
        "ENVIRONMENT": "test",
        "DRY_RUN": "true",
        "ALLOW_MCP_APPROVAL": "true",
        "AUTH_DISABLED": "false",
        "DATABASE_URL": db_url,
        "FERNET_KEY": fernet_key,
        "SESSION_SECRET": "test-session-secret-0123456789abcdef",
        "DASHBOARD_ADMIN_TOKEN": "test-admin-secret-token",
        "COOKIE_SECURE": "false",
        "OAUTH_ISSUER_URL": "https://idp.example.com/",
        "OAUTH_JWKS_URL": "https://idp.example.com/.well-known/jwks.json",
        "OAUTH_AUDIENCE": "https://example.com/mcp",
        "ALLOWED_OWNER_SUB": "owner|123",
        "YOUTUBE_CLIENT_ID": "yt-id",
        "YOUTUBE_CLIENT_SECRET": "yt-secret",
        "TIKTOK_CLIENT_KEY": "tt-key",
        "TIKTOK_CLIENT_SECRET": "tt-secret",
        "META_APP_ID": "meta-id",
        "META_APP_SECRET": "meta-secret",
        "X_CLIENT_ID": "x-id",
        "X_CLIENT_SECRET": "x-secret",
        "LINKEDIN_CLIENT_ID": "li-id",
        "LINKEDIN_CLIENT_SECRET": "li-secret",
        "MEDIA_POLL_TIMEOUT_SECONDS": "10",
    }
    for key, val in env_overrides.items():
        monkeypatch.setenv(key, val)

    get_settings.cache_clear()
    settings = get_settings()
    configure_database(settings.database_url)
    Base.metadata.create_all(get_engine())
    yield settings
    set_storage_override(None)
    set_jwt_verifier_override(None)
    get_settings.cache_clear()
    get_engine().dispose()


@pytest.fixture()
def fake_storage(test_settings: Settings) -> FakeStorage:
    storage = FakeStorage()
    set_storage_override(storage)
    return storage


@pytest.fixture()
def seeded_accounts(test_settings: Settings, cipher: TokenCipher) -> dict[Platform, SocialAccount]:
    accounts: dict[Platform, SocialAccount] = {}
    with get_session() as session:
        for idx, plat in enumerate(Platform):
            acct = SocialAccount(
                platform=plat,
                platform_user_id=f"uid_{plat.value}_{idx}",
                handle=f"@brand_{plat.value}",
                access_token_enc=cipher.encrypt(f"access_{plat.value}"),
                refresh_token_enc=cipher.encrypt(f"refresh_{plat.value}"),
                token_expires_at=utcnow() + timedelta(days=30),
                is_active=True,
                extra_metadata={"author_urn": f"urn:li:person:uid_{plat.value}_{idx}"}
                if plat == Platform.LINKEDIN
                else None,
            )
            session.add(acct)
            session.flush()
            accounts[plat] = acct
    return accounts


@pytest.fixture()
def sample_video(test_settings: Settings, fake_storage: FakeStorage) -> StagedMedia:
    key = "staged/video/sample.mp4"
    url = fake_storage.upload_bytes(key, b"fake-video-bytes-0123456789", "video/mp4")
    with get_session() as session:
        media = StagedMedia(
            r2_key=key,
            public_url=url,
            media_type=MediaType.VIDEO,
            mime_type="video/mp4",
            file_size_bytes=27,
            duration_seconds=30.0,
            width=1080,
            height=1920,
        )
        session.add(media)
        session.flush()
        return media


@pytest.fixture()
def sample_image(test_settings: Settings, fake_storage: FakeStorage) -> StagedMedia:
    key = "staged/image/sample.png"
    url = fake_storage.upload_bytes(key, b"fake-image-bytes", "image/png")
    with get_session() as session:
        media = StagedMedia(
            r2_key=key,
            public_url=url,
            media_type=MediaType.IMAGE,
            mime_type="image/png",
            file_size_bytes=16,
            duration_seconds=None,
            width=1080,
            height=1080,
        )
        session.add(media)
        session.flush()
        return media

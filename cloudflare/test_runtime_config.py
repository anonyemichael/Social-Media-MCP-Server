import pytest

from cloudflare.runtime_config import build_settings_values, normalize_hyperdrive_url


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("postgres://user:pass@db.example/app", "postgresql+psycopg://user:pass@db.example/app"),
        ("postgresql://user:pass@db.example/app", "postgresql+psycopg://user:pass@db.example/app"),
        (
            "postgresql+psycopg://user:pass@db.example/app",
            "postgresql+psycopg://user:pass@db.example/app",
        ),
    ],
)
def test_normalize_hyperdrive_url(source: str, expected: str) -> None:
    assert normalize_hyperdrive_url(source) == expected


def test_rejects_non_postgres_hyperdrive_url() -> None:
    with pytest.raises(ValueError):
        normalize_hyperdrive_url("sqlite:///./dev.db")


def test_requires_hyperdrive_and_never_falls_back_to_sqlite() -> None:
    with pytest.raises(RuntimeError, match="HYPERDRIVE"):
        build_settings_values({"database_url"}, {}, None)


def test_worker_bindings_map_to_settings() -> None:
    values = build_settings_values(
        {"environment", "cookie_secure", "dry_run", "session_secret"},
        {"SESSION_SECRET": "test-secret", "DRY_RUN": False},
        "postgres://user:pass@db.example/app",
    )
    assert values["database_url"].startswith("postgresql+psycopg://")
    assert values["session_secret"] == "test-secret"
    assert values["dry_run"] is False
    assert values["environment"] == "production"
    assert values["cookie_secure"] is True

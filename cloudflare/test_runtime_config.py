import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from runtime_config import (
    build_settings_values,
    extract_hyperdrive_url,
    is_cleanup_cron,
    is_dlq_batch,
    normalize_hyperdrive_url,
    validate_required_bindings,
)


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


@pytest.mark.parametrize("bad_url", ["sqlite:///./dev.db", "mysql://u:p@h/db", ""])
def test_rejects_non_postgres_hyperdrive_url(bad_url: str) -> None:
    with pytest.raises(ValueError):
        normalize_hyperdrive_url(bad_url)


def test_requires_hyperdrive_and_never_falls_back_to_sqlite() -> None:
    with pytest.raises(RuntimeError, match="HYPERDRIVE"):
        build_settings_values({"database_url"}, {}, None)


def test_worker_bindings_map_to_settings_with_safe_defaults() -> None:
    values = build_settings_values(
        {
            "environment",
            "cookie_secure",
            "dry_run",
            "execution_mode",
            "db_use_null_pool",
            "session_secret",
        },
        {"SESSION_SECRET": "test-secret"},
        "postgres://user:pass@db.example/app",
    )
    assert values["database_url"].startswith("postgresql+psycopg://")
    assert values["session_secret"] == "test-secret"
    assert values["dry_run"] is True
    assert values["environment"] == "production"
    assert values["cookie_secure"] is True
    assert values["execution_mode"] == "cloudflare_queues"
    assert values["db_use_null_pool"] is True


def test_validate_required_bindings() -> None:
    empty_env = SimpleNamespace()
    assert validate_required_bindings(empty_env, require_r2=True, require_queue=True) == [
        "HYPERDRIVE",
        "MEDIA_BUCKET",
        "PUBLISH_QUEUE",
    ]
    full_env = SimpleNamespace(
        HYPERDRIVE=SimpleNamespace(connection_string="postgres://u:p@h/db"),
        MEDIA_BUCKET=object(),
        PUBLISH_QUEUE=object(),
    )
    assert validate_required_bindings(full_env, require_r2=True, require_queue=True) == []
    assert extract_hyperdrive_url(full_env) == "postgres://u:p@h/db"


def test_queue_and_cron_classifiers() -> None:
    assert is_dlq_batch("social-media-mcp-publish-dlq") is True
    assert is_dlq_batch("social-media-mcp-publish") is False
    assert is_dlq_batch(None) is False
    assert is_cleanup_cron("0 3 * * *") is True
    assert is_cleanup_cron("* * * * *") is False


def test_wrangler_config_enables_required_bindings_and_observability() -> None:
    cfg = tomllib.loads((Path(__file__).parent / "wrangler.toml").read_text(encoding="utf-8"))
    assert "python_workers" in cfg["compatibility_flags"]
    assert cfg["observability"]["enabled"] is True
    assert cfg["observability"]["traces"]["enabled"] is True
    assert cfg["vars"]["DRY_RUN"] == "true"
    assert cfg["vars"]["AUTH_DISABLED"] == "false"
    assert cfg["vars"]["ALLOW_MCP_APPROVAL"] == "false"
    assert cfg["vars"]["COOKIE_SECURE"] == "true"
    assert cfg["vars"]["EXECUTION_MODE"] == "cloudflare_queues"
    assert cfg["hyperdrive"][0]["binding"] == "HYPERDRIVE"
    assert cfg["r2_buckets"][0]["binding"] == "MEDIA_BUCKET"
    assert cfg["queues"]["producers"][0]["binding"] == "PUBLISH_QUEUE"
    assert len(cfg["queues"]["consumers"]) == 2
    assert "* * * * *" in cfg["triggers"]["crons"]
    assert "0 3 * * *" in cfg["triggers"]["crons"]
    assert cfg["env"]["preview"]["vars"]["DRY_RUN"] == "true"
    assert cfg["env"]["preview"]["observability"]["traces"]["enabled"] is True

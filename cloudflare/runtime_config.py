"""Pure configuration and binding helpers for the Cloudflare Worker runtime.

Kept separate from the Workers SDK so URL normalization, fail-closed validation,
and queue/cron routing helpers can be unit-tested in ordinary CPython.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

DLQ_SUFFIX = "-dlq"
DAILY_CLEANUP_CRON = "0 3 * * *"


def normalize_hyperdrive_url(connection_string: str) -> str:
    """Force SQLAlchemy to use psycopg 3 with a Hyperdrive PostgreSQL URL."""
    value = connection_string.strip()
    if value.startswith("postgres://"):
        return "postgresql+psycopg://" + value[len("postgres://") :]
    if value.startswith("postgresql://"):
        return "postgresql+psycopg://" + value[len("postgresql://") :]
    if value.startswith("postgresql+psycopg://"):
        return value
    raise ValueError("Hyperdrive must provide a PostgreSQL connection string")


def _extract_attr(env_obj: Any, name: str) -> Any:
    if isinstance(env_obj, Mapping):
        return env_obj.get(name)
    try:
        return getattr(env_obj, name)
    except (AttributeError, TypeError):
        return None


def validate_required_bindings(
    env_obj: Any,
    *,
    require_r2: bool = False,
    require_queue: bool = False,
) -> list[str]:
    """Return a list of missing mandatory Cloudflare runtime bindings."""
    missing: list[str] = []
    hyperdrive = _extract_attr(env_obj, "HYPERDRIVE")
    conn = getattr(hyperdrive, "connection_string", None) if hyperdrive is not None else None
    if not conn and isinstance(hyperdrive, Mapping):
        conn = hyperdrive.get("connection_string")
    if not conn:
        missing.append("HYPERDRIVE")
    if require_r2 and _extract_attr(env_obj, "MEDIA_BUCKET") is None:
        missing.append("MEDIA_BUCKET")
    if require_queue and _extract_attr(env_obj, "PUBLISH_QUEUE") is None:
        missing.append("PUBLISH_QUEUE")
    return missing


def build_settings_values(
    field_names: set[str], bindings: Mapping[str, Any], hyperdrive_url: str | None
) -> dict[str, Any]:
    """Map Worker bindings/secrets to Settings fields and require Hyperdrive."""
    if not hyperdrive_url:
        raise RuntimeError(
            "HYPERDRIVE is not configured; refusing to fall back to local SQLite"
        )
    values = {
        field: bindings[field.upper()]
        for field in field_names
        if field.upper() in bindings and bindings[field.upper()] is not None
    }
    values["database_url"] = normalize_hyperdrive_url(hyperdrive_url)
    values.setdefault("environment", "production")
    values.setdefault("cookie_secure", True)
    values.setdefault("execution_mode", "cloudflare_queues")
    values.setdefault("db_use_null_pool", True)
    # Publishing must remain dry-run until explicitly overridden after release gates pass.
    values.setdefault("dry_run", True)
    return values


def extract_hyperdrive_url(env_obj: Any) -> str | None:
    """Safely extract the PostgreSQL connection string from a Hyperdrive binding."""
    hyperdrive = _extract_attr(env_obj, "HYPERDRIVE")
    if hyperdrive is None:
        return None
    if isinstance(hyperdrive, Mapping):
        conn = hyperdrive.get("connection_string")
    else:
        conn = getattr(hyperdrive, "connection_string", None)
    return str(conn).strip() if conn else None


def is_dlq_batch(queue_name: str | None) -> bool:
    """Identify dead-letter queue batches by queue name convention."""
    return bool(queue_name and queue_name.strip().lower().endswith(DLQ_SUFFIX))


def is_cleanup_cron(cron_expr: str | None) -> bool:
    """Identify the daily orphaned-media cleanup cron schedule."""
    return bool(cron_expr and cron_expr.strip() == DAILY_CLEANUP_CRON)

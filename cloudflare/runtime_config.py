"""Pure configuration helpers for the Cloudflare Worker runtime.

Kept separate from the Workers SDK so URL normalization and fail-closed behaviour
can be unit-tested in ordinary CPython.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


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
    # Publishing must remain disabled until the queue consumer is implemented.
    values.setdefault("dry_run", True)
    return values

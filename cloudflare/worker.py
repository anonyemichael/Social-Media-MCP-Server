"""Cloudflare Python Worker entrypoint for the existing FastAPI application.

This is the Hyperdrive/PostgreSQL migration target. The application is not considered
production-ready on Workers until the media and background-worker parity gates in README
are closed and the integration workflow passes against a real Cloudflare preview.
"""
from __future__ import annotations

from typing import Any

from workers import asgi, env

import src.config as app_config
from src.config import Settings


def _binding_value(name: str) -> Any:
    try:
        return getattr(env, name)
    except (AttributeError, TypeError):
        return None


def _worker_settings() -> Settings:
    """Build settings from Cloudflare vars/secrets and the Hyperdrive binding."""
    values: dict[str, Any] = {}
    for field_name in Settings.model_fields:
        value = _binding_value(field_name.upper())
        if value is not None:
            values[field_name] = value

    hyperdrive = _binding_value("HYPERDRIVE")
    connection_string = getattr(hyperdrive, "connection_string", None) if hyperdrive else None
    if connection_string:
        # SQLAlchemy must select psycopg explicitly; its default PostgreSQL driver is psycopg2.
        normalized = str(connection_string)
        if normalized.startswith("postgres://"):
            normalized = "postgresql+psycopg://" + normalized[len("postgres://"):]
        elif normalized.startswith("postgresql://"):
            normalized = "postgresql+psycopg://" + normalized[len("postgresql://"):]
        values["database_url"] = normalized

    values.setdefault("environment", "production")
    values.setdefault("cookie_secure", True)
    values.setdefault("dry_run", True)
    return Settings(_env_file=None, **values)


# Replace the environment-only settings loader before importing modules that capture it.
app_config.get_settings = _worker_settings

from src.web_app import create_app  # noqa: E402

app = create_app()
Default = asgi.entrypoint(app)

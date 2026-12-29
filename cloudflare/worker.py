"""Cloudflare Python Worker ASGI entrypoint.

This entrypoint deliberately fails closed when Hyperdrive is absent. Production publishing
remains in dry-run mode until the Queues consumer and recovery path are implemented.
"""
from __future__ import annotations

from typing import Any

from workers import asgi, env

import src.config as app_config
from cloudflare.runtime_config import build_settings_values
from src.config import Settings


def _binding_value(name: str) -> Any:
    try:
        return getattr(env, name)
    except (AttributeError, TypeError):
        return None


def _worker_settings() -> Settings:
    bindings = {
        field_name.upper(): _binding_value(field_name.upper())
        for field_name in Settings.model_fields
    }
    hyperdrive = _binding_value("HYPERDRIVE")
    connection_string = (
        getattr(hyperdrive, "connection_string", None) if hyperdrive is not None else None
    )
    values = build_settings_values(
        set(Settings.model_fields),
        bindings,
        str(connection_string) if connection_string else None,
    )
    return Settings(_env_file=None, **values)


# Patch before importing modules that call get_settings during app construction.
app_config.get_settings = _worker_settings

from src.web_app import create_app  # noqa: E402

app = create_app()
Default = asgi.entrypoint(app)

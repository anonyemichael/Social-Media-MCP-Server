"""Cloudflare Python Worker entrypoint for HTTP/MCP, Queues, and Cron Triggers.

This entrypoint deliberately fails closed when Hyperdrive or required bindings are
missing. Publishing defaults to DRY_RUN=true until release gates pass.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from runtime_config import (
    build_settings_values,
    extract_hyperdrive_url,
    is_cleanup_cron,
    is_dlq_batch,
    validate_required_bindings,
)
from workers import WorkerEntrypoint, asgi

import src.config as app_config
from src.config import Settings, set_settings_provider
from src.db import configure_database, get_session, utcnow
from src.mcp_server import set_storage_override
from src.observability import configure_logging
from src.outbox import consume_publish_message, handle_dlq_message, run_scheduled_tick
from src.r2_storage import NativeR2Storage, cleanup_orphaned_media_r2
from src.security import TokenCipher
from src.web_app import create_app

logger = logging.getLogger("social_mcp.cloudflare_worker")

_active_env: Any | None = None
_active_settings: Settings | None = None
_app: Any | None = None
_original_get_settings = app_config.get_settings


def _binding_value(env_obj: Any, name: str) -> Any:
    if env_obj is None:
        return None
    try:
        return getattr(env_obj, name)
    except (AttributeError, TypeError):
        return None


def _build_settings_from_env(env_obj: Any) -> Settings:
    missing = validate_required_bindings(env_obj)
    if missing:
        raise RuntimeError(
            f"Missing required Cloudflare bindings: {', '.join(missing)}. "
            "Refusing to fall back to local SQLite."
        )
    bindings = {
        field_name.upper(): _binding_value(env_obj, field_name.upper())
        for field_name in Settings.model_fields
    }
    hyperdrive_url = extract_hyperdrive_url(env_obj)
    values = build_settings_values(
        set(Settings.model_fields),
        bindings,
        hyperdrive_url,
    )
    return Settings(_env_file=None, **values)


def _worker_settings() -> Settings:
    if _active_settings is not None:
        return _active_settings
    if _active_env is not None:
        return _build_settings_from_env(_active_env)
    raise RuntimeError("Worker environment is not initialized; HYPERDRIVE binding unavailable.")


def _configure_runtime(env_obj: Any) -> tuple[Settings, NativeR2Storage | None, Any | None]:
    """Bind per-invocation Cloudflare env, DB URL, native R2 storage, and Queue producer."""
    global _active_env, _active_settings
    _active_env = env_obj
    set_settings_provider(_worker_settings)
    app_config.get_settings = _worker_settings

    settings = _build_settings_from_env(env_obj)
    _active_settings = settings
    configure_logging(settings.log_level)
    configure_database(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_seconds,
        pool_recycle=settings.db_pool_recycle_seconds,
        use_null_pool=settings.db_use_null_pool,
    )

    media_bucket = _binding_value(env_obj, "MEDIA_BUCKET")
    storage: NativeR2Storage | None = None
    if media_bucket is not None:
        storage = NativeR2Storage(
            media_bucket,
            public_base_url=settings.r2_public_base_url or settings.s3_public_base_url,
            app_base_url=settings.public_base_url,
            signing_secret=settings.session_secret,
            default_ttl=settings.s3_presigned_url_ttl_seconds,
        )
        set_storage_override(storage)

    queue_producer = _binding_value(env_obj, "PUBLISH_QUEUE")
    return settings, storage, queue_producer


def _get_app() -> Any:
    global _app
    if _app is None:
        _app = create_app()
    return _app


def _to_plain_dict(body: Any) -> Any:
    if isinstance(body, dict):
        return body
    if hasattr(body, "to_py"):
        return body.to_py()
    return body


class Default(WorkerEntrypoint):
    """Unified Cloudflare Python Worker entrypoint for HTTP/MCP, Queues, and Cron."""

    async def fetch(self, request: Any) -> Any:
        _configure_runtime(self.env)
        app = _get_app()
        return await asgi.fetch(app, request, self.env)

    async def queue(self, batch: Any, env: Any, ctx: Any) -> None:
        del ctx
        settings, storage, _ = _configure_runtime(env)
        queue_name = getattr(batch, "queue", None)
        if is_dlq_batch(queue_name):
            for message in batch.messages:
                handle_dlq_message(_to_plain_dict(message.body))
                message.ack()
            return

        if storage is None:
            logger.error("MEDIA_BUCKET binding is missing; retrying queue batch.")
            for message in batch.messages:
                message.retry()
            return

        cipher = TokenCipher(settings.fernet_key) if settings.fernet_key else None
        for message in batch.messages:
            body = _to_plain_dict(message.body)
            try:
                outcome = await consume_publish_message(
                    body,
                    settings=settings,
                    storage=storage,
                    cipher=cipher,
                )
                if outcome.action == "retry":
                    if outcome.delay_seconds:
                        message.retry(delaySeconds=outcome.delay_seconds)
                    else:
                        message.retry()
                else:
                    message.ack()
            except Exception as exc:
                logger.error(
                    "Queue consumer exception for queue=%s error=%s",
                    queue_name,
                    type(exc).__name__,
                )
                message.retry()

    async def scheduled(self, controller: Any, env: Any, ctx: Any) -> None:
        del ctx
        settings, storage, queue_producer = _configure_runtime(env)
        cron_expr = getattr(controller, "cron", None)
        if is_cleanup_cron(cron_expr) and storage is not None:
            cutoff = utcnow() - timedelta(days=settings.media_orphan_retention_days)
            with get_session() as session:
                deleted = await cleanup_orphaned_media_r2(session, storage, cutoff)
            logger.info("Scheduled orphan media cleanup deleted=%d", deleted)
            return

        summary = await run_scheduled_tick(settings=settings, producer=queue_producer)
        logger.info(
            "Scheduled tick completed recovered=%d created=%d dispatched=%d failed=%d",
            summary["recovered_stale"],
            summary["outbox_created"],
            summary["dispatched"],
            summary["dispatch_failed"],
        )

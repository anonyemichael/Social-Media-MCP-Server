"""Regression tests for safe logging, request correlation and worker liveness."""
from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import select

from src.db import WorkerHeartbeat, get_session
from src.observability import new_request_id, redact_secrets
from src.web_app import create_app
from src import worker


def test_redaction_removes_common_secret_forms() -> None:
    message = (
        "Authorization: Bearer abc.def.ghi "
        "access_token=access-value refresh_token='refresh-value' "
        "client_secret:secret-value password=hunter2 "
        "https://example.test/callback?code=oauth-code"
    )
    safe = redact_secrets(message)
    for secret in (
        "abc.def.ghi",
        "access-value",
        "refresh-value",
        "secret-value",
        "hunter2",
        "oauth-code",
    ):
        assert secret not in safe
    assert safe.count("[REDACTED]") >= 6


def test_request_id_rejects_log_injection_and_bounds_length() -> None:
    assert new_request_id("req-123_abc") == "req-123_abc"
    assert new_request_id("bad id\\nforged=1") != "bad id\\nforged=1"
    assert new_request_id("x" * 65) != "x" * 65


def test_liveness_readiness_and_request_correlation(test_settings) -> None:
    with TestClient(create_app()) as client:
        live = client.get("/health/live", headers={"X-Request-ID": "health-live-1"})
        assert live.status_code == 200
        assert live.json() == {"status": "alive"}
        assert live.headers["X-Request-ID"] == "health-live-1"

        ready = client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"status": "ready", "database": True}
        assert ready.headers.get("X-Request-ID")


def test_worker_heartbeat_persists_without_exception_secrets(
    test_settings, monkeypatch
) -> None:
    monkeypatch.setattr(worker, "_WORKER_ID", "test-worker")
    worker.record_worker_heartbeat(starting=True)
    worker.record_worker_heartbeat(processed_count=3, last_error=None)
    worker.record_worker_heartbeat(last_error="TokenRefreshError")

    with get_session() as session:
        heartbeat = session.execute(
            select(WorkerHeartbeat).where(WorkerHeartbeat.worker_id == "test-worker")
        ).scalar_one()
        assert heartbeat.processed_count == 3
        assert heartbeat.last_error == "TokenRefreshError"
        assert heartbeat.last_seen_at >= heartbeat.started_at

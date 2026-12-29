"""Tests for FastAPI gateway: health, RFC 9728 metadata, /mcp auth challenge, dashboard & CSRF."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from src.db import (
    Platform,
    PostQueue,
    PublishAttempt,
    QueueStatus,
    SocialAccount,
    get_session,
    utcnow,
)
from src.mcp_server import queue_post_for_review
from src.security import verify_signed_payload
from src.web_app import create_app


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match is not None, "CSRF token missing in dashboard HTML"
    return match.group(1)


def _extract_login_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match is not None, "CSRF token missing in login HTML"
    return match.group(1)


def test_health_metadata_and_mcp_401_challenge(test_settings: object) -> None:
    app = create_app()
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.headers["x-content-type-options"] == "nosniff"
        assert health.headers["x-frame-options"] == "DENY"
        assert health.json()["status"] == "ok"
        assert health.json()["dry_run"] is True

        meta = client.get("/.well-known/oauth-protected-resource")
        assert meta.status_code == 200
        body = meta.json()
        assert body["resource"] == "https://example.com/mcp"
        assert body["authorization_servers"] == ["https://idp.example.com"]

        unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert unauth.status_code == 401
        assert "resource_metadata=" in unauth.headers.get("www-authenticate", "")


def test_mcp_no_trailing_slash_returns_200(test_settings: object, monkeypatch: object) -> None:
    from src.config import get_settings

    monkeypatch.setenv("AUTH_DISABLED", "true")  # type: ignore[attr-defined]
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            follow_redirects=False,
        )
        assert resp.status_code == 200
        assert "list_connected_handles" in resp.text
        assert "approve_or_reject_post" in resp.text


def test_dashboard_login_csrf_and_approve_flow(
    seeded_accounts: dict[Platform, SocialAccount],
) -> None:
    x_id = str(seeded_accounts[Platform.X].id)
    future_iso = (datetime.now(UTC) + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    queued = queue_post_for_review(
        account_id=x_id, caption="Ship day!", scheduled_for_iso=future_iso
    )
    queue_id = queued["queue_id"]

    app = create_app()
    with TestClient(app) as client:
        # Unauthenticated dashboard redirects to /login
        redir = client.get("/dashboard", follow_redirects=False)
        assert redir.status_code == 303
        assert redir.headers["cache-control"] == "no-store"
        assert redir.headers["location"] == "/login"

        # Login form issues a short-lived pre-authentication CSRF cookie/token.
        missing_login_csrf = client.post(
            "/login", data={"admin_token": "test-admin-secret-token"}
        )
        assert missing_login_csrf.status_code == 422
        login_page = client.get("/login")
        login_csrf = _extract_login_csrf(login_page.text)

        # Bad admin token returns 401 after CSRF validation.
        bad_login = client.post(
            "/login",
            data={"admin_token": "wrong", "csrf_token": login_csrf},
            follow_redirects=False,
        )
        assert bad_login.status_code == 401

        # Valid login sets session cookie
        good_login = client.post(
            "/login",
            data={"admin_token": "test-admin-secret-token", "csrf_token": login_csrf},
            follow_redirects=False
        )
        assert good_login.status_code == 303
        assert good_login.headers["location"] == "/dashboard"

        dash = client.get("/dashboard?status=pending_review")
        assert dash.status_code == 200
        assert "Ship day!" in dash.text
        csrf = _extract_csrf(dash.text)

        # Logout is protected by the same session-bound CSRF token as other admin mutations.
        bad_logout = client.post("/logout", data={"csrf_token": "bad-token"})
        assert bad_logout.status_code == 403
        assert client.get("/dashboard").status_code == 200

        ok_logout = client.post("/logout", data={"csrf_token": csrf}, follow_redirects=False)
        assert ok_logout.status_code == 303
        assert ok_logout.headers["location"] == "/login"
        assert client.get("/dashboard", follow_redirects=False).status_code == 303

        # Sign in again to continue the dashboard approval flow.
        login_page = client.get("/login")
        login_csrf = _extract_login_csrf(login_page.text)
        client.post(
            "/login",
            data={"admin_token": "test-admin-secret-token", "csrf_token": login_csrf},
        )
        dash = client.get("/dashboard?status=pending_review")
        csrf = _extract_csrf(dash.text)

        # Missing/bad CSRF rejected
        bad_csrf = client.post(
            f"/dashboard/posts/{queue_id}/approve",
            data={"csrf_token": "bad-token"},
        )
        assert bad_csrf.status_code == 403

        # Valid approve returns HTMX card partial with approved badge
        ok_approve = client.post(
            f"/dashboard/posts/{queue_id}/approve",
            data={"csrf_token": csrf},
        )
        assert ok_approve.status_code == 200
        assert "approved" in ok_approve.text

        audit_resp = client.get(f"/dashboard/posts/{queue_id}/audit")
        assert audit_resp.status_code == 200
        assert "web_admin" in audit_resp.text
        assert "post_approved" in audit_resp.text



def test_social_oauth_pkce_verifier_is_not_exposed_in_state(
    test_settings: object, monkeypatch: object
) -> None:
    import src.web_app as web_app

    class FakeAdapter:
        def build_auth_url(self, state: str, code_challenge: str, redirect_uri: str) -> str:
            return (
                "https://provider.example/authorize?"
                f"state={state}&code_challenge={code_challenge}"
            )

    monkeypatch.setattr(web_app, "get_adapter", lambda *_args, **_kwargs: FakeAdapter())
    app = create_app()
    with TestClient(app) as client:
        login_page = client.get("/login")
        login_csrf = _extract_login_csrf(login_page.text)
        client.post(
            "/login",
            data={"admin_token": "test-admin-secret-token", "csrf_token": login_csrf},
        )

        response = client.get("/connect/x", follow_redirects=False)
        assert response.status_code == 302
        provider_state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
        signed_cookie = client.cookies.get("social_mcp_oauth_state")
        assert signed_cookie
        assert provider_state != signed_cookie
        state_data = verify_signed_payload(signed_cookie, test_settings.session_secret)  # type: ignore[attr-defined]
        assert state_data is not None
        assert state_data["state"] == provider_state
        assert isinstance(state_data["verifier"], str)
        assert len(state_data["verifier"]) >= 43


def test_ambiguous_publish_requires_platform_check_before_retry(
    seeded_accounts: dict[Platform, SocialAccount],
) -> None:
    account = seeded_accounts[Platform.X]
    with get_session() as session:
        post = PostQueue(
            account_id=account.id,
            platform=Platform.X.value,
            caption="Potentially published post",
            scheduled_for_utc=utcnow(),
            status=QueueStatus.RECONCILIATION_REQUIRED,
            error_message="Publishing outcome is unknown.",
        )
        session.add(post)
        session.flush()
        session.add(PublishAttempt(
            queue_id=post.id, attempt_number=1, idempotency_key="c" * 64,
            state="ambiguous", started_at=utcnow(), finished_at=utcnow(),
        ))
        queue_uuid = post.id
        queue_id = str(queue_uuid)

    app = create_app()
    with TestClient(app) as client:
        login_csrf = _extract_login_csrf(client.get("/login").text)
        client.post(
            "/login",
            data={"admin_token": "test-admin-secret-token", "csrf_token": login_csrf},
        )
        dashboard = client.get("/dashboard?status=reconciliation_required")
        assert dashboard.status_code == 200
        assert "Check the destination platform" in dashboard.text
        csrf = _extract_csrf(dashboard.text)

        missing_confirmation = client.post(
            f"/dashboard/posts/{queue_id}/retry",
            data={"csrf_token": csrf},
        )
        assert missing_confirmation.status_code == 409

        confirmed = client.post(
            f"/dashboard/posts/{queue_id}/retry",
            data={"csrf_token": csrf, "confirm_not_published": "true"},
        )
        assert confirmed.status_code == 200
        assert "approved" in confirmed.text

    with get_session() as session:
        saved = session.get(PostQueue, uuid.UUID(queue_id))
        attempt = session.query(PublishAttempt).filter_by(queue_id=uuid.UUID(queue_id)).one()
        assert saved is not None
        assert saved.status == QueueStatus.APPROVED
        assert attempt.state == "reconciled_absent"


def test_ambiguous_publish_can_be_marked_published_after_verification(
    seeded_accounts: dict[Platform, SocialAccount],
) -> None:
    account = seeded_accounts[Platform.X]
    with get_session() as session:
        post = PostQueue(
            account_id=account.id,
            platform=Platform.X.value,
            caption="Confirmed published post",
            scheduled_for_utc=utcnow(),
            status=QueueStatus.RECONCILIATION_REQUIRED,
            error_message="Publishing outcome is unknown.",
        )
        session.add(post)
        session.flush()
        session.add(PublishAttempt(
            queue_id=post.id, attempt_number=1, idempotency_key="d" * 64,
            state="ambiguous", started_at=utcnow(), finished_at=utcnow(),
        ))
        queue_id = str(post.id)

    app = create_app()
    with TestClient(app) as client:
        login_csrf = _extract_login_csrf(client.get("/login").text)
        client.post(
            "/login",
            data={"admin_token": "test-admin-secret-token", "csrf_token": login_csrf},
        )
        dashboard = client.get("/dashboard?status=reconciliation_required")
        csrf = _extract_csrf(dashboard.text)
        response = client.post(
            f"/dashboard/posts/{queue_id}/reconcile-published",
            data={
                "csrf_token": csrf,
                "platform_post_id": "tweet_123",
                "published_url": "https://x.com/example/status/tweet_123",
            },
        )
        assert response.status_code == 200
        assert "published" in response.text

    with get_session() as session:
        saved = session.get(PostQueue, uuid.UUID(queue_id))
        assert saved is not None
        assert saved.status == QueueStatus.PUBLISHED
        assert saved.platform_post_id == "tweet_123"
        assert saved.published_url == "https://x.com/example/status/tweet_123"
        assert saved.published_at is not None
        attempt = session.query(PublishAttempt).filter_by(queue_id=uuid.UUID(queue_id)).one()
        assert attempt.state == "published"
        assert attempt.platform_post_id == "tweet_123"

def test_dashboard_can_cancel_pending_post_with_csrf(
    seeded_accounts: dict[Platform, SocialAccount],
) -> None:
    account = seeded_accounts[Platform.X]
    with get_session() as session:
        post = PostQueue(
            account_id=account.id,
            platform=Platform.X.value,
            caption="Cancel from dashboard",
            scheduled_for_utc=utcnow() + timedelta(hours=1),
            status=QueueStatus.PENDING_REVIEW,
        )
        session.add(post)
        session.flush()
        queue_id = str(post.id)

    with TestClient(create_app()) as client:
        login_csrf = _extract_login_csrf(client.get("/login").text)
        client.post(
            "/login",
            data={"admin_token": "test-admin-secret-token", "csrf_token": login_csrf},
        )
        dashboard = client.get("/dashboard?status=pending_review")
        csrf = _extract_csrf(dashboard.text)
        response = client.post(
            f"/dashboard/posts/{queue_id}/cancel",
            data={"csrf_token": csrf},
        )
        assert response.status_code == 200
        assert "cancelled" in response.text

    with get_session() as session:
        saved = session.get(PostQueue, uuid.UUID(queue_id))
        assert saved is not None
        assert saved.status == QueueStatus.CANCELLED


def test_dashboard_shows_real_queue_counts_and_recent_staged_media(
    seeded_accounts: dict[Platform, SocialAccount], sample_image: object,
) -> None:
    account = seeded_accounts[Platform.X]
    with get_session() as session:
        session.add(PostQueue(
            account_id=account.id,
            platform=Platform.X.value,
            caption="Dashboard count fixture",
            scheduled_for_utc=utcnow(),
            status=QueueStatus.PENDING_REVIEW,
        ))

    app = create_app()
    with TestClient(app) as client:
        login_csrf = _extract_login_csrf(client.get("/login").text)
        client.post(
            "/login",
            data={"admin_token": "test-admin-secret-token", "csrf_token": login_csrf},
        )
        response = client.get("/dashboard?status=pending_review")
        assert response.status_code == 200
        assert "Dashboard count fixture" in response.text
        assert "Recent media library" in response.text
        assert "image/png" in response.text
        assert "Needs review" in response.text
        assert "Simulation mode enabled" in response.text
        assert "name=\"csrf_token\"" in response.text

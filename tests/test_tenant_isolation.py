"""Cross-tenant isolation regression tests for MCP tools."""
from __future__ import annotations

from datetime import timedelta

from src.db import Platform, PostQueue, QueueStatus, SocialAccount, get_session, utcnow
from src.mcp_server import get_queued_post, list_connected_handles, list_review_queue
from src.tenant import reset_authenticated_owner_sub, set_authenticated_owner_sub


def test_connected_handles_are_scoped_to_verified_tenant(seeded_accounts, cipher) -> None:
    with get_session() as session:
        other = SocialAccount(
            owner_sub="tenant-other",
            platform=Platform.X,
            platform_user_id="other-tenant-x-user",
            handle="@other_tenant",
            access_token_enc=cipher.encrypt("other-access"),
            refresh_token_enc=cipher.encrypt("other-refresh"),
            token_expires_at=utcnow() + timedelta(days=10),
            is_active=True,
        )
        session.add(other)
        session.flush()
        other_id = str(other.id)

    assert all(item["account_id"] != other_id for item in list_connected_handles())

    token = set_authenticated_owner_sub("tenant-other")
    try:
        visible = list_connected_handles()
        assert [item["account_id"] for item in visible] == [other_id]
    finally:
        reset_authenticated_owner_sub(token)


def test_queue_lookup_and_listing_cannot_cross_tenant(seeded_accounts) -> None:
    with get_session() as session:
        other_account = SocialAccount(
            owner_sub="tenant-other",
            platform=Platform.X,
            platform_user_id="other-tenant-x-user-2",
            handle="@other_tenant_2",
            access_token_enc="encrypted",
            refresh_token_enc=None,
            token_expires_at=utcnow() + timedelta(days=10),
            is_active=True,
        )
        session.add(other_account)
        session.flush()
        post = PostQueue(
            account_id=other_account.id,
            platform=Platform.X.value,
            caption="Private tenant post",
            scheduled_for_utc=utcnow() + timedelta(hours=2),
            status=QueueStatus.PENDING_REVIEW,
        )
        session.add(post)
        session.flush()
        post_id = str(post.id)

    result = get_queued_post(post_id)
    assert result["ok"] is False
    assert result["error"]["code"] == "not_found"
    assert list_review_queue(status="pending_review") == []

    token = set_authenticated_owner_sub("tenant-other")
    try:
        result = get_queued_post(post_id)
        assert result["ok"] is True
        assert result["data"]["queue_id"] == post_id
        assert len(list_review_queue(status="pending_review")) == 1
    finally:
        reset_authenticated_owner_sub(token)

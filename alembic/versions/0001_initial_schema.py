"""Initial schema for social_accounts, staged_media, post_queue, and audit_logs.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-29 00:00:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "social_accounts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("platform_user_id", sa.String(length=255), nullable=False),
        sa.Column("handle", sa.String(length=255), nullable=False),
        sa.Column("access_token_enc", sa.Text(), nullable=False),
        sa.Column("refresh_token_enc", sa.Text(), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("extra_metadata", JSONType, nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("platform", "platform_user_id", name="uq_social_account_platform_user"),
    )

    op.create_table(
        "staged_media",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("r2_key", sa.String(length=512), nullable=False, unique=True),
        sa.Column("public_url", sa.Text(), nullable=False),
        sa.Column("media_type", sa.String(length=16), nullable=False),
        sa.Column("mime_type", sa.String(length=128), nullable=False),
        sa.Column("file_size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column("width", sa.Integer(), nullable=True),
        sa.Column("height", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "post_queue",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "account_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("social_accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column("caption", sa.Text(), nullable=False),
        sa.Column(
            "media_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("staged_media.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("scheduled_for_utc", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending_review"),
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("platform_post_id", sa.String(length=255), nullable=True),
        sa.Column("published_url", sa.Text(), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_post_queue_scheduled_for_utc", "post_queue", ["scheduled_for_utc"])
    op.create_index("ix_post_queue_status", "post_queue", ["status"])
    op.create_index(
        "ix_post_queue_status_scheduled", "post_queue", ["status", "scheduled_for_utc"]
    )

    op.create_table(
        "audit_logs",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("queue_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=128), nullable=False),
        sa.Column("details", JSONType, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_audit_logs_queue_id", "audit_logs", ["queue_id"])


def downgrade() -> None:
    op.drop_index("ix_audit_logs_queue_id", table_name="audit_logs")
    op.drop_table("audit_logs")
    op.drop_index("ix_post_queue_status_scheduled", table_name="post_queue")
    op.drop_index("ix_post_queue_status", table_name="post_queue")
    op.drop_index("ix_post_queue_scheduled_for_utc", table_name="post_queue")
    op.drop_table("post_queue")
    op.drop_table("staged_media")
    op.drop_table("social_accounts")

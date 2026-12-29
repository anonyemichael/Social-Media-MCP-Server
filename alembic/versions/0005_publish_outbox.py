"""Add transactional publish_outbox table for Cloudflare Queues integration.

Revision ID: 0005_publish_outbox
Revises: 0004_merge_production_readiness_heads
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005_publish_outbox"
down_revision: str = "0004_merge_production_readiness_heads"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    json_type = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
    op.create_table(
        "publish_outbox",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "queue_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("post_queue.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column(
            "event_type",
            sa.String(length=64),
            nullable=False,
            server_default="publish_post",
        ),
        sa.Column("payload", json_type, nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "enqueued",
                "processing",
                "completed",
                "dead_letter",
                "cancelled",
                name="outbox_status_enum",
                native_enum=False,
                length=24,
            ),
            nullable=False,
            server_default="pending",
        ),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("enqueued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("queue_message_id", sa.String(length=128), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("idempotency_key", name="uq_publish_outbox_idempotency_key"),
    )
    op.create_index(
        "ix_publish_outbox_status_available",
        "publish_outbox",
        ["status", "available_at"],
    )
    op.create_index(
        "ix_publish_outbox_queue_status",
        "publish_outbox",
        ["queue_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_publish_outbox_queue_status", table_name="publish_outbox")
    op.drop_index("ix_publish_outbox_status_available", table_name="publish_outbox")
    op.drop_table("publish_outbox")

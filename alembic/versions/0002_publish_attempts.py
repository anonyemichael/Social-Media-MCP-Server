"""Persist publication attempts for crash-safe publishing recovery.

Revision ID: 0002_publish_attempts
Revises: 0001_initial_schema
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_publish_attempts"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "publish_attempts",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "queue_id", sa.Uuid(as_uuid=True),
            sa.ForeignKey("post_queue.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("attempt_number", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=24), nullable=False, server_default="started"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("platform_post_id", sa.String(length=255), nullable=True),
        sa.Column("published_url", sa.Text(), nullable=True),
        sa.Column("error_type", sa.String(length=128), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.UniqueConstraint("queue_id", "attempt_number", name="uq_publish_attempt_queue_number"),
    )
    op.create_index("ix_publish_attempts_idempotency_key", "publish_attempts", ["idempotency_key"])
    op.create_index("ix_publish_attempt_queue_state", "publish_attempts", ["queue_id", "state"])


def downgrade() -> None:
    op.drop_index("ix_publish_attempt_queue_state", table_name="publish_attempts")
    op.drop_index("ix_publish_attempts_idempotency_key", table_name="publish_attempts")
    op.drop_table("publish_attempts")

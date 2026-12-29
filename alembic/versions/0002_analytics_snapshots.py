"""Add append-only platform analytics snapshots.

Revision ID: 0002_analytics_snapshots
Revises: 0001_initial_schema
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0002_analytics_snapshots"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")


def upgrade() -> None:
    op.create_table(
        "analytics_snapshots",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("post_queue_id", sa.Uuid(as_uuid=True),
                  sa.ForeignKey("post_queue.id", ondelete="CASCADE"), nullable=False),
        sa.Column("account_id", sa.Uuid(as_uuid=True),
                  sa.ForeignKey("social_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("platform", sa.String(length=32), nullable=False),
        sa.Column("captured_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("metrics", JSONType, nullable=False),
        sa.Column("available_metrics", JSONType, nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("source", sa.String(length=64), nullable=False),
    )
    op.create_index("ix_analytics_snapshots_captured_at", "analytics_snapshots", ["captured_at"])
    op.create_index(
        "ix_analytics_snapshots_account_captured",
        "analytics_snapshots",
        ["account_id", "captured_at"],
    )
    op.create_index(
        "ix_analytics_snapshots_post_captured",
        "analytics_snapshots",
        ["post_queue_id", "captured_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_analytics_snapshots_post_captured", table_name="analytics_snapshots")
    op.drop_index("ix_analytics_snapshots_account_captured", table_name="analytics_snapshots")
    op.drop_index("ix_analytics_snapshots_captured_at", table_name="analytics_snapshots")
    op.drop_table("analytics_snapshots")

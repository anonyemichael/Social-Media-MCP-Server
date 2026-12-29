"""Add indexes for per-account rate-capacity checks and remove a redundant index.

Revision ID: 0002_performance_indexes
Revises: 0001_initial_schema
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_performance_indexes"
down_revision: str | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The composite status/schedule index already supports status-prefix lookups.
    op.drop_index("ix_post_queue_status", table_name="post_queue")
    op.create_index(
        "ix_post_queue_account_status_published",
        "post_queue",
        ["account_id", "status", "published_at"],
    )
    op.create_index(
        "ix_post_queue_account_status_updated_id",
        "post_queue",
        ["account_id", "status", "updated_at", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_post_queue_account_status_updated_id", table_name="post_queue")
    op.drop_index("ix_post_queue_account_status_published", table_name="post_queue")
    op.create_index("ix_post_queue_status", "post_queue", ["status"])

"""Add queue priority and request-level scheduling idempotency.

Revision ID: 0003_scheduling_controls
Revises: 0001_initial_schema
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision: str = "0003_scheduling_controls"
down_revision: str | None = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "post_queue",
        sa.Column("priority", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "post_queue",
        sa.Column("request_fingerprint", sa.String(length=64), nullable=True),
    )
    op.create_unique_constraint(
        "uq_post_queue_request_fingerprint",
        "post_queue",
        ["request_fingerprint"],
    )
    op.create_index(
        "ix_post_queue_status_priority_scheduled",
        "post_queue",
        ["status", "priority", "scheduled_for_utc"],
    )


def downgrade() -> None:
    op.drop_index("ix_post_queue_status_priority_scheduled", table_name="post_queue")
    op.drop_constraint("uq_post_queue_request_fingerprint", "post_queue", type_="unique")
    op.drop_column("post_queue", "request_fingerprint")
    op.drop_column("post_queue", "priority")

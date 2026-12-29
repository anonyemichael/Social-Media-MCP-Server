"""Add optional SHA-256 fingerprint to staged media.

Revision ID: 0002_media_fingerprint
Revises: 0001_initial_schema
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision: str = "0002_media_fingerprint"
down_revision: str | None = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("staged_media", sa.Column("sha256", sa.String(length=64), nullable=True))
    op.create_index("ix_staged_media_sha256", "staged_media", ["sha256"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_staged_media_sha256", table_name="staged_media")
    op.drop_column("staged_media", "sha256")

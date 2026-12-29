"""Add tenant ownership to social accounts and staged media.

Revision ID: 0002_tenant_ownership
Revises: 0001_initial_schema
"""
from __future__ import annotations

import os
import re

from alembic import op
import sqlalchemy as sa

revision: str = "0002_tenant_ownership"
down_revision: str | None = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    legacy_owner = (os.getenv("ALLOWED_OWNER_SUB") or "__unassigned__").strip()
    if not legacy_owner or not re.fullmatch(r"[A-Za-z0-9|._:@+-]{1,255}", legacy_owner):
        raise RuntimeError(
            "ALLOWED_OWNER_SUB must be configured with a safe OAuth subject before "
            "migrating existing single-tenant data."
        )

    op.add_column(
        "social_accounts",
        sa.Column("owner_sub", sa.String(length=255), nullable=False, server_default="__unassigned__"),
    )
    op.add_column(
        "staged_media",
        sa.Column("owner_sub", sa.String(length=255), nullable=False, server_default="__unassigned__"),
    )
    owner_literal = "'" + legacy_owner.replace("'", "''") + "'"
    op.execute(f"UPDATE social_accounts SET owner_sub = {owner_literal}")
    op.execute(f"UPDATE staged_media SET owner_sub = {owner_literal}")
    op.alter_column("social_accounts", "owner_sub", server_default=None)
    op.alter_column("staged_media", "owner_sub", server_default=None)

    op.drop_constraint(
        "uq_social_account_platform_user", "social_accounts", type_="unique"
    )
    op.create_unique_constraint(
        "uq_social_account_owner_platform_user",
        "social_accounts",
        ["owner_sub", "platform", "platform_user_id"],
    )
    op.create_index("ix_social_accounts_owner_sub", "social_accounts", ["owner_sub"])
    op.create_index("ix_staged_media_owner_sub", "staged_media", ["owner_sub"])


def downgrade() -> None:
    op.drop_index("ix_staged_media_owner_sub", table_name="staged_media")
    op.drop_index("ix_social_accounts_owner_sub", table_name="social_accounts")
    op.drop_constraint(
        "uq_social_account_owner_platform_user", "social_accounts", type_="unique"
    )
    op.create_unique_constraint(
        "uq_social_account_platform_user",
        "social_accounts",
        ["platform", "platform_user_id"],
    )
    op.drop_column("staged_media", "owner_sub")
    op.drop_column("social_accounts", "owner_sub")

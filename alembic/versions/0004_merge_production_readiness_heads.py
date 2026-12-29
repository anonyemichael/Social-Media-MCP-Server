"""Merge independent production-readiness feature migrations.

Revision ID: 0004_merge_production_readiness_heads
Revises: 0002_media_fingerprint, 0002_publish_attempts, 0002_tenant_ownership,
         0002_worker_heartbeat, 0002_analytics_snapshots, 0002_performance_indexes,
         0003_scheduling_controls
"""
from __future__ import annotations

from collections.abc import Sequence

revision: str = "0004_merge_production_readiness_heads"
down_revision: tuple[str, ...] = (
    "0002_media_fingerprint",
    "0002_publish_attempts",
    "0002_tenant_ownership",
    "0002_worker_heartbeat",
    "0002_analytics_snapshots",
    "0002_performance_indexes",
    "0003_scheduling_controls",
)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """No schema operations: this revision joins already-applied feature heads."""


def downgrade() -> None:
    """No schema operations; downgrade individual feature revisions explicitly."""

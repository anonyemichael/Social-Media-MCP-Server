"""Prune unreferenced staged media and abandoned multipart uploads.

Run periodically with cron or the host's built-in scheduler.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from src.config import get_settings
from src.db import get_session
from src.storage import S3R2Storage, cleanup_orphaned_media


def main() -> None:
    settings = get_settings()
    storage = S3R2Storage(settings)
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=settings.media_orphan_retention_days)
    multipart_cutoff = now - timedelta(hours=24)
    with get_session() as session:
        deleted_media = cleanup_orphaned_media(session, storage, cutoff)
    aborted_uploads = storage.abort_incomplete_uploads(multipart_cutoff)
    print(
        f"Removed {deleted_media} unreferenced media object(s); "
        f"aborted {aborted_uploads} stale multipart upload(s)."
    )


if __name__ == "__main__":
    main()

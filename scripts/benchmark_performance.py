"""Reproducible local benchmark for the queue indexes used by worker hot paths."""
from __future__ import annotations

import argparse
import statistics
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from src.db import Base, Platform, PostQueue, QueueStatus, SocialAccount

INDEXES = (
    "ix_post_queue_account_status_published",
    "ix_post_queue_account_status_updated_id",
)


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int((len(ordered) - 1) * fraction))]


def measure(
    session: Session, query: str, params: dict[str, object], iterations: int
) -> dict[str, float]:
    samples: list[float] = []
    for _ in range(iterations):
        start = time.perf_counter()
        session.execute(text(query), params).all()
        samples.append((time.perf_counter() - start) * 1000)
    return {
        "p50_ms": round(statistics.median(samples), 3),
        "p95_ms": round(percentile(samples, 0.95), 3),
        "mean_ms": round(statistics.mean(samples), 3),
    }


def run(rows: int, iterations: int) -> None:
    with tempfile.TemporaryDirectory(prefix="social-mcp-bench-") as tmp:
        engine = create_engine(f"sqlite:///{Path(tmp) / 'benchmark.db'}")
        Base.metadata.create_all(engine)
        account_id = uuid.uuid4()
        now = datetime.now(UTC).replace(tzinfo=None)
        with Session(engine) as session:
            session.add(
                SocialAccount(
                    id=account_id,
                    platform=Platform.X,
                    platform_user_id="benchmark-account",
                    handle="@benchmark",
                    access_token_enc="not-a-real-token",
                    token_expires_at=now + timedelta(days=30),
                    is_active=True,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            statuses = list(QueueStatus)
            published_index = statuses.index(QueueStatus.PUBLISHED)
            batch = [
                {
                    "id": uuid.uuid4(),
                    "account_id": account_id,
                    "platform": "x",
                    "caption": "synthetic benchmark row",
                    "scheduled_for_utc": now - timedelta(minutes=index % 120),
                    "status": statuses[index % len(statuses)].name,
                    "retry_count": 0,
                    "created_at": now,
                    "updated_at": now - timedelta(seconds=index % 3600),
                    "published_at": now - timedelta(minutes=index % 60)
                    if index % len(statuses) == published_index else None,
                }
                for index in range(rows)
            ]
            session.execute(PostQueue.__table__.insert(), batch)
            session.commit()

            for index_name in INDEXES:
                session.execute(text(f"DROP INDEX IF EXISTS {index_name}"))
            session.commit()
            params = {"account_id": account_id.hex, "cutoff": now - timedelta(hours=1)}
            queries = {
                "published_count": """
                    SELECT count(id) FROM post_queue
                    WHERE account_id = :account_id AND status = 'PUBLISHED'
                      AND published_at >= :cutoff
                """,
                "inflight_count": """
                    SELECT count(id) FROM post_queue
                    WHERE account_id = :account_id
                      AND status IN ('PUBLISHING', 'RECONCILIATION_REQUIRED')
                      AND updated_at >= :cutoff
                """,
            }
            print(f"dataset_rows={rows} iterations={iterations} database=SQLite")
            print("before (existing schema indexes)")
            before = {
                name: measure(session, query, params, iterations)
                for name, query in queries.items()
            }
            for name, metrics in before.items():
                print(f"{name}: {metrics}")

            session.execute(text(
                "CREATE INDEX ix_post_queue_account_status_published "
                "ON post_queue (account_id, status, published_at)"
            ))
            session.execute(text(
                "CREATE INDEX ix_post_queue_account_status_updated_id "
                "ON post_queue (account_id, status, updated_at, id)"
            ))
            session.commit()
            print("after (optimized per-account indexes)")
            after = {
                name: measure(session, query, params, iterations)
                for name, query in queries.items()
            }
            for name, metrics in after.items():
                print(f"{name}: {metrics}")
            for name in queries:
                old = before[name]["p95_ms"]
                new = after[name]["p95_ms"]
                change = ((old - new) / old * 100) if old else 0.0
                print(f"{name}_p95_improvement_percent={change:.1f}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rows", type=int, default=20000)
    parser.add_argument("--iterations", type=int, default=200)
    args = parser.parse_args()
    if args.rows < 100 or args.iterations < 5:
        parser.error("--rows must be >= 100 and --iterations must be >= 5")
    run(args.rows, args.iterations)

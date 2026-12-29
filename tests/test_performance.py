"""PostgreSQL concurrency checks for queue claims and account rate reservations."""
from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import src.worker as worker
from src.db import Base, Platform, PostQueue, QueueStatus, SocialAccount, utcnow


@pytest.mark.skipif(not os.getenv("TEST_POSTGRES_URL"), reason="PostgreSQL integration URL not set")
def test_postgres_concurrent_claims_and_account_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multiple worker threads claim unique jobs and serialize account rate checks."""
    engine = create_engine(
        os.environ["TEST_POSTGRES_URL"],
        pool_size=12,
        max_overflow=0,
        pool_pre_ping=True,
    )
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    @contextmanager
    def postgres_session() -> Iterator[Session]:
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    monkeypatch.setattr(worker, "get_session", postgres_session)

    try:
        now = utcnow()
        account_id = uuid.uuid4()
        with factory.begin() as session:
            account = SocialAccount(
                id=account_id,
                platform=Platform.X,
                platform_user_id=f"perf-{account_id}",
                handle="@perf-test",
                access_token_enc="encrypted-test-token",
                token_expires_at=now + timedelta(days=1),
                is_active=True,
            )
            session.add(account)
            session.add_all(
                PostQueue(
                    account_id=account_id,
                    platform=Platform.X.value,
                    caption=f"concurrent claim {index}",
                    scheduled_for_utc=now - timedelta(minutes=1),
                    status=QueueStatus.APPROVED,
                    updated_at=now,
                )
                for index in range(32)
            )

        with ThreadPoolExecutor(max_workers=8) as executor:
            claim_batches = list(executor.map(lambda _: worker.claim_due_posts(4), range(8)))
        claimed_ids = [post_id for batch in claim_batches for post_id in batch]
        assert len(claimed_ids) == 32
        assert len(set(claimed_ids)) == 32

        with ThreadPoolExecutor(max_workers=8) as executor:
            capacity_results = list(
                executor.map(
                    lambda post_id: worker._has_account_rate_capacity(
                        post_id, account_id, max_posts_per_hour=3
                    ),
                    claimed_ids,
                )
            )
        assert sum(capacity_results) == 3
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()

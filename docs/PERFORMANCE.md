# Performance and scalability (Phase 13)

## Phase summary

Phase 13 improves queue throughput and database efficiency while preserving publishing correctness, account isolation, and existing media-security controls.

### Delivered
- PostgreSQL queue claims use a bounded, ordered `UPDATE ... RETURNING` statement with `FOR UPDATE SKIP LOCKED`, avoiding competing workers claiming the same queue item.
- Worker publishing runs concurrently within the configurable `WORKER_CONCURRENCY` bound (default 4). Database claim transactions finish before provider network calls.
- PostgreSQL connection pooling is bounded and configurable through `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `DB_POOL_TIMEOUT_SECONDS`, and `DB_POOL_RECYCLE_SECONDS`.
- Account/status/time indexes support hourly published and in-flight capacity checks; a redundant standalone status index was removed.
- Dashboard queue results are paginated at 50 posts per page.
- Added a repeatable benchmark harness and PostgreSQL 16 integration coverage for concurrent claims and per-account capacity reservations.

### Validation
- CI lint and test suite passed: **65 tests**.
- PostgreSQL 16 concurrency integration test passed.
- Alembic PostgreSQL offline DDL validation passed.
- SQLite benchmark (10,000 synthetic rows, 50 iterations):
  - Published-count p95: 0.770 ms before → 0.516 ms after (**33.0% faster**).
  - In-flight-count p95: 1.352 ms before → 0.161 ms after (**88.1% faster**).

These are synthetic SQLite measurements from a single CI runner, not production PostgreSQL latency or throughput claims. Production acceptance should repeat the benchmark against representative PostgreSQL data and inspect `EXPLAIN (ANALYZE, BUFFERS)`.

### Correctness, security, and trade-offs
- Existing hourly account limits, token handling, ambiguous publishing reconciliation, and media SSRF/size controls remain in place.
- No platform API caching was introduced without a safe invalidation contract.
- Worker concurrency increases provider request and memory pressure; size it against provider limits and deployment capacity.
- Pool capacity is per process: account for web/worker process count and replicas when setting pool limits.
- Indexes improve targeted reads at the cost of storage and write amplification.
- Media downloads remain streamed/chunked rather than buffered fully in memory.

## Reproducible benchmark

Run `python scripts/benchmark_performance.py --rows 20000 --iterations 200`.

The harness creates a disposable SQLite database, loads synthetic queue rows, and measures hourly-capacity count queries before and after adding the account-leading indexes. It prints p50/p95/mean latency and p95 percentage change. It never connects to the configured application database or external platforms.

## Baseline and measurement limits

The pre-change schema did not have account-leading composite indexes for the two hourly-capacity count queries. The benchmark compares both index layouts against the same dataset on the same runner. No production latency or throughput improvement is claimed until a representative PostgreSQL run records measurements.

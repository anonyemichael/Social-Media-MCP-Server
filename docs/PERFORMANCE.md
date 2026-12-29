# Performance and scalability (Phase 13)

## Changes

- PostgreSQL queue claiming uses a bounded, ordered `UPDATE ... RETURNING` statement fed by a `FOR UPDATE SKIP LOCKED` CTE. Row locks are released when the claim transaction commits; network uploads remain outside database transactions.
- Worker publishing is concurrent within the configurable `WORKER_CONCURRENCY` bound (default 4). Every job retains the existing per-account hourly-capacity reservation and ambiguous-outcome reconciliation.
- PostgreSQL connection pooling is bounded and configurable: `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=5`, `DB_POOL_TIMEOUT_SECONDS=30`, and `DB_POOL_RECYCLE_SECONDS=1800`. SQLite retains dialect-specific defaults.
- Added account/status/time indexes for hourly published and in-flight counts. Removed the standalone status index because the existing `(status, scheduled_for_utc)` index supports status-prefix lookups.
- Dashboard queue results are paginated at 50 posts per page.

## Reproducible benchmark

Run `python scripts/benchmark_performance.py --rows 20000 --iterations 200`.

The harness creates a disposable SQLite database, loads synthetic queue rows, and measures hourly-capacity count queries before and after adding the account-leading indexes. It prints p50/p95/mean latency and p95 percentage change. It never connects to the configured application database or external platforms.

CI ran the 10,000-row / 50-iteration smoke benchmark on GitHub Actions (SQLite): published-count p95 fell from 0.901 ms to 0.567 ms (37.1%); in-flight-count p95 fell from 1.464 ms to 0.191 ms (87.0%). These are synthetic SQLite measurements from one CI runner, not production latency claims. Production acceptance should repeat against disposable PostgreSQL data and inspect `EXPLAIN (ANALYZE, BUFFERS)`. The CI suite also exercises concurrent PostgreSQL queue claims and account-capacity reservations against a disposable PostgreSQL 16 service.

## Baseline and trade-offs

The pre-change schema did not have account-leading composite indexes for the two hourly-capacity count queries. The benchmark compares both index layouts against the same dataset on the same runner. No production latency or throughput improvement is claimed until a representative PostgreSQL run records measurements.

The pool permits up to `DB_POOL_SIZE + DB_MAX_OVERFLOW` connections per process. Account for web and worker processes and replica count when sizing. Higher worker concurrency increases simultaneous provider requests, memory use and database demand; it does not bypass provider or account rate limits. Indexes add storage and write amplification. Media downloads remain chunked to disk with existing byte and SSRF controls; no unverified API-response caching was introduced.

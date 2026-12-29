# Analytics and reporting

## Overview

Analytics are collected on demand from official provider APIs. Each collection writes a new
immutable row to `analytics_snapshots`; existing measurements are never updated or replaced.
The `captured_at` timestamp is UTC. A snapshot records the provider, status, exact returned
numeric metrics, the available metric names, and a sanitized reason when data is unavailable.

## MCP tools

- `refresh_post_analytics(account_id, queue_id?)`: refreshes up to 50 published posts for
  one connected account, or one selected published post. It never treats dry-run/simulated
  posts as real publications.
- `get_analytics_report(account_id?, platform?, queue_id?, start_date?, end_date?, limit?)`:
  returns matching snapshots, latest measurements per post, and totals grouped by account/platform, computed from each
  post's latest snapshot (not the sum of historical snapshots).

Date filters apply to snapshot capture time and use inclusive UTC calendar dates. Results
are capped at 200 rows. Repeated refreshes create additional historical snapshots.

## Provider coverage and permissions

| Platform | API and metrics | Permission / limitation |
| --- | --- | --- |
| YouTube | YouTube Analytics API: views, likes, comments, shares, estimated watch minutes, average view duration and percentage | Existing `youtube.readonly` scope. |
| Instagram | Instagram Graph API media insights: views, reach, likes, comments, shares, saves and total interactions when returned | Requests `instagram_manage_insights`; Meta app review/account eligibility applies. Existing accounts must reconnect to grant the new scope. |
| TikTok | TikTok video list: views, likes, comments and shares | Requests `video.list`; app approval and reauthorization may be required. Pagination is cursor-based and bounded to 10 pages per post lookup. |
| X | X API v2 public metrics: likes, reposts, replies, quotes and bookmarks | Uses only `public_metrics`. Impressions, link clicks and profile clicks are deliberately omitted because they require non-public/organic analytics access not guaranteed by the current app tier. |
| LinkedIn | Member Creator Post Analytics: impressions, reach, reshares, reactions, comments, saves, sends, link clicks, premium CTA clicks, follower gains and profile views when returned | Requests `r_member_postAnalytics` only when `LINKEDIN_ANALYTICS_ENABLED=true`; Community Management API access and member consent are required. Enable it only after approval, then reconnect LinkedIn accounts. Unsupported metrics remain absent. |

Provider metrics vary by post type, account type, API version, and app approval. Missing fields
remain absent. A provider 401/403/404 produces an `unavailable` snapshot; other terminal
provider failures are recorded as `error`. A partial set of Instagram metrics is recorded as
`partial`. No engagement rate, reach, views, impressions, or clicks are estimated. LinkedIn metric requests use the member-post endpoint and return partial data when a metric is unsupported for the post or API version.

## Rate limits and safe operation

Requests use bounded retries for HTTP 429 and transient 5xx responses, honor numeric or
HTTP-date `Retry-After` values (capped at 30 seconds), disable redirects, use fixed official
provider hosts, and use a 20-second timeout. TikTok pagination has a 10-page cap and rejects
non-advancing cursors. Access tokens are decrypted only for the outbound request and are never
stored in snapshots or returned in tool results.

## Migration and tests

Run `alembic upgrade head` before starting the application. The migration creates the
append-only snapshot table and indexes for account/post date-range reporting. Run
`pytest tests/test_analytics.py -q` and the full project test suite.


## Pagination

The refresh tool accepts an offset from 0 to 5000 and a page size from 1 to 50. The report tool accepts an offset from 0 to 5000 and a page size from 1 to 200. Both return `next_offset` when another page exists. TikTok's provider lookup separately uses cursor pagination with a hard cap of 10 pages per post.


LinkedIn analytics are opt-in to avoid requesting an unapproved OAuth permission from users. Configure `LINKEDIN_ANALYTICS_ENABLED=true` only after the LinkedIn app has Community Management API access; existing LinkedIn connections must reconnect to grant the additional member-consent scope.

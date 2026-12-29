# MCP Tool Reference

The server exposes a human-review-first publishing workflow over MCP Streamable HTTP.
Tool schemas are generated from the Python function signatures in `src/mcp_server.py`;
this document describes the supported behavior on the current `main`-based interface.

## Safety model

- MCP tools never return OAuth access tokens, refresh tokens, encryption keys, or S3 credentials.
- Media tools return media IDs and delivery metadata, not private storage object keys.
- Creating a post places it in `pending_review`; it does not publish immediately.
- Direct approval is controlled by `ALLOW_MCP_APPROVAL`. When disabled, approve requests fail
  safely and the human dashboard remains the approval path.
- Publishing is performed by the worker, not by an MCP tool. `DRY_RUN=true` records simulated
  outcomes and must not be described as a real publication.
- A post with an ambiguous provider outcome remains in `reconciliation_required`; do not retry
  until the destination platform has been checked.
- Destructive media deletion and account disconnection are intentionally not exposed through
  this interface.

## Tools

| Tool | Purpose | Important inputs / behavior |
| --- | --- | --- |
| `list_connected_handles` | List active connected accounts and token-health state | Returns account ID, platform, handle, health, and expiry time; never credentials. |
| `stage_media_from_url` | Safely stage a remote image or video | Requires an HTTP(S) source URL and `image` or `video`; server-side URL and file validation apply. |
| `validate_post_draft` | Validate text and media against the selected platform | Requires account UUID and caption; optional media UUID and title. Does not create or publish a post. |
| `queue_post_for_review` | Create a review-required post | Requires account UUID, caption, and a future ISO-8601 timestamp. Optional priority is 0-100. Offset timestamps are normalized to UTC; naive timestamps retain the UTC compatibility interpretation. Exact repeated requests are deduplicated. |
| `list_review_queue` | List posts in a selected queue status | `status` defaults to `pending_review`; `limit` is bounded to 1-100. |
| `edit_queued_post` | Edit an eligible queued draft | Only `pending_review` and `approved` posts may be edited; changed content is revalidated. Scheduled times are normalized to UTC. |
| `approve_or_reject_post` | Record a review decision | Decision is `approve` or `reject`; approval additionally requires `ALLOW_MCP_APPROVAL=true`. |
| `cancel_queued_post` | Cancel an unstarted queue item | Only `pending_review` and `approved` items can be cancelled; publishing or ambiguous jobs require their normal recovery path. |
| `get_queued_post` | Retrieve one post by queue UUID | Returns safe post metadata and state; returns a structured `not_found` error for unknown IDs. |
| `list_staged_media` | Browse staged media | Offset pagination: `limit` 1-100, `offset` >= 0; response includes `has_more` and `next_offset`. |
| `list_post_history` | Browse publishing and queue history | Optional status and account UUID filters; offset pagination with `limit` 1-100 and `offset` >= 0. Includes simulated, failed, and reconciliation states. |

## Scheduling behavior\n\n- Worker claims order by priority descending, then scheduled UTC time, creation time, and UUID for deterministic tie-breaking. Priority is bounded to 0-100; 0 is normal and 100 is highest.\n- Queue creation uses a SHA-256 request fingerprint over account, content, media, UTC schedule, and priority. Repeated identical requests return the existing queue ID instead of inserting a duplicate.\n- Rescheduling is available only before publishing begins. Cancelled items are terminal and are never claimed by the worker.\n- API/MCP callers should send ISO-8601 timestamps with an explicit UTC offset. Offsets are converted to UTC before persistence, including timestamps around daylight-saving transitions. The dashboard edit field is explicitly UTC. Naive timestamps are treated as UTC only for backward compatibility.\n\n## Example workflow

1. Call `list_connected_handles` and select an active account's `account_id`.
2. If media is needed, call `stage_media_from_url` and retain its `media_id`.
3. Call `validate_post_draft` with the account, caption, and optional media ID.
4. Call `queue_post_for_review` with a future ISO-8601 time, for example
   `2027-01-05T14:30:00+00:00`.
5. A human reviewer approves or rejects the item in the dashboard, unless direct MCP approval
   has explicitly been enabled by the operator.
6. Use `get_queued_post`, `list_review_queue`, or `list_post_history` to inspect the state.

### Paginated history example

Request:

```json
{
  "status": "published",
  "limit": 25,
  "offset": 0
}
```

Response shape:

```json
{
  "ok": true,
  "data": [],
  "pagination": {
    "limit": 25,
    "offset": 0,
    "has_more": false,
    "next_offset": null
  }
}
```

Use the returned `next_offset` as the next request's `offset` while `has_more` is true.
Do not assume that an empty page means the account has never published; apply the desired filters
and inspect the pagination metadata.

## Response conventions and limitations

New read tools use a stable envelope: successful responses contain `ok: true` and `data`;
validation and lookup failures contain `ok: false` and an `error` object with a machine-readable
`code` and human-readable `message`. Existing tools retain their established response shapes
for backward compatibility.

`list_post_history` is operational publishing history, not platform analytics. Provider
impressions, reach, clicks, audience demographics, and historical metric snapshots must only be
exposed when the corresponding provider integration and persisted analytics model are available.
This interface does not fabricate those metrics.

## Client guidance

- Treat UUIDs as opaque identifiers; do not construct them.
- Pass timestamps with an explicit timezone offset whenever possible.
- Validate a draft before queueing it; queueing performs validation again.
- Treat `warnings` as actionable platform-specific guidance, not as proof of provider acceptance.
- Do not automatically retry `reconciliation_required` posts.
- Use small pages and follow `next_offset`; the maximum page size is 100.

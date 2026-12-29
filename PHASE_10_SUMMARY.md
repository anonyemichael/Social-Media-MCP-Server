# Phase 10 — Multi-User Security

**Branch:** `phase-10/multi-user-security`
**Base:** `integration/production-readiness`
**Status:** Implementation committed; CI verification in progress.
**PR:** Not opened yet. **Merge:** Not performed.

## Implemented

- Added tenant ownership to social accounts and staged media.
- Changed social account uniqueness to be tenant-scoped.
- Added an Alembic migration that backfills existing records to `ALLOWED_OWNER_SUB`; when no legacy owner is configured, records are placed in the inaccessible reserved `__unassigned__` tenant.
- Added `MULTI_TENANT_ENABLED`. Single-tenant mode retains the configured subject allowlist; multi-tenant mode accepts any valid subject from the already configured issuer/audience.
- Bound the verified JWT subject from gateway request state to a request-scoped ContextVar. The ContextVar is reset after every MCP HTTP request and is never populated from client-controlled tool arguments or headers.
- Applied tenant predicates to account/media listing, media staging, draft validation, queue creation, review queue listing, post lookup/edit/approval, media listing and post history.
- Scoped social OAuth account upserts by tenant. The trusted dashboard administrator can assign a connection to a tenant using a signed OAuth state value; the callback revalidates that signed tenant assignment.
- Added cross-tenant object-ID isolation tests.

## Security boundaries and limitations

- The dashboard login remains a global administrator session. It is an operator console, not an end-user tenant login system.
- Multi-tenant mode must use a stable unique `sub` from one configured issuer. Multi-issuer identity namespacing is not implemented.
- The global administrator must protect the account-connection route and only assign accounts to verified tenant subjects.
- Existing rows with no `ALLOWED_OWNER_SUB` during migration are deliberately inaccessible until an operator performs a reviewed tenant backfill.

## Verification

CI has not yet completed for the latest implementation commit. Phase 10 is not complete until Ruff, the full pytest suite, migration verification and cross-tenant isolation tests pass on this branch and on the final integration branch.

## Migration integration

This phase adds a separate Alembic head. The final integration must merge all phase heads into one migration head and restore the single-head upgrade check.

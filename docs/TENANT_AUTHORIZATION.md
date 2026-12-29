# Tenant Ownership and Authorization

## Identity source

MCP tenant identity is taken only from the verified OAuth JWT `sub` claim. It is never accepted as a model/tool argument or from an arbitrary request header. The FastAPI gateway verifies the bearer token, stores its claims in request state, and binds the verified subject to a request-scoped ContextVar for the mounted MCP handler. The ContextVar is reset after the request to prevent cross-request leakage.

The OAuth issuer is configured by `OAUTH_ISSUER_URL`. Subjects are unique within that issuer. Do not combine identities from multiple issuers without namespacing the tenant key by issuer.

## Single-tenant compatibility

With `MULTI_TENANT_ENABLED=false` (default), `ALLOWED_OWNER_SUB` remains mandatory in production and the JWT verifier accepts only that subject. Existing accounts and staged media are backfilled to that subject by the tenant ownership migration.

## Multi-tenant mode

Set `MULTI_TENANT_ENABLED=true` only when the OAuth issuer issues a distinct, stable `sub` for every tenant/user. The verifier then accepts any otherwise valid token from the configured issuer/audience, and every MCP tool scopes account/media/post reads and writes to the verified subject.

The signed dashboard session remains a global administrator session. It is intentionally not treated as a tenant identity. In multi-tenant mode, the administrator can connect a social account to a tenant by initiating the protected connection route with an `owner_sub` query parameter. That value is captured inside the signed OAuth state cookie and is revalidated on callback; it is not accepted from the callback query or an MCP tool argument. Keep the dashboard admin credential restricted to trusted operators.

Example configuration:

- `MULTI_TENANT_ENABLED=true`
- `OAUTH_ISSUER_URL=https://your-issuer.example`
- `OAUTH_JWKS_URL=https://your-issuer.example/.well-known/jwks.json`
- `OAUTH_AUDIENCE=https://your-service.example/mcp`

If legacy data exists, set `ALLOWED_OWNER_SUB` during the migration so existing accounts and media are assigned to the existing owner. If it is absent, existing rows are assigned to the reserved `__unassigned__` tenant and remain inaccessible until a trusted administrator performs a reviewed backfill.

## Object-level isolation

- Social accounts have a tenant owner and uniqueness is scoped to owner + platform + platform user ID.
- Staged media has an independent tenant owner.
- Posts are scoped through their owning social account.
- Queue listing, post lookup/edit/approval, account listing, media listing, validation and queue creation all apply tenant predicates.
- A cross-tenant object ID returns the same not-found response as an unknown ID, avoiding object-existence disclosure.
- The dashboard admin is a global operator; it is not a normal tenant user.

## Operational safeguards

- Never log access tokens, refresh tokens, cookies, authorization headers or encryption keys.
- Keep `SESSION_SECRET`, `DASHBOARD_ADMIN_TOKEN`, and `FERNET_KEY` in the deployment's secret store.
- Rotate the dashboard admin token and session secret through the documented deployment process.
- Do not enable multi-tenant mode unless the issuer's subject stability and account provisioning process have been verified.

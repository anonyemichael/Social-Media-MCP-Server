# Platform API compliance and capability review

**Review date:** 2026-12-29  
**Repository baseline:** `main` at `5e18b72f18a6bf7710c0f3c48d8692be0c13ddb7`  
**Purpose:** Record what this code actually implements, upstream requirements, and items that still require provider-side approval or product configuration. This document is not an audit submission and does not represent platform approval.

## Status summary

| Platform | Current code path | Capability and compliance status |
| --- | --- | --- |
| YouTube | Data API v3 `videos.insert`, OAuth refresh, resumable upload | Video publishing is implemented. Requires an authorized Google OAuth app, the user's channel, `youtube.upload` and channel-read scope. Upload quota, API project quota, content policies, and app verification remain external prerequisites. |
| Instagram | Instagram Graph API with Facebook Login | Professional-account publishing is implemented for a Business/Creator account linked to a Facebook Page. Instagram Login is a separate supported API product and is **not implemented** here. Existing Facebook Login is deliberately preserved. |
| TikTok | Content Posting API v2 Direct Post | Direct Post flow is implemented, including creator-info lookup and status polling. This repository has not demonstrated a TikTok Content Posting API audit; until the app passes that audit, direct posts are private-only. |
| LinkedIn | REST Posts, Images and Videos APIs; member author | Member publishing is implemented. Organization publishing is **not enabled**: current OAuth scopes do not request `w_organization_social`, and no organization-role discovery/selection flow exists. |
| X | API v2 post creation and media upload | Text/media publishing is implemented using user-context OAuth scopes. Media upload eligibility, size/duration/type support, endpoint access and rate limits vary by API access and endpoint; do not infer entitlement from a successful OAuth connection. |

## YouTube

- OAuth requests `youtube.upload` and `youtube.readonly`; offline access is requested so the refresh token can be stored.
- Publishing uses resumable `videos.insert` with title, description, category and configured privacy status. The default is `private`.
- The YouTube API requires an actual media upload for `videos.insert`; metadata-only creation is not supported.
- Google documents a maximum upload size of 256 GiB and a dedicated upload quota bucket. The project quota and channel-level eligibility must be checked in the Google Cloud project.
- The app must handle refresh-token revocation/expiration by asking the user to reconnect. Never assume that a refresh token remains valid indefinitely.
- YouTube API compliance/audit status is controlled by Google and the OAuth project owner, not this repository.

Official references:
- [videos.insert](https://developers.google.com/youtube/data/v3/docs/videos/insert)
- [OAuth for server-side web apps](https://developers.google.com/identity/protocols/oauth2/web-server)
- [YouTube API Services policies](https://developers.google.com/youtube/terms/developer-policies)

## Instagram

### Existing Facebook Login path

- Uses `graph.facebook.com` and Facebook Login.
- Requires a professional Instagram account linked to a Facebook Page.
- Current scopes are `instagram_basic`, `instagram_content_publish`, `pages_show_list` and `pages_read_engagement`.
- The code exchanges a Facebook user token, discovers the linked Page/Instagram professional account, and publishes through media containers.
- Personal/consumer Instagram accounts are not supported by this API path.

### Instagram Login assessment

Meta also offers Instagram Login, which does not require a linked Facebook Page and uses `graph.instagram.com` with the Instagram-specific permissions `instagram_business_basic` and `instagram_business_content_publish` for this use case.

It is a distinct OAuth/API product, not a safe host/scope substitution. This code currently assumes Facebook Page discovery, stores the Page ID in account metadata, signs Graph requests with Meta app-secret proof, and uses the Facebook Graph host. Silently switching the existing flow would break existing linked accounts and tokens.

**Decision:** Keep Facebook Login as the default and do not claim Instagram Login support. Add Instagram Login only as a separately selectable authorization mode with explicit Meta app-product configuration, provider-specific token lifecycle, account metadata, callback tests, and migration-safe coexistence. No existing Facebook Login path should be removed.

Official references:
- [Meta Instagram API documentation (Facebook Login and Instagram Login)](https://developers.facebook.com/docs/instagram-platform/)
- [Instagram API with Instagram Login changelog](https://developers.facebook.com/docs/instagram/platform/instagram-api/changelog/)
- [Meta Instagram API collection](https://www.postman.com/meta/instagram/documentation/6yqw8pt/instagram-api)

## TikTok

- Uses Content Posting API v2 Direct Post with `video.publish`.
- Calls Query Creator Info before each Direct Post. The latest creator privacy options and interaction restrictions are authoritative; do not assume a global default is available to every creator.
- The configured `TIKTOK_PRIVACY_LEVEL` must be one of the creator's returned `privacy_level_options`. If it is not, publishing must stop with an actionable error rather than silently choosing another visibility.
- The dashboard now requires an explicit human confirmation for TikTok Direct Post approval. This confirms the user intends the queued content to be sent to TikTok; it does not constitute TikTok's platform audit or user consent for unrelated processing.
- **Remaining Direct Post UI gap:** the current dashboard does not yet render a per-post selector populated from the latest `privacy_level_options`; it uses the configured `TIKTOK_PRIVACY_LEVEL` and rejects it when unavailable. It also does not expose the creator's current comment/Duet/Stitch settings as editable controls. The adapter now honors creator-disabled interactions, but this UI gap must be closed before claiming full Content Sharing Guidelines or audit compliance.
- Interaction restrictions returned by TikTok must be respected. The adapter must not re-enable comments, Duet or Stitch when the creator has disabled them.
- `FILE_UPLOAD` sends video bytes to TikTok's upload URL. `PULL_FROM_URL` and photo publishing require an HTTPS URL on a domain/prefix verified for the app.
- A completed upload-to-inbox/draft state is not reported as a published post.
- TikTok documents creator-info query rate limits, daily publishing caps, a five-pending-draft limit for Upload mode, media requirements, and private-only Direct Post for unaudited clients.

**Audit disclaimer:** No audit approval is asserted. An app owner must complete TikTok's Content Posting API audit in the Developer Portal before public Direct Post visibility can be expected. Until then, the app must communicate that TikTok limits posts to private visibility.

Official references:
- [Content Posting API overview](https://developers.tiktok.com/docs/en/content-posting-api-overview)
- [Post Content Directly to TikTok](https://developers.tiktok.com/docs/en/content-posting-api-get-started)
- [Query Creator Info](https://developers.tiktok.com/doc/content-posting-api-reference-query-creator-info)
- [Direct Post API and error codes](https://developers.tiktok.com/docs/en/content-posting-api-reference-direct-post)

## LinkedIn

- Current OAuth scopes are `openid`, `profile` and `w_member_social`. The adapter publishes as `urn:li:person:{id}`.
- Organization publishing requires `w_organization_social` and a member with an eligible Page role (such as Administrator, Content Admin or Direct Sponsored Content Poster), plus the relevant LinkedIn developer product access.
- The current app does not request the organization scope, discover organizations/roles, or allow an organization author to be selected. Organization publishing is therefore unavailable and must not be presented as supported.
- LinkedIn programmatic refresh tokens are limited to approved Marketing Developer Platform partners. A refresh-token response is only expected when the app is entitled; otherwise users must reconnect when access expires.
- Posts API requests require a supported `Linkedin-Version` and `X-Restli-Protocol-Version: 2.0.0`.

**Decision:** Keep member publishing as the supported mode. Organization publishing needs LinkedIn product approval, a separately consented scope, organization access discovery, author selection and mocked permission-denial tests before implementation can be enabled.

Official references:
- [Posts API and permissions](https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api)
- [Organic Posts use case](https://learn.microsoft.com/en-us/linkedin/marketing/usecases/page-management/organic-posts-usecase)
- [Programmatic refresh tokens](https://learn.microsoft.com/en-us/linkedin/shared/authentication/programmatic-refresh-tokens)

## X

- OAuth uses user-context `tweet.read`, `tweet.write`, `users.read`, `media.write` and `offline.access`.
- Posts are created with API v2 `POST /2/tweets`; media is uploaded first and the resulting media ID is attached to the post.
- The current adapter supports one media item per post. It does not claim multi-media, polls, scheduled posts or every media format.
- X media rules differ by image/GIF/video type and endpoint. Size, duration, processing, and upload endpoint eligibility must be validated against the current official media guide and the account's API access tier. A 403/429 must be surfaced as unavailable/rate-limited, not bypassed.
- The app must respect user-level endpoint limits and `Retry-After`; do not retry non-retryable permission failures indefinitely.
- The X developer portal app description/use case and source attribution must accurately describe the app's publishing behavior.

Official references:
- [Manage Posts and media](https://docs.x.com/x-api/posts/manage-tweets/introduction)
- [Upload media](https://docs.x.com/x-api/media/upload-media)
- [Rate limits](https://docs.x.com/x-api/fundamentals/rate-limits)

## User-facing failure guidance

| Provider response | User-facing action |
| --- | --- |
| Missing/denied scope or permission | Explain which feature is unavailable and ask the user to reconnect only after the app's provider permissions have been configured/approved. |
| Expired/revoked token | Ask the user to reconnect the affected account. Do not repeatedly retry the same invalid token. |
| Creator privacy option mismatch (TikTok) | Explain that the selected configured visibility is unavailable for this creator; update the app setting to a currently returned option. Never silently broaden visibility. |
| TikTok unaudited-client restriction | Explain that TikTok currently limits Direct Posts to private visibility until the app passes its audit. Do not claim the app has passed. |
| Organization permission missing (LinkedIn) | Explain that only member publishing is available in this build; an organization administrator and approved API permission are required. |
| Rate limit (HTTP 429) | Respect provider reset/Retry-After guidance and retry later. |
| Unsupported media or API access tier | Explain the specific unsupported media/action and offer no workaround that bypasses provider rules. |

## Test and release checklist

- All platform API tests use mocked HTTP responses and synthetic media fixtures; no live posts or real credentials are used.
- Test scope strings and authorization URLs, token refresh success/failure, provider permission denial, media constraints, upload URL validation, rate-limit classification and ambiguous publish outcomes.
- A passing mocked test suite validates local request/response handling only. It does not validate provider app review, production permissions, audit approval, quotas or account-specific eligibility.
- Before production publishing: confirm the provider app products/scopes are enabled, callback URLs match, privacy/consent text is visible, account roles are eligible, media is compliant, and the owner has completed each provider's review process.

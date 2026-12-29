"""Platform analytics collection with explicit provider metric availability.

Only provider-returned measurements are persisted. Missing fields are never filled
with estimates, and every successful or unavailable collection creates an immutable
snapshot so history is retained.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from src.config import Settings
from src.db import Platform, utcnow


class AnalyticsError(Exception):
    """Sanitized analytics collection error."""


def _retry_after(response: httpx.Response) -> float:
    value = response.headers.get("Retry-After", "")
    try:
        return min(30.0, max(0.0, float(value)))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=UTC)
            return min(30.0, max(0.0, (retry_at - datetime.now(UTC)).total_seconds()))
        except (TypeError, ValueError, OverflowError):
            return 1.0


async def _request(
    client: httpx.AsyncClient, method: str, url: str, **kwargs: Any
) -> httpx.Response:
    """Bounded retries for rate limits and transient upstream failures."""
    for attempt in range(3):
        try:
            response = await client.request(method, url, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as exc:
            if attempt == 2:
                raise AnalyticsError("Analytics provider could not be reached.") from exc
            await asyncio.sleep(0.5 * (attempt + 1))
            continue
        if response.status_code == 429 or response.status_code >= 500:
            if attempt == 2:
                return response
            delay = _retry_after(response) if response.status_code == 429 else 0.5 * (attempt + 1)
            await asyncio.sleep(delay)
            continue
        return response
    raise AnalyticsError("Analytics provider request failed.")


def _result(platform: Platform, metrics: dict[str, Any], *, status: str = "available",
            reason: str | None = None) -> dict[str, Any]:
    clean = {
        str(key): value for key, value in metrics.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }
    return {
        "platform": platform.value,
        "status": status if clean or status == "unavailable" else "unavailable",
        "metrics": clean,
        "available_metrics": sorted(clean),
        "reason": reason,
        "source": "official_platform_api",
    }


async def collect_post_metrics(
    platform: Platform,
    access_token: str,
    post_id: str,
    published_at: datetime | None,
    settings: Settings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    extra_metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch one post's current metrics from its official provider API."""
    if not post_id or post_id.startswith("dryrun_"):
        return _result(platform, {}, status="unavailable",
                       reason="Post has no real platform publication ID.")
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(20.0), transport=transport,
        follow_redirects=False, trust_env=False,
    ) as client:
        if platform == Platform.YOUTUBE:
            start = (published_at or utcnow() - timedelta(days=365)).date().isoformat()
            params = {
                "ids": "channel==MINE",
                "startDate": start,
                "endDate": datetime.now(UTC).date().isoformat(),
                "metrics": (
                    "views,likes,comments,shares,estimatedMinutesWatched,"
                    "averageViewDuration,averageViewPercentage"
                ),
                "filters": f"video=={post_id}",
            }
            response = await _request(
                client, "GET", "https://youtubeanalytics.googleapis.com/v2/reports",
                headers=headers, params=params,
            )
            if response.status_code in {401, 403, 404}:
                return _result(
                    platform, {}, status="unavailable",
                    reason=f"YouTube Analytics access unavailable (HTTP {response.status_code}).",
                )
            if response.status_code >= 400:
                return _result(
                    platform, {}, status="error",
                    reason=f"YouTube Analytics request failed (HTTP {response.status_code}).",
                )
            data = response.json()
            names = [item.get("name") for item in data.get("columnHeaders", [])]
            rows = data.get("rows") or []
            if not rows:
                return _result(platform, {}, status="unavailable",
                               reason="YouTube returned no analytics row for this video.")
            return _result(platform, dict(zip(names, rows[0], strict=False)))

        if platform == Platform.INSTAGRAM:
            metrics = "views,reach,likes,comments,shares,saved,total_interactions"
            response = await _request(
                client,
                "GET",
                f"https://graph.facebook.com/{settings.meta_graph_api_version}/{post_id}/insights",
                params={
                    "metric": metrics,
                    "access_token": access_token,
                    "appsecret_proof": hmac.new(
                        settings.meta_app_secret.encode("utf-8"),
                        access_token.encode("utf-8"), hashlib.sha256,
                    ).hexdigest(),
                },
            )
            if response.status_code in {401, 403, 404}:
                return _result(
                    platform, {}, status="unavailable",
                    reason=(
                        f"Instagram Insights permission or metric unavailable "
                        f"(HTTP {response.status_code}); reconnect with approved insights access."
                    ),
                )
            if response.status_code >= 400:
                return _result(
                    platform, {}, status="error",
                    reason=f"Instagram Insights request failed (HTTP {response.status_code}).",
                )
            values: dict[str, Any] = {}
            for item in response.json().get("data", []):
                points = item.get("values") or []
                if points and isinstance(points[0], dict) and "value" in points[0]:
                    values[str(item.get("name"))] = points[0]["value"]
            return _result(
                platform, values, status="partial" if values else "unavailable",
                reason=None if values else "Instagram returned no supported insight metrics.",
            )

        if platform == Platform.TIKTOK:
            cursor: int | None = None
            found: dict[str, Any] | None = None
            for _ in range(10):
                body: dict[str, Any] = {"max_count": 20}
                if cursor is not None:
                    body["cursor"] = cursor
                response = await _request(
                    client, "POST", "https://open.tiktokapis.com/v2/video/list/",
                    params={"fields": "id,view_count,like_count,comment_count,share_count"},
                    headers={**headers, "Content-Type": "application/json"},
                    json=body,
                )
                if response.status_code in {401, 403, 404}:
                    return _result(
                        platform, {}, status="unavailable",
                        reason=(
                            "TikTok video.list permission unavailable "
                            f"(HTTP {response.status_code}); "
                            "reconnect with approved video.list access."
                        ),
                    )
                if response.status_code >= 400:
                    return _result(
                        platform, {}, status="error",
                        reason=f"TikTok analytics request failed (HTTP {response.status_code}).",
                    )
                payload = response.json()
                if payload.get("error", {}).get("code") not in (None, "ok"):
                    code = str(payload.get("error", {}).get("code"))
                    return _result(
                        platform, {}, status="unavailable",
                        reason=f"TikTok declined analytics access (provider code {code}).",
                    )
                data = payload.get("data", {})
                found = next(
                    (item for item in data.get("videos", []) if str(item.get("id")) == post_id),
                    None,
                )
                if found:
                    break
                if not data.get("has_more"):
                    break
                next_cursor = data.get("cursor")
                if next_cursor is None or next_cursor == cursor:
                    break
                try:
                    cursor = int(next_cursor)
                except (TypeError, ValueError):
                    break
            if not found:
                return _result(platform, {}, status="unavailable",
                               reason="TikTok video was not present in the accessible video list.")
            return _result(platform, {
                "views": found.get("view_count"),
                "likes": found.get("like_count"),
                "comments": found.get("comment_count"),
                "shares": found.get("share_count"),
            })

        if platform == Platform.X:
            response = await _request(
                client, "GET", f"https://api.x.com/2/tweets/{post_id}",
                headers=headers, params={"tweet.fields": "public_metrics"},
            )
            if response.status_code in {401, 403, 404}:
                return _result(
                    platform, {}, status="unavailable",
                    reason=f"X public metrics unavailable (HTTP {response.status_code}).",
                )
            if response.status_code >= 400:
                return _result(platform, {}, status="error",
                               reason=f"X metrics request failed (HTTP {response.status_code}).")
            metrics = response.json().get("data", {}).get("public_metrics", {})
            mapped = {
                "likes": metrics.get("like_count"),
                "reposts": metrics.get("retweet_count"),
                "replies": metrics.get("reply_count"),
                "quotes": metrics.get("quote_count"),
                "bookmarks": metrics.get("bookmark_count"),
            }
            return _result(platform, mapped, reason=None)

        if platform == Platform.LINKEDIN:
            if not settings.linkedin_analytics_enabled:
                return _result(
                    platform, {}, status="unavailable",
                    reason=(
                        "LinkedIn analytics are disabled until Community Management API access "
                        "is approved. Set LINKEDIN_ANALYTICS_ENABLED=true and reconnect "
                        "the account."
                    ),
                )
            if post_id.startswith("urn:li:share:"):
                entity = f"(share:{post_id})"
            elif post_id.startswith("urn:li:ugcPost:"):
                entity = f"(ugc:{post_id})"
            else:
                return _result(
                    platform, {}, status="unavailable",
                    reason="LinkedIn post ID is not a supported share or ugcPost URN.",
                )
            linkedin_headers = {
                **headers,
                "Linkedin-Version": settings.linkedin_api_version,
                "X-Restli-Protocol-Version": "2.0.0",
                "Content-Type": "application/json",
            }
            metric_names = {
                "IMPRESSION": "impressions",
                "MEMBERS_REACHED": "reach",
                "RESHARE": "shares",
                "REACTION": "reactions",
                "COMMENT": "comments",
                "POST_SAVE": "saves",
                "POST_SEND": "sends",
                "LINK_CLICKS": "clicks",
                "PREMIUM_CTA_CLICKS": "premium_cta_clicks",
                "FOLLOWER_GAINED_FROM_CONTENT": "followers_gained",
                "PROFILE_VIEW_FROM_CONTENT": "profile_views",
            }
            values: dict[str, int] = {}
            unavailable: list[str] = []
            for query_type, metric_name in metric_names.items():
                response = await _request(
                    client,
                    "GET",
                    "https://api.linkedin.com/rest/memberCreatorPostAnalytics",
                    headers=linkedin_headers,
                    params={
                        "q": "entity",
                        "entity": entity,
                        "queryType": query_type,
                        "aggregation": "TOTAL",
                    },
                )
                if response.status_code in {401, 403, 404}:
                    return _result(
                        platform, {}, status="unavailable",
                        reason=(
                            f"LinkedIn member analytics permission unavailable "
                            f"(HTTP {response.status_code}); reconnect with approved "
                            "r_member_postAnalytics access."
                        ),
                    )
                if response.status_code >= 400:
                    unavailable.append(metric_name)
                    continue
                elements = response.json().get("elements", [])
                counts = [
                    item.get("count") for item in elements
                    if isinstance(item, dict)
                    and isinstance(item.get("count"), (int, float))
                    and not isinstance(item.get("count"), bool)
                ]
                if counts:
                    values[metric_name] = sum(counts)
                else:
                    unavailable.append(metric_name)
            if values:
                return _result(
                    platform, values,
                    status="available" if len(values) == len(metric_names) else "partial",
                    reason=(
                        None if not unavailable
                        else "Some LinkedIn metrics were unavailable for this post or API version."
                    ),
                )
            return _result(
                platform, {}, status="unavailable",
                reason="LinkedIn returned no supported member-post analytics metrics.",
            )
    return _result(platform, {}, status="unavailable", reason="Unsupported platform.")

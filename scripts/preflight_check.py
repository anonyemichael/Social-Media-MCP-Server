"""Validate runtime environment before deploying or disabling DRY_RUN."""

from __future__ import annotations

import argparse
import sys
from urllib.parse import urlparse

from cryptography.fernet import Fernet

from src.config import get_settings


def main() -> int:
    parser = argparse.ArgumentParser(description="Preflight validation for Social-Media-MCP-Server")
    parser.add_argument(
        "--production",
        action="store_true",
        help="Enforce strict production checks (HTTPS, OAuth enabled, non-default secrets).",
    )
    args = parser.parse_args()

    settings = get_settings()
    errors: list[str] = []
    warnings: list[str] = []

    # Fernet key check
    if not settings.fernet_key:
        errors.append("FERNET_KEY is empty.")
    else:
        try:
            Fernet(settings.fernet_key.encode("utf-8"))
        except Exception:
            errors.append("FERNET_KEY is not a valid 32-byte base64 Fernet key.")

    # Default secret checks
    if "dev-insecure" in settings.session_secret or "replace-with" in settings.session_secret:
        msg = "SESSION_SECRET is using a placeholder/default value."
        (errors if args.production else warnings).append(msg)
    if (
        settings.dashboard_admin_token in {"dev-admin-token", ""}
        or "replace-with" in settings.dashboard_admin_token
    ):
        msg = "DASHBOARD_ADMIN_TOKEN is using a placeholder/default value."
        (errors if args.production else warnings).append(msg)

    # URL & TLS checks
    parsed = urlparse(settings.public_base_url)
    if args.production and parsed.scheme != "https":
        errors.append(
            f"PUBLIC_BASE_URL must use https:// in production (got {settings.public_base_url})."
        )
    if args.production and not settings.cookie_secure:
        errors.append("COOKIE_SECURE should be true in production.")

    # OAuth 2.1 checks
    if settings.auth_disabled:
        msg = "AUTH_DISABLED=true leaves /mcp unauthenticated!"
        (errors if args.production else warnings).append(msg)
    else:
        for field_name in (
            "oauth_issuer_url",
            "oauth_jwks_url",
            "oauth_audience",
            "allowed_owner_sub",
        ):
            if not getattr(settings, field_name):
                msg = f"{field_name.upper()} is empty while AUTH_DISABLED=false."
                (errors if args.production else warnings).append(msg)

    # Storage checks
    if (
        not settings.s3_bucket_name
        or not settings.s3_access_key_id
        or not settings.s3_secret_access_key
    ):
        warnings.append(
            "S3/R2 storage credentials are incomplete (required for staging real media)."
        )

    if settings.allow_mcp_approval:
        warnings.append(
            "ALLOW_MCP_APPROVAL=true allows AI chat clients to approve queued posts directly."
        )
    if settings.dry_run:
        warnings.append("DRY_RUN=true: posts will be simulated instead of published live.")

    for w in warnings:
        print(f"[WARN] {w}")
    for e in errors:
        print(f"[FAIL] {e}")

    if not errors:
        print("Preflight check passed.")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())

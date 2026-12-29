"""Security utilities: Fernet encryption, OAuth 2.1 JWT verification, SSRF guard, CSRF/PKCE."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import time
from typing import Any
from urllib.parse import urlparse

import httpx
import jwt
from cryptography.fernet import Fernet, InvalidToken
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from src.config import Settings


class SecurityError(Exception):
    """Base error for authentication, encryption, or URL-safety failures."""


class AuthError(SecurityError):
    """Raised when an incoming bearer token or session fails validation."""


class SSRFBlockedError(SecurityError):
    """Raised when an external URL resolves to a disallowed IP or scheme."""


class TokenCipher:
    """Encrypts and decrypts OAuth access/refresh tokens at rest using Fernet."""

    def __init__(self, key: str) -> None:
        if not key:
            raise SecurityError(
                "FERNET_KEY is not configured. Generate one with Fernet.generate_key()."
            )
        try:
            self._fernet = Fernet(key.encode("utf-8"))
        except Exception as exc:
            raise SecurityError("Invalid FERNET_KEY format.") from exc

    def encrypt(self, plaintext: str) -> str:
        if plaintext is None:
            raise SecurityError("Cannot encrypt None token value.")
        return self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        try:
            return self._fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
        except (InvalidToken, ValueError, TypeError) as exc:
            raise SecurityError(
                "Failed to decrypt stored token (invalid key or ciphertext)."
            ) from exc

    def encrypt_optional(self, plaintext: str | None) -> str | None:
        return self.encrypt(plaintext) if plaintext else None

    def decrypt_optional(self, ciphertext: str | None) -> str | None:
        return self.decrypt(ciphertext) if ciphertext else None


class OAuthJWTVerifier:
    """Validates OAuth 2.1 Bearer JWTs against an IdP JWKS endpoint with caching."""

    def __init__(
        self,
        issuer_url: str,
        jwks_url: str,
        audience: str,
        allowed_owner_sub: str,
        required_scope: str = "",
        cache_seconds: int = 300,
    ) -> None:
        self.issuer_url = issuer_url.rstrip("/")
        self.jwks_url = jwks_url
        self.audience = audience
        self.allowed_owner_sub = allowed_owner_sub
        self.required_scope = required_scope
        self.cache_seconds = cache_seconds
        self._jwks_cache: dict[str, Any] | None = None
        self._jwks_fetched_at: float = 0.0

    @classmethod
    def from_settings(cls, settings: Settings) -> OAuthJWTVerifier:
        return cls(
            issuer_url=settings.oauth_issuer_url,
            jwks_url=settings.oauth_jwks_url,
            audience=settings.oauth_audience,
            allowed_owner_sub=(
                "" if settings.multi_tenant_enabled else settings.allowed_owner_sub
            ),
            required_scope=settings.oauth_required_scope,
            cache_seconds=settings.oauth_jwks_cache_seconds,
        )

    async def _get_jwks(self, force_refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if (
            not force_refresh
            and self._jwks_cache is not None
            and (now - self._jwks_fetched_at) < self.cache_seconds
        ):
            return self._jwks_cache

        if not self.jwks_url:
            raise AuthError("OAUTH_JWKS_URL is not configured.")

        try:
            async with httpx.AsyncClient(
                timeout=10.0, follow_redirects=False, trust_env=False
            ) as client:
                resp = await client.get(self.jwks_url)
                resp.raise_for_status()
                jwks = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise AuthError("Unable to retrieve OAuth signing keys.") from exc

        if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
            raise AuthError("OAuth signing-key response is invalid.")

        self._jwks_cache = jwks
        self._jwks_fetched_at = now
        return jwks

    @staticmethod
    def _build_key_from_jwk(jwk_dict: dict[str, Any]) -> Any:
        kty = jwk_dict.get("kty")
        if kty == "RSA":
            return RSAAlgorithm.from_jwk(json.dumps(jwk_dict))
        if kty == "EC":
            return ECAlgorithm.from_jwk(json.dumps(jwk_dict))
        raise AuthError(f"Unsupported JWK key type: {kty}")

    async def verify_token(self, token: str) -> dict[str, Any]:
        if not token:
            raise AuthError("Missing bearer token.")
        if len(token) > 16_384:
            raise AuthError("Bearer token exceeds the maximum accepted size.")

        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AuthError("Malformed JWT header.") from exc

        kid = header.get("kid")
        alg = header.get("alg")
        if alg not in {"RS256", "RS384", "RS512", "ES256", "ES384"}:
            raise AuthError("Unsupported JWT signing algorithm.")
        if not kid:
            raise AuthError("JWT key id (kid) is required.")
        if not self.issuer_url or not self.audience or not self.jwks_url:
            raise AuthError("OAuth issuer, JWKS URL, and audience must all be configured.")
        parsed_jwks_url = urlparse(self.jwks_url)
        if (
            parsed_jwks_url.scheme != "https"
            or not parsed_jwks_url.hostname
            or parsed_jwks_url.username is not None
            or parsed_jwks_url.password is not None
            or parsed_jwks_url.query
            or parsed_jwks_url.fragment
        ):
            raise AuthError("JWKS URL must be an absolute HTTPS URL without credentials.")

        jwks = await self._get_jwks()
        jwk_match = next(
            (
                k for k in jwks.get("keys", [])
                if isinstance(k, dict) and k.get("kid") == kid
                and k.get("use", "sig") == "sig"
                and k.get("alg", alg) == alg
                and ((alg.startswith("RS") and k.get("kty") == "RSA")
                     or (alg.startswith("ES") and k.get("kty") == "EC"))
            ),
            None,
        )
        if jwk_match is None:
            jwks = await self._get_jwks(force_refresh=True)
            jwk_match = next(
                (
                    k for k in jwks.get("keys", [])
                    if isinstance(k, dict) and k.get("kid") == kid
                    and k.get("use", "sig") == "sig"
                    and k.get("alg", alg) == alg
                    and ((alg.startswith("RS") and k.get("kty") == "RSA")
                         or (alg.startswith("ES") and k.get("kty") == "EC"))
                ),
                None,
            )
        if jwk_match is None:
            raise AuthError("Signing key (kid) not found in JWKS.")

        try:
            public_key = self._build_key_from_jwk(jwk_match)
            claims = jwt.decode(
                token,
                key=public_key,
                algorithms=[alg],
                audience=self.audience,
                issuer=self.issuer_url,
                options={
                    "require": ["exp", "iat", "sub", "iss", "aud"],
                    "verify_aud": True,
                    "verify_iss": False,
                },
                leeway=30,
            )
        except (jwt.PyJWTError, ValueError, TypeError) as exc:
            raise AuthError("Token validation failed.") from exc

        token_issuer = claims.get("iss")
        if not isinstance(token_issuer, str) or token_issuer.rstrip("/") != self.issuer_url:
            raise AuthError("Token issuer mismatch.")

        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise AuthError("Token subject is missing.")
        if self.allowed_owner_sub and sub != self.allowed_owner_sub:
            raise AuthError("Token subject is not authorized to access this server.")

        if self.required_scope:
            scopes = set(str(claims.get("scope", "")).split())
            if self.required_scope not in scopes:
                raise AuthError(f"Missing required scope: {self.required_scope}")

        return claims


def build_www_authenticate_header(resource_metadata_url: str, error: str | None = None) -> str:
    """Build an RFC 9728-compatible WWW-Authenticate Bearer challenge header."""
    parts = [f'Bearer resource_metadata="{resource_metadata_url}"']
    if error:
        safe_err = error.replace('"', "'")
        parts.append(f'error="invalid_token", error_description="{safe_err}"')
    return ", ".join(parts)


# --- Signed Session & OAuth State Helpers ---


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def sign_payload(payload: dict[str, Any], secret: str, ttl_seconds: int = 86400) -> str:
    """Create a compact HMAC-SHA256 signed token carrying JSON payload + expiry."""
    if len(secret) < 32:
        raise SecurityError("SESSION_SECRET must contain at least 32 characters.")
    if ttl_seconds <= 0:
        raise SecurityError("Signed-token lifetime must be positive.")
    body = {**payload, "_exp": int(time.time()) + ttl_seconds}
    encoded = _b64url_encode(json.dumps(body, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256).digest()
    return f"{encoded}.{_b64url_encode(sig)}"


def verify_signed_payload(token: str, secret: str) -> dict[str, Any] | None:
    """Verify HMAC-SHA256 signed token and return payload if valid and unexpired."""
    if len(secret) < 32 or not token or "." not in token:
        return None
    try:
        encoded, sig_str = token.rsplit(".", 1)
        expected = hmac.new(
            secret.encode("utf-8"), encoded.encode("ascii"), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(_b64url_encode(expected), sig_str):
            return None
        payload = json.loads(_b64url_decode(encoded).decode("utf-8"))
        expiry = payload.get("_exp")
        if not isinstance(expiry, int) or expiry <= int(time.time()):
            return None
        return payload
    except Exception:
        return None


def verify_admin_token(provided: str, expected: str) -> bool:
    """Constant-time comparison for dashboard admin login token."""
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


# --- PKCE Helpers (RFC 7636 S256) ---


def generate_pkce_pair() -> tuple[str, str]:
    """Generate (code_verifier, code_challenge) pair using S256."""
    verifier = _b64url_encode(secrets.token_bytes(32))
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = _b64url_encode(digest)
    return verifier, challenge


# --- SSRF Protection ---


def _is_ip_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Allow only globally routable unicast addresses."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _is_ip_allowed(ip.ipv4_mapped)
    return ip.is_global


def validate_external_url(url: str, resolve_dns: bool = True) -> str:
    """Validate that an external media URL is safe to fetch (prevents SSRF)."""
    try:
        parsed = urlparse(url)
    except ValueError as exc:
        raise SSRFBlockedError("Malformed media URL.") from exc
    if parsed.scheme not in {"http", "https"}:
        raise SSRFBlockedError(
            f"Disallowed URL scheme: {parsed.scheme!r}. Only http/https allowed."
        )
    if parsed.username is not None or parsed.password is not None:
        raise SSRFBlockedError("URLs containing embedded credentials are not allowed.")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise SSRFBlockedError("URL contains an invalid port.") from exc
    host = parsed.hostname
    if not host:
        raise SSRFBlockedError("URL is missing a hostname.")

    lower_host = host.rstrip(".").lower()
    if lower_host in {"localhost", "metadata.google.internal", "metadata"} or lower_host.endswith(
        (".local", ".localhost", ".internal")
    ):
        raise SSRFBlockedError(f"Blocked internal hostname: {host}")

    # Direct IP literal check
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if not _is_ip_allowed(literal_ip):
            raise SSRFBlockedError(f"Blocked non-public IP address: {literal_ip}")
        return url

    if resolve_dns:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            addr_info = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise SSRFBlockedError(f"Could not resolve hostname {host!r}: {exc}") from exc
        if not addr_info:
            raise SSRFBlockedError(f"Hostname {host!r} resolved to no addresses.")
        for entry in addr_info:
            raw_ip = entry[4][0]
            ip = ipaddress.ip_address(raw_ip)
            if not _is_ip_allowed(ip):
                raise SSRFBlockedError(f"Hostname {host!r} resolves to blocked IP {ip}.")

    return url

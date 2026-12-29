"""Tests for Fernet encryption, OAuth 2.1 JWT verification, SSRF guard, and signed tokens."""

from __future__ import annotations

import json
import time

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from src.config import Settings
from src.security import (
    AuthError,
    OAuthJWTVerifier,
    SecurityError,
    SSRFBlockedError,
    TokenCipher,
    generate_pkce_pair,
    sign_payload,
    validate_external_url,
    verify_admin_token,
    verify_signed_payload,
)


def _generate_rsa_jwk(kid: str = "test-key-1") -> tuple[rsa.RSAPrivateKey, dict[str, object]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk_dict["kid"] = kid
    jwk_dict["use"] = "sig"
    jwk_dict["alg"] = "RS256"
    return private_key, jwk_dict


def test_fernet_round_trip_and_invalid_key(cipher: TokenCipher) -> None:
    enc = cipher.encrypt("super-secret-oauth-token")
    assert enc != "super-secret-oauth-token"
    assert cipher.decrypt(enc) == "super-secret-oauth-token"
    assert cipher.encrypt_optional(None) is None
    assert cipher.decrypt_optional(None) is None

    with pytest.raises(SecurityError):
        TokenCipher("")
    with pytest.raises(SecurityError):
        TokenCipher("not-a-valid-fernet-key")


@pytest.mark.asyncio
async def test_jwt_verifier_accepts_valid_and_rejects_bad_claims() -> None:
    priv, jwk = _generate_rsa_jwk("k1")
    jwks_url = "https://idp.example.com/.well-known/jwks.json"
    verifier = OAuthJWTVerifier(
        issuer_url="https://idp.example.com/",
        jwks_url=jwks_url,
        audience="https://example.com/mcp",
        allowed_owner_sub="owner|123",
    )

    now = int(time.time())
    valid_token = jwt.encode(
        {
            "iss": "https://idp.example.com",
            "aud": "https://example.com/mcp",
            "sub": "owner|123",
            "iat": now,
            "exp": now + 300,
        },
        priv,
        algorithm="RS256",
        headers={"kid": "k1"},
    )
    wrong_sub = jwt.encode(
        {
            "iss": "https://idp.example.com/",
            "aud": "https://example.com/mcp",
            "sub": "attacker|999",
            "iat": now,
            "exp": now + 300,
        },
        priv,
        algorithm="RS256",
        headers={"kid": "k1"},
    )
    expired = jwt.encode(
        {
            "iss": "https://idp.example.com/",
            "aud": "https://example.com/mcp",
            "sub": "owner|123",
            "iat": now - 120,
            "exp": now - 60,
        },
        priv,
        algorithm="RS256",
        headers={"kid": "k1"},
    )
    wrong_aud = jwt.encode(
        {
            "iss": "https://idp.example.com/",
            "aud": "https://other.example.com",
            "sub": "owner|123",
            "iat": now,
            "exp": now + 300,
        },
        priv,
        algorithm="RS256",
        headers={"kid": "k1"},
    )

    with respx.mock:
        respx.get(jwks_url).mock(return_value=httpx.Response(200, json={"keys": [jwk]}))
        claims = await verifier.verify_token(valid_token)
        assert claims["sub"] == "owner|123"

        with pytest.raises(AuthError, match="subject"):
            await verifier.verify_token(wrong_sub)
        with pytest.raises(AuthError, match="Token validation failed"):
            await verifier.verify_token(expired)
        with pytest.raises(AuthError, match="Token validation failed"):
            await verifier.verify_token(wrong_aud)


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "ftp://example.com/video.mp4",
        "http://127.0.0.1/secret",
        "http://localhost:8000/health",
        "http://10.0.0.5/internal.mp4",
        "http://192.168.1.10/img.png",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/secret",
        "http://[::ffff:127.0.0.1]/secret",
        "http://metadata.google.internal/",
        "http://service.internal/video.mp4",
        "http://router.localhost/video.mp4",
        "http://user:pass@example.com/video.mp4",
        "http://example.com:invalid/video.mp4",
    ],
)
def test_ssrf_blocks_dangerous_urls(bad_url: str) -> None:
    with pytest.raises(SSRFBlockedError):
        validate_external_url(bad_url, resolve_dns=False)


def test_ssrf_allows_public_ip_and_signed_tokens() -> None:
    assert validate_external_url("https://93.184.216.34/video.mp4", resolve_dns=False)

    token = sign_payload({"role": "admin", "csrf": "abc"}, secret="s" * 32, ttl_seconds=60)
    with pytest.raises(SecurityError, match="SESSION_SECRET"):
        sign_payload({"role": "admin"}, secret="weak")
    data = verify_signed_payload(token, secret="s" * 32)
    assert data is not None and data["role"] == "admin"
    assert verify_signed_payload(token, secret="w" * 32) is None
    assert verify_admin_token("pw", "pw") is True
    assert verify_admin_token("pw", "other") is False

    verifier, challenge = generate_pkce_pair()
    assert len(verifier) >= 43
    assert len(challenge) >= 43
    assert verifier != challenge



def test_production_settings_fail_closed(fernet_key: str) -> None:
    base = {
        "environment": "production",
        "public_base_url": "https://social.example.com",
        "public_domain": "social.example.com",
        "s3_public_base_url": "https://media.social.example.com",
        "cookie_secure": True,
        "auth_disabled": False,
        "session_secret": "s" * 48,
        "dashboard_admin_token": "a" * 48,
        "fernet_key": fernet_key,
        "oauth_issuer_url": "https://issuer.example.com/",
        "oauth_jwks_url": "https://issuer.example.com/.well-known/jwks.json",
        "oauth_audience": "https://social.example.com/mcp",
        "allowed_owner_sub": "owner-123",
    }
    settings = Settings(**base)
    assert settings.environment == "production"

    for key, value in (
        ("auth_disabled", True),
        ("allow_mcp_approval", True),
        ("cookie_secure", False),
        ("session_secret", "short"),
        ("dashboard_admin_token", "short"),
        ("oauth_jwks_url", "http://issuer.example.com/jwks"),
        ("oauth_audience", ""),
        ("allowed_owner_sub", ""),
    ):
        invalid = {**base, key: value}
        with pytest.raises(ValueError):
            Settings(**invalid)


@pytest.mark.asyncio
async def test_jwt_requires_key_id_and_required_claims() -> None:
    priv, jwk = _generate_rsa_jwk("required-kid")
    url = "https://idp.example.com/.well-known/jwks.json"
    verifier = OAuthJWTVerifier(
        issuer_url="https://idp.example.com",
        jwks_url=url,
        audience="https://example.com/mcp",
        allowed_owner_sub="owner|123",
    )
    now = int(time.time())
    no_iat = jwt.encode(
        {
            "iss": "https://idp.example.com",
            "aud": "https://example.com/mcp",
            "sub": "owner|123",
            "exp": now + 300,
        },
        priv,
        algorithm="RS256",
        headers={"kid": "required-kid"},
    )
    no_kid = jwt.encode(
        {
            "iss": "https://idp.example.com",
            "aud": "https://example.com/mcp",
            "sub": "owner|123",
            "iat": now,
            "exp": now + 300,
        },
        priv,
        algorithm="RS256",
    )
    with respx.mock:
        respx.get(url).mock(return_value=httpx.Response(200, json={"keys": [jwk]}))
        with pytest.raises(AuthError, match="Token validation failed"):
            await verifier.verify_token(no_iat)
        with pytest.raises(AuthError, match="key id"):
            await verifier.verify_token(no_kid)

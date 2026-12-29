"""Authenticated tenant context for MCP resource isolation."""
from __future__ import annotations

from contextvars import ContextVar

from src.config import get_settings

_authenticated_owner_sub: ContextVar[str | None] = ContextVar(
    "authenticated_owner_sub", default=None
)


def set_authenticated_owner_sub(owner_sub: str):
    """Set the verified OAuth subject for the current request context."""
    return _authenticated_owner_sub.set(owner_sub)


def reset_authenticated_owner_sub(token) -> None:
    """Restore the prior request tenant after the ASGI request completes."""
    _authenticated_owner_sub.reset(token)


def current_owner_sub() -> str:
    """Return the verified tenant subject or fail closed outside trusted requests.

    Direct function calls in tests and local development use the configured owner.
    Production MCP calls must have a verified OAuth subject set by the HTTP gateway.
    """
    owner_sub = _authenticated_owner_sub.get()
    if owner_sub:
        return owner_sub
    settings = get_settings()
    if settings.environment == "test":
        return settings.allowed_owner_sub or "__test__"
    if settings.environment == "development" and settings.allowed_owner_sub:
        return settings.allowed_owner_sub
    raise PermissionError("An authenticated tenant identity is required.")

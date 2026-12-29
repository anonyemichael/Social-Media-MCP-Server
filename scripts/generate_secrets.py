"""Generate fresh cryptographic secrets for .env configuration."""

from __future__ import annotations

import secrets

from cryptography.fernet import Fernet


def main() -> None:
    print(f"FERNET_KEY={Fernet.generate_key().decode('utf-8')}")
    print(f"SESSION_SECRET={secrets.token_urlsafe(32)}")
    print(f"DASHBOARD_ADMIN_TOKEN={secrets.token_urlsafe(32)}")


if __name__ == "__main__":
    main()

"""Pinned DNS transport for untrusted media downloads."""

from __future__ import annotations

import asyncio
import ipaddress
import socket

import httpx

from src.security import SSRFBlockedError


def resolve_public_ip(host: str, port: int) -> str:
    """Resolve once, reject mixed public/private answers, and return a pinned address."""
    try:
        address = ipaddress.ip_address(host)
        if not address.is_global:
            raise SSRFBlockedError(f"Blocked non-public IP address: {address}")
        return address.compressed
    except ValueError:
        pass

    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise SSRFBlockedError("Unable to resolve media source hostname.") from exc

    addresses = {ipaddress.ip_address(item[4][0]) for item in records}
    if not addresses:
        raise SSRFBlockedError("Media source hostname resolved to no addresses.")
    if any(not address.is_global for address in addresses):
        raise SSRFBlockedError("Media source hostname resolves to a non-public address.")
    return sorted(addresses, key=lambda item: (item.version, int(item)))[0].compressed


class PinnedDNSAsyncTransport(httpx.AsyncBaseTransport):
    """Connect to the validated DNS answer rather than resolving again at connect time."""

    def __init__(self) -> None:
        self._inner = httpx.AsyncHTTPTransport(retries=0, trust_env=False)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        pinned = await asyncio.to_thread(resolve_public_ip, host, port)
        headers = request.headers.copy()
        headers["host"] = request.url.netloc.decode("ascii")
        extensions = dict(request.extensions)
        if request.url.scheme == "https":
            extensions["sni_hostname"] = host.encode("ascii")
        rewritten = httpx.Request(
            request.method,
            request.url.copy_with(host=pinned),
            headers=headers,
            stream=request.stream,
            extensions=extensions,
        )
        return await self._inner.handle_async_request(rewritten)

    async def aclose(self) -> None:
        await self._inner.aclose()

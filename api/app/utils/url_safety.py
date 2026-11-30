"""Outbound URL safety checks that block SSRF against internal addresses.

Every server-side fetch of a user-supplied URL must go through ``safe_get`` so
that loopback, private, link-local (e.g. VPS metadata at 169.254.169.254) and
other non-public destinations are rejected before any request is sent, and
again on every redirect hop.

Known limitation: the hostname is resolved once for the check and again by
httpx for the actual connection, so a DNS-rebinding attacker with a very short
TTL could still race the two lookups.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit

import httpx

ALLOWED_SCHEMES = ("http", "https")
MAX_REDIRECTS = 5


class UnsafeUrlError(Exception):
    """Raised when a URL targets a disallowed scheme or a non-public address."""


class UrlResolutionError(Exception):
    """Raised when a URL's hostname cannot be resolved."""


def is_public_ip(value: str) -> bool:
    """Return whether *value* is a globally routable unicast IP address."""
    try:
        ip = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


async def resolve_host(host: str, port: int) -> list[str]:
    """Resolve *host* to every IP address it maps to."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise UrlResolutionError(f"Could not resolve host {host!r}") from exc
    return [str(info[4][0]) for info in infos]


async def assert_public_url(url: str) -> None:
    """Raise ``UnsafeUrlError`` unless *url* is http(s) and resolves only to public IPs."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UnsafeUrlError(f"Disallowed URL scheme: {parts.scheme!r}")
    host = parts.hostname
    if not host:
        raise UnsafeUrlError("URL has no host")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeUrlError("URL has an invalid port") from exc

    addresses = await resolve_host(host, port)
    if not addresses:
        raise UrlResolutionError(f"Could not resolve host {host!r}")
    # Reject if ANY resolved address is internal, so a mixed record set cannot slip through.
    if not all(is_public_ip(address) for address in addresses):
        raise UnsafeUrlError(f"Host {host!r} resolves to a non-public address")


async def safe_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    max_redirects: int = MAX_REDIRECTS,
) -> httpx.Response:
    """GET *url*, validating the destination before the request and on every redirect hop.

    Redirects are followed manually (the client's own ``follow_redirects`` is
    overridden) so that each ``Location`` target is checked before it is fetched.
    """
    current = url
    for _ in range(max_redirects + 1):
        await assert_public_url(current)
        response = await client.get(current, headers=headers, follow_redirects=False)
        if not response.is_redirect:
            return response
        location = response.headers.get("location", "")
        if not location:
            return response
        await response.aclose()
        current = urljoin(str(response.url), location)
    raise httpx.TooManyRedirects(f"Exceeded {max_redirects} redirects", request=response.request)

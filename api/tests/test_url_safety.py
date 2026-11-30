"""Tests for outbound URL SSRF protection and import URL normalization."""
from __future__ import annotations

import httpx
import pytest

from app.routers.tables import normalize_import_url
from app.utils import url_safety
from app.utils.url_safety import (
    UnsafeUrlError,
    assert_public_url,
    is_public_ip,
    safe_get,
)


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("93.184.216.34", True),
        ("2606:2800:220:1:248:1893:25c8:1946", True),
        ("127.0.0.1", False),
        ("10.1.2.3", False),
        ("172.17.0.2", False),  # docker bridge
        ("192.168.0.1", False),
        ("169.254.169.254", False),  # Vultr / cloud metadata
        ("100.64.0.1", False),  # carrier-grade NAT
        ("0.0.0.0", False),
        ("::1", False),
        ("fe80::1", False),
        ("fd00::1", False),
        ("::ffff:127.0.0.1", False),  # IPv4-mapped loopback
        ("224.0.0.1", False),
        ("not-an-ip", False),
    ],
)
def test_is_public_ip(address: str, expected: bool) -> None:
    """Only globally routable unicast addresses are public."""
    assert is_public_ip(address) is expected


@pytest.fixture
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Replace DNS with a mutable mapping; IP literals resolve to themselves."""
    table: dict[str, list[str]] = {"example.com": ["93.184.216.34"]}

    async def fake_resolve(host: str, port: int) -> list[str]:
        return table.get(host, [host])

    monkeypatch.setattr(url_safety, "resolve_host", fake_resolve)
    return table


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/x",
        "http://localhost/",
        "http://127.0.0.1:8000/docs",
        "http://169.254.169.254/latest/user-data",
        "http://[::1]/",
        "http:///nohost",
    ],
)
async def test_assert_public_url_rejects_unsafe(url: str, fake_dns: dict[str, list[str]]) -> None:
    """Non-http(s) schemes and internal destinations are rejected."""
    fake_dns["localhost"] = ["127.0.0.1"]
    with pytest.raises(UnsafeUrlError):
        await assert_public_url(url)


@pytest.mark.asyncio
async def test_assert_public_url_rejects_mixed_dns_records(fake_dns: dict[str, list[str]]) -> None:
    """A hostname with any internal record is rejected even if another record is public."""
    fake_dns["mixed.example"] = ["93.184.216.34", "10.0.0.1"]
    with pytest.raises(UnsafeUrlError):
        await assert_public_url("https://mixed.example/table")


@pytest.mark.asyncio
async def test_assert_public_url_allows_public_http_and_https(fake_dns: dict[str, list[str]]) -> None:
    """Plain http is still allowed for older table sites."""
    await assert_public_url("http://example.com/table.html")
    await assert_public_url("https://example.com/table.html")


@pytest.mark.asyncio
async def test_safe_get_follows_public_redirects(fake_dns: dict[str, list[str]]) -> None:
    """Public-to-public redirects are followed manually."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/a":
            return httpx.Response(301, headers={"Location": "/b"})
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        response = await safe_get(client, "https://example.com/a")

    assert response.text == "ok"
    assert str(response.url) == "https://example.com/b"


@pytest.mark.asyncio
async def test_safe_get_caps_redirects(fake_dns: dict[str, list[str]]) -> None:
    """Redirect loops stop after the configured limit."""

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "/loop"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.TooManyRedirects):
            await safe_get(client, "https://example.com/loop", max_redirects=3)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("example.com/table.html", "https://example.com/table.html"),
        ("  example.com/table.html  ", "https://example.com/table.html"),
        ("//example.com/t", "https://example.com/t"),
        ("http://example.com/t", "http://example.com/t"),
        ("HTTPS://example.com/t", "https://example.com/t"),
        ("https://example.com/t", "https://example.com/t"),
    ],
)
def test_normalize_import_url(raw: str, expected: str) -> None:
    """Missing schemes default to https; existing http(s) schemes are kept."""
    assert normalize_import_url(raw) == expected


@pytest.mark.parametrize("raw", ["", "   ", "ftp://example.com/t", "javascript://x", "https://"])
def test_normalize_import_url_rejects(raw: str) -> None:
    """Empty input and non-http(s) schemes are rejected."""
    with pytest.raises(ValueError):
        normalize_import_url(raw)

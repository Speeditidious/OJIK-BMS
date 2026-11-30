"""Tests for remote difficulty table fetching."""
from __future__ import annotations

import httpx
import pytest

from app.parsers.table_fetcher import fetch_table
from app.utils.url_safety import UnsafeUrlError

_FAKE_DNS = {"example.com": ["93.184.216.34"], "internal.example": ["10.0.0.5"]}


@pytest.fixture(autouse=True)
def _stub_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve test hostnames without real DNS; IP literals resolve to themselves."""

    async def fake_resolve(host: str, port: int) -> list[str]:
        return _FAKE_DNS.get(host, [host])

    monkeypatch.setattr("app.utils.url_safety.resolve_host", fake_resolve)


@pytest.mark.asyncio
async def test_fetch_table_resolves_relative_header_after_redirect() -> None:
    """Relative bmstable URLs should use the final redirected page URL."""

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://example.com/table":
            return httpx.Response(301, headers={"Location": "https://example.com/table/"})
        if url == "https://example.com/table/":
            return httpx.Response(
                200,
                text='<html><head><meta name="bmstable" content="header.json"></head></html>',
            )
        if url == "https://example.com/table/header.json":
            return httpx.Response(200, json={"name": "Redirected", "data_url": "data.json"})
        if url == "https://example.com/table/data.json":
            return httpx.Response(
                200,
                json=[{"md5": "a" * 32, "level": "1", "title": "Song A"}],
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    ) as client:
        table = await fetch_table("https://example.com/table", client=client)

    assert table["header"]["name"] == "Redirected"
    assert table["songs"][0]["md5"] == "a" * 32


@pytest.mark.asyncio
async def test_fetch_table_decodes_html_entities_in_display_text() -> None:
    """External table JSON should not persist HTML entities in display text."""

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://example.com/header.json":
            return httpx.Response(200, json={"name": "Entity Table", "data_url": "data.json"})
        if url == "https://example.com/data.json":
            return httpx.Response(
                200,
                json=[
                    {
                        "md5": "b" * 32,
                        "level": "1",
                        "title": "lack &quot;0&quot; clock",
                        "artist": "Alice &amp; Bob",
                    }
                ],
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    ) as client:
        table = await fetch_table("https://example.com/header.json", client=client)

    assert table["songs"][0]["title"] == 'lack "0" clock'
    assert table["songs"][0]["artist"] == "Alice & Bob"


@pytest.mark.asyncio
async def test_fetch_table_blocks_data_url_pointing_at_metadata_service() -> None:
    """An external header must not be able to aim data_url at an internal address."""
    requested: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if str(request.url) == "https://example.com/header.json":
            return httpx.Response(
                200, json={"name": "Evil", "data_url": "http://169.254.169.254/v1.json"}
            )
        return httpx.Response(200, json=[{"md5": "c" * 32, "level": "1"}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(UnsafeUrlError):
            await fetch_table("https://example.com/header.json", client=client)

    assert requested == ["https://example.com/header.json"]


@pytest.mark.asyncio
async def test_fetch_table_blocks_redirect_to_internal_host() -> None:
    """A public page redirecting to an internal host must be stopped before the hop."""
    requested: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        if str(request.url) == "https://example.com/table":
            return httpx.Response(302, headers={"Location": "http://internal.example/admin"})
        return httpx.Response(200, text="secret")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), follow_redirects=True
    ) as client:
        with pytest.raises(UnsafeUrlError):
            await fetch_table("https://example.com/table", client=client)

    assert requested == ["https://example.com/table"]

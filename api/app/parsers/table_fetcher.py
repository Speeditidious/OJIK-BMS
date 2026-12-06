"""BMS difficulty table fetcher and parser.

Supports two source formats:
  1. HTML page with <meta name="bmstable" content="header_url"> tag
  2. Direct header.json URL

The parsed result is normalized to:
  {
    "header": { ...original header.json fields },
    "songs": [ {level, md5, sha256, title, artist, url, url_diff, name_diff, ...}, ... ],
    "level_order": ["sl0", "sl1", ...],  # ordered level list
    "courses": [ {name, md5_list, sha256_list, constraint}, ... ]
  }
"""
from __future__ import annotations

import json
import logging
import re
from datetime import UTC
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

from app.utils.text_normalization import normalize_display_text
from app.utils.url_safety import safe_get

logger = logging.getLogger(__name__)

# Base directory for local table cache
TABLES_DIR = Path(__file__).parent.parent.parent / "difficulty_tables"


class _MetaTagParser(HTMLParser):
    """Minimal HTML parser: extracts <meta name="bmstable" content="...">."""

    def __init__(self) -> None:
        super().__init__()
        self.bmstable_url: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "meta":
            return
        attrs_dict: dict[str, str] = {k.lower(): (v or "") for k, v in attrs}
        if attrs_dict.get("name", "").lower() == "bmstable":
            self.bmstable_url = attrs_dict.get("content")


def _make_absolute(url: str, base_url: str) -> str:
    """Resolve a potentially relative URL against a base URL."""
    if url.startswith(("http://", "https://")):
        return url
    return urljoin(base_url, url)


def _derive_level_order(songs: list[dict]) -> list[str]:
    """Build an ordered, de-duplicated level list from song data.

    Tries to sort numerically where possible (sl0 < sl1 < sl10),
    otherwise falls back to the original insertion order.
    """
    seen: dict[str, int] = {}
    for song in songs:
        level = str(song.get("level", "")).strip()
        if level and level not in seen:
            seen[level] = len(seen)

    def _sort_key(lvl: str) -> tuple[str, int]:
        m = re.match(r"^(.*?)(\d+)$", lvl)
        if m:
            return (m.group(1), int(m.group(2)))
        return (lvl, 0)

    return sorted(seen.keys(), key=_sort_key)


def _parse_courses_from_header(header: dict) -> list[dict[str, Any]]:
    """Extract course entries from header.json course/grade fields.

    Returns normalized course dicts with hash lists and constraint tokens.
    """
    courses: list[dict[str, Any]] = []

    def _hash_list(values: Any) -> list[str | None]:
        if not isinstance(values, list):
            return []
        normalized = [(value.strip().lower() or None) if isinstance(value, str) else None for value in values]
        return normalized if any(normalized) else []

    def _constraint_list(values: Any) -> list[str]:
        if not isinstance(values, list):
            return []
        seen: set[str] = set()
        normalized: list[str] = []
        for value in values:
            if not isinstance(value, str):
                continue
            token = value.strip().lower()
            if token and token not in seen:
                seen.add(token)
                normalized.append(token)
        return normalized

    def _push(entry: dict[str, Any]) -> None:
        name = entry.get("name") or ""
        md5s = _hash_list(entry.get("md5") or entry.get("md5hash") or [])
        sha256s = _hash_list(entry.get("sha256") or entry.get("sha256hash") or [])
        if not name or (not md5s and not sha256s):
            return
        courses.append(
            {
                "name": name,
                "md5_list": md5s,
                "sha256_list": sha256s,
                "constraint": _constraint_list(entry.get("constraint") or []),
            }
        )

    raw_grade: list[dict] = header.get("grade") or []
    for entry in raw_grade:
        if isinstance(entry, dict):
            _push(entry)

    raw_course: list[Any] = header.get("course") or []
    for item in raw_course:
        if isinstance(item, list):
            for entry in item:
                if isinstance(entry, dict):
                    _push(entry)
        elif isinstance(item, dict):
            _push(item)

    return courses


def _normalize(header: dict, raw_songs: list[dict]) -> dict:
    """Normalize raw header + song list into the canonical stored format."""
    songs: list[dict] = []
    for song in raw_songs:
        normalized: dict[str, Any] = {
            "level": str(song.get("level", "")).strip(),
            "md5": (song.get("md5") or song.get("md5hash") or "").lower(),
            "sha256": (song.get("sha256") or song.get("sha256hash") or "").lower(),
            "title": normalize_display_text(song.get("title") or song.get("title_yomigana") or ""),
            "artist": normalize_display_text(song.get("artist") or ""),
            "url": song.get("url") or "",
            "url_diff": song.get("url_diff") or "",
            "name_diff": normalize_display_text(song.get("name_diff") or ""),
        }
        # Pass through any extra fields
        for k, v in song.items():
            if k not in normalized:
                normalized[k] = v
        songs.append(normalized)

    raw_level_order = header.get("level_order") or _derive_level_order(songs)
    level_order = [str(lv) for lv in raw_level_order]  # normalize int → str
    courses = _parse_courses_from_header(header)

    return {
        "header": header,
        "songs": songs,
        "level_order": level_order,
        "courses": courses,
        "symbol": header.get("symbol") or None,
    }


async def fetch_table(
    url: str,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict:
    """Fetch and parse a BMS difficulty table from *url*.

    Args:
        url: HTML page or header.json URL.
        client: Optional pre-created httpx client (re-used for efficiency).

    Returns:
        Normalized table dict with keys: header, songs, level_order, courses.

    Raises:
        httpx.HTTPError: on network / HTTP errors.
        ValueError: if the page has no recognizable bmstable meta tag.
        UnsafeUrlError: if any hop (page, header, data, or redirect) targets a
            non-public address or a non-http(s) scheme.
        UrlResolutionError: if a hostname cannot be resolved.
    """
    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)

    try:
        req_headers: dict[str, str] = {"User-Agent": "OJIK-BMS-TableFetcher/1.0"}

        resp = await safe_get(client, url, headers=req_headers)
        resp.raise_for_status()
        page_url = str(resp.url)

        parsed = urlparse(page_url)
        is_json = parsed.path.endswith(".json") or "json" in resp.headers.get(
            "content-type", ""
        )

        def _safe_json(response: httpx.Response, label: str) -> Any:
            text = response.text
            if not text.strip():
                raise ValueError(f"Empty response body from {label} (status {response.status_code})")
            try:
                return response.json()
            except Exception as exc:
                snippet = text[:200].replace("\n", " ")
                raise ValueError(f"Invalid JSON from {label}: {exc} — response preview: {snippet!r}") from exc

        if is_json:
            header_url = page_url
            header_base_url = header_url
            header: dict = _safe_json(resp, f"header {header_url}")
        else:
            parser = _MetaTagParser()
            parser.feed(resp.text)
            if not parser.bmstable_url:
                raise ValueError(f"No <meta name='bmstable'> found at {url}")
            header_url = _make_absolute(parser.bmstable_url, page_url)
            header_resp = await safe_get(client, header_url, headers=req_headers)
            header_resp.raise_for_status()
            header_base_url = str(header_resp.url)
            header = _safe_json(header_resp, f"header {header_url}")

        data_url_raw: str = header.get("data_url") or header.get("data_url_no_cache", "")
        if not data_url_raw:
            raise ValueError(f"header.json at {header_url} has no data_url field")

        data_url = _make_absolute(data_url_raw, header_base_url)
        data_resp = await safe_get(client, data_url, headers=req_headers)
        data_resp.raise_for_status()

        raw_songs: list[dict] = _safe_json(data_resp, f"data {data_url}")
        if not isinstance(raw_songs, list):
            raise ValueError(f"data.json at {data_url} is not a JSON array")

        return _normalize(header, raw_songs)

    finally:
        if own_client:
            await client.aclose()


def save_table_to_disk(slug: str, table_data: dict) -> None:
    """Persist header.json and data.json to the local cache folder."""
    import shutil
    from datetime import datetime

    config = _load_config()
    backup_count: int = config.get("backup_count", 3)

    table_dir = TABLES_DIR / slug
    table_dir.mkdir(parents=True, exist_ok=True)

    header_path = table_dir / "header.json"
    data_path = table_dir / "data.json"

    if header_path.exists() and data_path.exists():
        ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        backup_dir = table_dir / "backups" / ts
        backup_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(header_path, backup_dir / "header.json")
        shutil.copy2(data_path, backup_dir / "data.json")

        backups_root = table_dir / "backups"
        all_backups = sorted(backups_root.iterdir())
        for old in all_backups[:-backup_count]:
            shutil.rmtree(old, ignore_errors=True)

    header_path.write_text(
        json.dumps(table_data["header"], ensure_ascii=False, indent=2), encoding="utf-8"
    )
    data_path.write_text(
        json.dumps(table_data["songs"], ensure_ascii=False, indent=2), encoding="utf-8"
    )


def load_table_from_disk(slug: str) -> dict | None:
    """Load the cached table data from disk, or return None if not cached."""
    table_dir = TABLES_DIR / slug
    header_path = table_dir / "header.json"
    data_path = table_dir / "data.json"

    if not header_path.exists() or not data_path.exists():
        return None

    header = json.loads(header_path.read_text(encoding="utf-8"))
    songs = json.loads(data_path.read_text(encoding="utf-8"))

    raw_level_order = header.get("level_order") or _derive_level_order(songs)
    level_order = [str(lv) for lv in raw_level_order]  # normalize int → str
    courses = _parse_courses_from_header(header)
    return {"header": header, "songs": songs, "level_order": level_order, "courses": courses, "symbol": header.get("symbol") or None}


def _load_config() -> dict:
    import tomllib
    config_path = TABLES_DIR / "config.toml"
    if not config_path.exists():
        return {}
    with open(config_path, "rb") as f:
        return tomllib.load(f)


def get_default_table_configs() -> list[dict]:
    """Return the list of default table configs from config.toml."""
    return _load_config().get("default_tables", [])


DEFAULT_UPDATE_SCHEDULE = {"type": "weekly", "day_of_week": "mon", "hour": 4, "minute": 0}


def get_update_config() -> dict:
    """Return update-related settings from config.toml."""
    config = _load_config()
    return {
        "update_schedule": config.get("update_schedule", dict(DEFAULT_UPDATE_SCHEDULE)),
        "user_table_update_schedule": config.get("user_table_update_schedule", dict(DEFAULT_UPDATE_SCHEDULE)),
        "update_timezone": config.get("update_timezone", "Asia/Seoul"),
        "backup_count": config.get("backup_count", 3),
        "min_request_interval_hours": config.get("min_request_interval_hours", 6),
    }

"""Helpers for identifying records imported during a user's first sync."""

from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import Date, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.score import UserScore
from app.utils.client_types import score_client_filter, stats_client_type
from app.utils.response_cache import ResponseCache

INITIAL_SYNC_WINDOW_HOURS = 3
INITIAL_SYNC_SQL_INTERVAL = f"interval '{INITIAL_SYNC_WINDOW_HOURS} hours'"


def parse_first_synced_at(value: str | None) -> datetime | None:
    """Parse a stored first-sync timestamp as a timezone-aware datetime."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def initial_sync_cutoff(value: str | None) -> datetime | None:
    """Return the end timestamp of the first-sync uncertainty window."""
    first_synced_at = parse_first_synced_at(value)
    if first_synced_at is None:
        return None
    return first_synced_at + timedelta(hours=INITIAL_SYNC_WINDOW_HOURS)


def is_initial_sync_timestamp(
    first_synced_at: dict[str, str] | None,
    client_type: str | None,
    synced_at: datetime | None,
) -> bool:
    """Return whether a row's sync timestamp falls inside the first-sync window."""
    if not first_synced_at or not client_type or synced_at is None:
        return False

    cutoff = initial_sync_cutoff(first_synced_at.get(stats_client_type(client_type)))
    if cutoff is None:
        return False

    if synced_at.tzinfo is None:
        synced_at = synced_at.replace(tzinfo=UTC)
    return synced_at <= cutoff


# A first-sync day with at least this many chart records is treated as a bulk
# import (e.g. LR2 history without play timestamps lumped on the sync date)
# and hidden from record-update views. Smaller first-sync days stay visible.
BULK_INITIAL_SYNC_MIN_ROWS = 200

# Bulk days are immutable once the first-sync window has closed, so they are
# cached per (user, client family, first_synced_at value).
_BULK_DAYS_CACHE: ResponseCache[tuple[str, str, str], frozenset[date]] = ResponseCache(4096, 86400)


def score_day_expr(recorded_at: Any, synced_at: Any) -> Any:
    """Return the UTC effective-date SQL expression used by daily activity views."""
    return cast(func.timezone("UTC", func.coalesce(recorded_at, synced_at)), Date)


async def fetch_bulk_initial_sync_days(db: AsyncSession, user: Any) -> dict[str, frozenset[date]]:
    """Return, per client family, the UTC days whose first-sync chart rows reach the bulk threshold.

    Only rows synced inside the family's first-sync window count. Course rows
    and NO PLAY rows are not counted; the returned days hide every first-sync
    row of that family on that day (courses included).
    """
    result: dict[str, frozenset[date]] = {}
    now = datetime.now(UTC)
    for family, ts_str in (getattr(user, "first_synced_at", None) or {}).items():
        cutoff = initial_sync_cutoff(ts_str)
        if cutoff is None:
            continue
        key = (str(user.id), family, ts_str)
        cached = _BULK_DAYS_CACHE.get(key)
        if cached is not None:
            result[family] = cached
            continue
        day = score_day_expr(UserScore.recorded_at, UserScore.synced_at)
        rows = await db.execute(
            select(day.label("day"))
            .where(
                UserScore.user_id == user.id,
                score_client_filter(UserScore.client_type, family),
                UserScore.synced_at <= cutoff,
                UserScore.fumen_hash_others.is_(None),
                or_(UserScore.clear_type.is_(None), UserScore.clear_type != 0),
            )
            .group_by(day)
            .having(func.count() >= BULK_INITIAL_SYNC_MIN_ROWS)
        )
        days = frozenset(row.day for row in rows.all())
        if now > cutoff:
            _BULK_DAYS_CACHE[key] = days
        result[family] = days
    return result

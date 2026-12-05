"""Client identities shared by synchronization, scoring and dashboard queries."""
from datetime import UTC, datetime
from typing import Any


BMZ_SCORE_CLIENT_TYPES = frozenset({"bmz_beatoraja", "bmz_lr2oraja", "bmz_lr2oraja_dx"})
SCORE_CLIENT_TYPES = frozenset({"lr2", "beatoraja"}) | BMZ_SCORE_CLIENT_TYPES
STATS_CLIENT_TYPES = frozenset({"lr2", "beatoraja", "bmz"})
FUMEN_DETAIL_CLIENT_TYPES = STATS_CLIENT_TYPES


def is_bmz(client_type: str | None) -> bool:
    """Return whether a score identity belongs to the BMZ family."""
    return client_type in BMZ_SCORE_CLIENT_TYPES


def judgment_family(client_type: str | None) -> str | None:
    """Return the judgment encoding used by this client."""
    return "beatoraja" if is_bmz(client_type) else client_type


def stats_client_type(client_type: str | None) -> str | None:
    """Map a score rule to its shared player-stat identity."""
    return "bmz" if is_bmz(client_type) else client_type


def score_client_filter(column: Any, client_type: str) -> Any:
    """Build an exact score filter, aggregating the three BMZ rules for bmz."""
    return column.in_(sorted(BMZ_SCORE_CLIENT_TYPES)) if client_type == "bmz" else column == client_type


def effective_score_time(recorded_at: datetime | None, synced_at: datetime | None) -> datetime:
    """Return the effective score timestamp in UTC, sorting undated rows first."""
    timestamp = recorded_at or synced_at or datetime.min.replace(tzinfo=UTC)
    return timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=UTC)

"""Client identities shared by synchronization, scoring and dashboard queries."""
import functools
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import column, func, table
from sqlalchemy.dialects import postgresql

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


def eligible_score(model: Any) -> Any:
    """Exclude archived score rows from score reads."""
    return func.coalesce(model.options["history_only"].as_boolean(), False).is_(False)


def effective_score_time(recorded_at: datetime | None, synced_at: datetime | None) -> datetime:
    """Return the effective score timestamp in UTC, sorting undated rows first."""
    timestamp = recorded_at or synced_at or datetime.min.replace(tzinfo=UTC)
    return timestamp if timestamp.tzinfo is not None else timestamp.replace(tzinfo=UTC)


@functools.lru_cache(maxsize=8)
def score_eligibility_sql(alias: str = "us") -> str:
    """Render ``eligible_score`` for existing PostgreSQL text queries.

    Pure function of the alias; cached because compiling it costs milliseconds
    and recalculation renders it once per dan course.
    """
    columns = table(alias, column("client_type"), column("options", postgresql.JSONB))
    model = columns.c
    return str(eligible_score(model).compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))

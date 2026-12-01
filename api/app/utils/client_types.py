"""Client identities shared by synchronization, scoring and dashboard queries."""
import functools
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, case, column, func, not_, or_, table
from sqlalchemy.dialects import postgresql

BMZ_SCORE_CLIENT_TYPES = frozenset({"bmz_beatoraja", "bmz_lr2oraja", "bmz_lr2oraja_dx"})
SCORE_CLIENT_TYPES = frozenset({"lr2", "beatoraja"}) | BMZ_SCORE_CLIENT_TYPES
STATS_CLIENT_TYPES = frozenset({"lr2", "beatoraja", "bmz"})
FUMEN_DETAIL_CLIENT_TYPES = STATS_CLIENT_TYPES


def is_bmz(client_type: str | None) -> bool:
    """Return whether a score identity belongs to the BMZ family."""
    return bool(client_type and client_type.startswith("bmz_"))


def judgment_family(client_type: str | None) -> str | None:
    """Return the judgment encoding used by this client."""
    return "beatoraja" if is_bmz(client_type) else client_type


def stats_client_type(client_type: str | None) -> str | None:
    """Map a score rule to its shared player-stat identity."""
    return "bmz" if is_bmz(client_type) else client_type


def score_client_filter(column: Any, client_type: str) -> Any:
    """Build an exact score filter, aggregating the three BMZ rules for bmz."""
    return column.in_(sorted(BMZ_SCORE_CLIENT_TYPES)) if client_type == "bmz" else column == client_type


def bmz_lr2_import_sql(options: Any) -> Any:
    """Identify first-sync BMZ snapshots containing only imported LR2 records."""
    return func.coalesce((options["source_kinds"] == ["Lr2"]) | func.coalesce(options["imported_lr2"].as_boolean(), False), False)


def is_bmz_imported_event(client_type: str | None, options: dict | None) -> bool:
    """Identify imported-only BMZ snapshot events without suppressing best state."""
    if client_type not in BMZ_SCORE_CLIENT_TYPES or not options:
        return False
    explicit = options.get("bmz_import_only")
    if isinstance(explicit, bool):
        return explicit
    kinds = options.get("source_kinds")
    if isinstance(kinds, list) and kinds:
        return "Local" not in kinds
    kind = options.get("source_kind")
    return options.get("imported_lr2") is True or (isinstance(kind, str) and bool(kind) and kind != "Local")


def bmz_imported_event_sql(client_column: Any, options: Any) -> Any:
    """Build the SQL equivalent of imported-only snapshot event classification."""
    explicit = options["bmz_import_only"].as_boolean()
    kinds = options["source_kinds"].as_string()
    kind = options["source_kind"].as_string()
    # JSON array text keeps quoted element boundaries on PostgreSQL and SQLite.
    has_kinds = and_(kinds.like("[%"), kinds != "[]")
    imported = case(
        (explicit.is_not(None), explicit),
        (has_kinds, not_(kinds.like('%"Local"%'))),
        else_=or_(
            options["imported_lr2"].as_boolean().is_(True),
            and_(kind.is_not(None), kind != "", kind != "Local"),
        ),
    )
    return and_(score_client_filter(client_column, "bmz"), func.coalesce(imported, False))


def _declares_imports(client_type: str | None, values: dict) -> bool:
    """Return whether a BMZ row's provenance says imports were accumulated into it."""
    if not is_bmz(client_type):
        return False
    kinds = values.get("source_kinds")
    return (
        (isinstance(kinds, list) and any(kind != "Local" for kind in kinds))
        or values.get("imported_lr2") is True
        or (values.get("imported_play_count") or 0) > 0
    )


def _declares_imports_sql(client_column: Any, options: Any) -> Any:
    """Build the SQL equivalent of ``_declares_imports``."""
    kinds = options["source_kinds"].as_string()
    # Anything quoted that remains after removing "Local" is another source.
    other_source = and_(kinds.like("[%"), func.replace(kinds, '"Local"', "").like('%"%'))
    return and_(
        score_client_filter(client_column, "bmz"),
        or_(
            func.coalesce(other_source, False),
            options["imported_lr2"].as_boolean().is_(True),
            func.coalesce(options["imported_play_count"].as_integer(), 0) > 0,
        ),
    )


def eligible_score(model: Any) -> Any:
    """Select rows that may contribute to any state, event, baseline or ranking read.

    Archived rows, import-only rows and BMZ rows declaring accumulated imports
    stay stored but are never read. An eligible BMZ lane's best, accumulated from
    local plays, lives on its play rows.
    """
    archived = func.coalesce(model.options["history_only"].as_boolean(), False)
    return and_(
        archived.is_(False),
        not_(bmz_imported_event_sql(model.client_type, model.options)),
        not_(_declares_imports_sql(model.client_type, model.options)),
    )


def is_eligible_score(client_type: str | None, options: dict | None) -> bool:
    """Return the Python equivalent of ``eligible_score`` for a loaded row."""
    values = options or {}
    return not (
        values.get("history_only")
        or is_bmz_imported_event(client_type, values)
        or _declares_imports(client_type, values)
    )


def score_event_order(options: dict | None) -> int:
    """Return a BMZ segment's stable order when multiple events share a timestamp."""
    value = (options or {}).get("bmz_event_order")
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def score_event_order_sql(options: Any) -> Any:
    """Return the SQL segment-order value, preserving legacy timestamp ordering."""
    return func.coalesce(options["bmz_event_order"].as_integer(), 0)


def score_event_sort_key(recorded_at: datetime | None, synced_at: datetime | None, options: dict | None) -> tuple[datetime, int]:
    """Order score snapshots by effective UTC time and stable segment order."""
    timestamp = recorded_at or synced_at or datetime.min.replace(tzinfo=UTC)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    return timestamp, score_event_order(options)


@functools.lru_cache(maxsize=8)
def score_eligibility_sql(alias: str = "us") -> str:
    """Render ``eligible_score`` for existing PostgreSQL text queries.

    Pure function of the alias; cached because compiling it costs milliseconds
    and recalculation renders it once per dan course.
    """
    columns = table(alias, column("client_type"), column("options", postgresql.JSONB))
    model = columns.c
    return str(eligible_score(model).compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))

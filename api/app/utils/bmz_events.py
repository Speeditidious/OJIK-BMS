"""BMZ play state: accepted cumulative state versus what a play earned.

An eligible BMZ row is one real local play. Its columns
hold the lane's current accepted best. Imported records are excluded by the
client before accumulation. These optional embedded states separate what a play
produced from state proven only by BMZ's native aggregate:

- ``bmz_baseline``: accepted state before the play, ``None`` for the first
  record of a chart and rule.
- ``bmz_event_state``: accepted state right after the play. Present when the
  columns have moved on since.
- ``bmz_state_history``: later accepted states, each with the UTC epoch second
  ``at`` which it became known and its source ``order`` within that second.
  Historical views must not apply them earlier.
"""
from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import and_, case, or_

from app.utils.client_types import is_bmz, score_client_filter, score_event_order
from app.utils.score_rank import rank_from_exscore, rate_from_exscore

_SCORE_FIELDS = (
    "id", "user_id", "client_type", "scorehash", "fumen_sha256", "fumen_md5", "fumen_hash_others",
    "fumen_id", "clear_type", "exscore", "rate", "rank", "max_combo", "min_bp", "play_count",
    "clear_count", "judgments", "options", "recorded_at", "synced_at",
)
_STATE_FIELDS = ("clear_type", "exscore", "min_bp", "max_combo", "play_count", "clear_count")


def has_bmz_play_state(client_type: str | None, options: dict | None) -> bool:
    """Return whether a BMZ row records the state that preceded its play.

    Such a row's embedded baseline is authoritative, including its absence for a
    lane's first record. Other rows compare with earlier stored rows.
    """
    values = options or {}
    return is_bmz(client_type) and (
        values.get("bmz_event_order") is not None or isinstance(values.get("bmz_baseline"), dict)
    )


def _state_overrides(columns: Mapping[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Convert an embedded state into score-column values."""
    values = {field: state.get(field) for field in _STATE_FIELDS if field in columns}
    if state.get("exscore") != columns.get("exscore"):
        # Column rate and judgments describe another record; derive from this state.
        exscore, notes = state.get("exscore"), state.get("notes")
        known = exscore is not None and bool(notes)
        values["rate"] = rate_from_exscore(exscore, notes) if known else None
        values["rank"] = rank_from_exscore(exscore, notes) if known else None
        if "judgments" in columns:
            values["judgments"] = None
    return values


def _view(row: Any, state: dict[str, Any]) -> SimpleNamespace:
    """Return a detached copy of a score row showing an embedded state."""
    columns = {field: getattr(row, field, None) for field in _SCORE_FIELDS}
    return SimpleNamespace(**{**columns, **_state_overrides(columns, state)})


def event_score(row: Any) -> Any:
    """Return the row as of its play, hiding states learned afterwards."""
    state = (row.options or {}).get("bmz_event_state")
    if not is_bmz(row.client_type) or not isinstance(state, dict):
        return row
    return _view(row, state)


def baseline_score(row: Any) -> SimpleNamespace | None:
    """Return the accepted state embedded as preceding a row's play, if any."""
    state = (row.options or {}).get("bmz_baseline")
    return _view(row, state) if isinstance(state, dict) else None


def end_of_day(day: date) -> datetime:
    """Return the exclusive UTC cutoff covering a whole ``as_of`` date."""
    return datetime.combine(day + timedelta(days=1), time.min, tzinfo=UTC)


def state_before(row: Any, end: datetime) -> Any:
    """Return the row's accepted state as known strictly before ``end``.

    The caller still decides whether the play itself happened before ``end``.
    """
    options = row.options or {}
    state = options.get("bmz_event_state")
    if not is_bmz(row.client_type) or not isinstance(state, dict):
        return row
    # Dated views follow the evidence, not a column kept from a rewritten source.
    visible = [entry for entry in options.get("bmz_state_history") or [] if entry["at"] < end.timestamp()]
    return _view(row, visible[-1] if visible else state)


def _split_history_row(row: dict[str, Any]) -> list[tuple[int, int, dict[str, Any]]]:
    """Split a BMZ row into ``(order, phase, row)`` baseline, play and later states."""
    options = row.get("options") or {}
    # Rating sweeps advance state silently for entries that are not plays.
    silent = {**options, "bmz_import_only": True}
    order = score_event_order(options)
    parts: list[tuple[int, int, dict[str, Any]]] = []
    baseline = options.get("bmz_baseline")
    if isinstance(baseline, dict):
        parts.append((order, 0, {**row, **_state_overrides(row, baseline), "options": silent}))
    state = options.get("bmz_event_state")
    if not isinstance(state, dict):
        parts.append((order, 1, row))
        return parts
    parts.append((order, 1, {**row, **_state_overrides(row, state)}))
    for entry in options.get("bmz_state_history") or []:
        known_at = datetime.fromtimestamp(entry["at"], UTC)
        later = {**row, **_state_overrides(row, entry), "options": silent, "effective_ts": known_at}
        if "display_recorded_at" in row:
            later["display_recorded_at"] = known_at
        parts.append((entry.get("order", order), 2, later))
    return parts


def expand_bmz_history_rows(rows: list[dict[str, Any]], until: date | None = None) -> list[dict[str, Any]]:
    """Place every accepted state of BMZ rows at its own time.

    The result is globally re-ordered, so a state learned later never blocks the
    plays that happened before it. Histories without BMZ rows are returned as is.
    """
    if not any(is_bmz(row.get("client_type")) for row in rows):
        return rows
    parts: list[tuple[int, int, dict[str, Any]]] = []
    for row in rows:
        if is_bmz(row.get("client_type")):
            parts.extend(_split_history_row(row))
        else:
            parts.append((score_event_order(row.get("options")), 1, row))
    if until is not None:
        parts = [part for part in parts if part[2]["effective_ts"] is None or part[2]["effective_ts"].date() <= until]
    undated = datetime.max.replace(tzinfo=UTC)
    parts.sort(key=lambda part: (part[2]["effective_ts"] or undated, part[0], part[1]))
    return [row for _, _, row in parts]


def bmz_play_state_sql(client_column: Any, options: Any) -> Any:
    """Build the SQL equivalent of ``has_bmz_play_state``."""
    return and_(
        score_client_filter(client_column, "bmz"),
        or_(
            options["bmz_event_order"].as_integer().is_not(None),
            options["bmz_baseline"]["clear_type"].as_integer().is_not(None),
        ),
    )


def bmz_baseline_sql(options: Any, field: str) -> Any:
    """Return one integer metric of the embedded baseline, or NULL."""
    return options["bmz_baseline"][field].as_integer()


def bmz_event_metric_sql(client_column: Any, options: Any, column: Any, field: str) -> Any:
    """Return a metric as of the play: the embedded event state, else the column."""
    has_state = and_(
        score_client_filter(client_column, "bmz"),
        options["bmz_event_state"]["clear_type"].as_integer().is_not(None),
    )
    return case((has_state, options["bmz_event_state"][field].as_integer()), else_=column)

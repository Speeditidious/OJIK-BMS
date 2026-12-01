"""Play analysis data endpoints."""
import uuid
from datetime import UTC, datetime, timedelta
from datetime import date as date_cls
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Date, and_, case, cast, func, not_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.database import get_db
from app.core.security import get_current_user, get_current_user_optional
from app.models.course import Course
from app.models.difficulty_table import DifficultyTable, UserFavoriteDifficultyTable
from app.models.fumen import Fumen, FumenTableEntry
from app.models.goal import UserGoal
from app.models.ranking import UserRankingRecalcState, UserRatingUpdateDaily
from app.models.score import UserPlayerStats, UserScore
from app.models.user import User
from app.services.clear_type_display import display_clear_type
from app.services.client_aggregation import (
    CLIENT_LABEL,
    PerClientBest,
    aggregate_source_client,
)
from app.services.initial_sync import initial_sync_cutoff, is_initial_sync_timestamp
from app.services.level_display_preferences import (
    resolve_non_regular_hidden_levels,
    resolve_visible_table_ids,
)
from app.services.player_stats_reliability import lr2_stats_unreliable_sql
from app.services.ranking_calculator import BestScore
from app.services.ranking_config import get_ranking_config
from app.services.ranking_dashboard import (
    compute_rating_breakdown,
    compute_rating_updates,
    resolve_best_state_row,
    resolve_best_state_timestamps,
)
from app.services.rating_derived_data import (
    fetch_user_rating_update_count_for_date,
    fetch_user_rating_update_daily,
    fetch_user_rating_update_tables_for_date,
    fetch_user_table_rating_update_daily,
)
from app.services.score_history import is_play_count_only_update
from app.services.table_level_order import (
    normalize_level_order as _normalize_level_order,
)
from app.services.table_level_order import (
    split_table_level_order as _split_table_level_order,
)
from app.utils.bmz_events import (
    baseline_score,
    bmz_baseline_sql,
    bmz_event_metric_sql,
    bmz_play_state_sql,
    end_of_day,
    event_score,
    has_bmz_play_state,
    state_before,
)
from app.utils.client_types import (
    bmz_imported_event_sql,
    bmz_lr2_import_sql,
    eligible_score,
    judgment_family,
    score_client_filter,
    score_event_order_sql,
    score_event_sort_key,
    stats_client_type,
)
from app.utils.course_notes import course_notes_total
from app.utils.response_cache import ResponseCache
from app.utils.score_rank import max_minus_score, notes_from_judgments
from app.utils.timing import timed_endpoint

router = APIRouter(prefix="/analysis", tags=["analysis"])
_RATING_UPDATES_CACHE: ResponseCache[tuple[Any, ...], dict[str, Any]] = ResponseCache(2048, 3600)
_RATING_UPDATES_AGG_CACHE: ResponseCache[tuple[Any, ...], dict[str, Any]] = ResponseCache(2048, 3600)
_RATING_BREAKDOWN_CACHE: ResponseCache[tuple[Any, ...], dict[str, Any]] = ResponseCache(2048, 3600)
_CUSTOM_RANGE_MAX_DAYS = 730


def _non_no_play_score_filter():
    """Return a filter that excludes persisted NO PLAY rows while preserving score-only rows."""
    return and_(or_(UserScore.clear_type.is_(None), UserScore.clear_type != 0), eligible_score(UserScore))


def _rating_count_map(rows: list[dict[str, Any]]) -> dict[str, int]:
    """Return a `date -> count` map from stored or fallback daily rows."""
    return {
        str(row["date"]): int(row["count"])
        for row in rows
    }


async def _published_aggregate_status(user_id, ranking_tables, db):
    """Check all published tables without replaying score history."""
    from app.routers.rankings import _published_tables_status

    return await _published_tables_status(
        user_id, [table.table_id for table in ranking_tables], get_ranking_config(), db,
    )


async def _read_published_aggregate(user_id, ranking_tables, config, from_date, to_date, target_date, db):
    """Read aggregate rows and their published identity from one snapshot."""
    from app.routers.rankings import _load_build_rows, _table_build_compatible
    from app.services.rating_derived_data import _ranking_config_fingerprint

    engine = db.bind if hasattr(db.bind, "connect") else db.bind.engine
    # These are GET-only sessions; preserve already loaded objects for the caller.
    expire_on_commit = db.sync_session.expire_on_commit
    db.sync_session.expire_on_commit = False
    try:
        await db.commit()
    finally:
        db.sync_session.expire_on_commit = expire_on_commit
    async with engine.connect() as connection:
        await connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        async with AsyncSession(bind=connection, expire_on_commit=False) as snapshot:
            state = await snapshot.get(UserRankingRecalcState, user_id)
            compatible = state is not None
            build_identity = []
            derived_rows, rankings = await _load_build_rows(user_id, snapshot)
            fingerprint = _ranking_config_fingerprint(config)
            for table in ranking_tables:
                if not _table_build_compatible(table.table_id, state, derived_rows, rankings, fingerprint):
                    compatible = False
                derived = derived_rows.get(table.table_id)
                build_identity.append((
                    table.table_id,
                    derived.schema_version if derived else None,
                    derived.config_fingerprint if derived else None,
                    derived.source_version if derived else None,
                    derived.rating_content_revision if derived else None,
                ))
            pending = state is None or not compatible or (
                not state.legacy and state.requested_version > state.applied_version
            )
            generation = state.applied_version if state else None
            publication = state.published_version if state else None
            cache_key = (user_id, tuple(build_identity), generation, publication, pending, compatible, from_date, to_date, target_date)
            cached = _RATING_UPDATES_AGG_CACHE.get(cache_key)
            if cached is not None:
                return cached
            if target_date is not None:
                response = {
                    "date": target_date.isoformat(),
                    "count": await fetch_user_rating_update_count_for_date(user_id, target_date, snapshot) if compatible else 0,
                    "tables": await fetch_user_rating_update_tables_for_date(user_id, target_date, ranking_tables, snapshot) if compatible else [],
                }
            else:
                response = {"dates": await fetch_user_rating_update_daily(user_id, from_date, to_date, snapshot) if compatible else []}
            response.update(pending=pending, generation_identity=generation, published_version=publication)
            _RATING_UPDATES_AGG_CACHE[cache_key] = response
            return response


async def _fetch_aggregated_rating_update_rows(
    target_user: User,
    ranking_tables,
    from_date: date_cls,
    to_date: date_cls,
    db: AsyncSession,
) -> tuple[list[dict[str, Any]], bool]:
    """Return published overview rating-update rows and pending status."""
    if not ranking_tables:
        return [], False
    user_id = target_user.id
    await _published_aggregate_status(user_id, ranking_tables, db)
    response = await _read_published_aggregate(
        user_id, ranking_tables, get_ranking_config(), from_date, to_date, None, db,
    )
    return response["dates"], response["pending"]


async def _resolve_target_user(
    user_id: uuid.UUID | None,
    current_user: User | None,
    db: AsyncSession,
) -> User:
    """Resolve the requested dashboard target user."""
    if user_id is None:
        if current_user is None:
            raise HTTPException(status_code=401, detail="Authentication required")
        return current_user

    if current_user is not None and current_user.id == user_id:
        return current_user

    result = await db.execute(select(User).where(User.id == user_id))
    target_user = result.scalar_one_or_none()
    if target_user is None or not target_user.is_active:
        raise HTTPException(status_code=404, detail="User not found")
    return target_user


def _initial_sync_exclusion_filters(user: User) -> list:
    """Return SQLAlchemy filters that exclude scores imported during the initial
    bulk sync (synced_at <= first_synced_at[client_type] + initial sync window).
    """
    conditions = []
    for client_type, ts_str in (user.first_synced_at or {}).items():
        cutoff = initial_sync_cutoff(ts_str)
        if cutoff is not None:
            conditions.append(
                or_(
                    not_(score_client_filter(UserScore.client_type, client_type)),
                    not_(bmz_lr2_import_sql(UserScore.options)) if client_type == "bmz" else False,
                    UserScore.synced_at > cutoff,
                )
            )
    return conditions


def _rating_update_excluded_dates(user: User) -> set[date_cls]:
    """Return first-sync calendar dates that should skip rating-update aggregation."""
    first_synced = user.first_synced_at or {}
    excluded_dates: set[date_cls] = set()
    for client_type in ("lr2", "beatoraja", "bmz"):
        ts_str = first_synced.get(client_type)
        if not ts_str:
            continue
        excluded_dates.add(datetime.fromisoformat(ts_str).date())
    return excluded_dates


def _find_prev_row(
    target: UserScore,
    rows_map: dict[tuple, list],
) -> "UserScore | None":
    """Return the prior state of the same fumen+client that target is compared with."""
    if has_bmz_play_state(target.client_type, target.options):
        return baseline_score(target)
    return _find_earlier_row(target, rows_map)


def _find_earlier_row(
    target: UserScore,
    rows_map: dict[tuple, list],
) -> "UserScore | None":
    """Return the stored row immediately before target for the same fumen+client."""
    hash_key = target.fumen_sha256 or target.fumen_md5
    key = (hash_key, target.client_type)
    if not (target.recorded_at or target.synced_at):
        return None
    target_ts = score_event_sort_key(target.recorded_at, target.synced_at, target.options)
    prev = None
    for r in rows_map.get(key, []):
        if r.id == target.id:
            continue
        r_ts = score_event_sort_key(r.recorded_at, r.synced_at, r.options)
        if r_ts < target_ts and (prev is None or r_ts > score_event_sort_key(prev.recorded_at, prev.synced_at, prev.options)):
            prev = r
    return prev


def _is_stat_only(entry: UserScore, prev: "UserScore | None") -> bool:
    """True if only play_count changed — no clear_type/exscore/min_bp/max_combo improvement."""
    return is_play_count_only_update(entry, prev)


def _is_initial_sync_record(entry: UserScore, user: User) -> bool:
    """True if this score was synced during the initial bulk sync window."""
    return is_initial_sync_timestamp(user.first_synced_at, entry.client_type, entry.synced_at)


def _find_course_prev_row(
    target: UserScore,
    rows_map: dict[tuple, list],
) -> "UserScore | None":
    """Return the prior state of the same course (fumen_hash_others) + client."""
    if has_bmz_play_state(target.client_type, target.options):
        return baseline_score(target)
    return _find_earlier_course_row(target, rows_map)


def _find_earlier_course_row(
    target: UserScore,
    rows_map: dict[tuple, list],
) -> "UserScore | None":
    """Return the stored row immediately before target for the same course + client."""
    key = (target.fumen_hash_others, target.client_type)
    if not (target.recorded_at or target.synced_at):
        return None
    target_ts = score_event_sort_key(target.recorded_at, target.synced_at, target.options)
    prev = None
    for r in rows_map.get(key, []):
        if r.id == target.id:
            continue
        r_ts = score_event_sort_key(r.recorded_at, r.synced_at, r.options)
        if r_ts < target_ts and (prev is None or r_ts > score_event_sort_key(prev.recorded_at, prev.synced_at, prev.options)):
            prev = r
    return prev


def _canonical_fumen_key(
    sha256: str | None,
    md5: str | None,
    md5_to_sha256: dict[str, str],
) -> tuple[str | None, str | None]:
    if sha256:
        return (sha256, None)
    if md5 and md5 in md5_to_sha256:
        return (md5_to_sha256[md5], None)
    if md5:
        return (None, md5)
    return (None, None)


def _build_fumen_aggregate(
    rows: list[Any],
    md5_to_sha256: dict[str, str],
    first_synced_at: dict[str, str] | None = None,
) -> dict[tuple[str | None, str | None], dict[str, Any]]:
    aggregated: dict[tuple[str | None, str | None], dict[str, Any]] = {}
    per_fumen_client: dict[tuple[str | None, str | None], dict[str, dict[str, Any]]] = {}
    history_by_key: dict[tuple[str | None, str | None], list[dict[str, Any]]] = {}

    for row in rows:
        key = _canonical_fumen_key(row.fumen_sha256, row.fumen_md5, md5_to_sha256)
        if key == (None, None) or not row.client_type:
            continue
        recorded_at = getattr(row, "recorded_at", None)
        synced_at = getattr(row, "synced_at", None)
        effective_ts = recorded_at or synced_at
        display_recorded_at = recorded_at
        if display_recorded_at is None and not is_initial_sync_timestamp(
            first_synced_at,
            row.client_type,
            synced_at,
        ):
            display_recorded_at = synced_at
        history_by_key.setdefault(key, []).append({
            "clear_type": display_clear_type(row.clear_type, exscore=row.exscore, rate=row.rate),
            "exscore": row.exscore,
            "rate": row.rate,
            "rank": row.rank,
            "min_bp": row.min_bp,
            "client_type": row.client_type,
            "options": row.options,
            "display_recorded_at": display_recorded_at,
            "effective_ts": effective_ts,
        })
        per_client = per_fumen_client.setdefault(key, {})
        entry = per_client.setdefault(
            row.client_type,
            {
                "clear_type": None,
                "exscore": None,
                "rate": None,
                "rank": None,
                "min_bp": None,
                "max_combo": None,
                "options": None,
                "play_count": None,
            },
        )
        clear_type = display_clear_type(row.clear_type, exscore=row.exscore, rate=row.rate)
        if clear_type is not None and (
            entry["clear_type"] is None or clear_type > entry["clear_type"]
        ):
            entry["clear_type"] = clear_type
            entry["options"] = row.options
        if row.exscore is not None and (
            entry["exscore"] is None or row.exscore > entry["exscore"]
        ):
            entry["exscore"] = row.exscore
            entry["rate"] = row.rate
            entry["rank"] = row.rank
        if row.min_bp is not None and (
            entry["min_bp"] is None or row.min_bp < entry["min_bp"]
        ):
            entry["min_bp"] = row.min_bp
        if row.max_combo is not None and (
            entry["max_combo"] is None or row.max_combo > entry["max_combo"]
        ):
            entry["max_combo"] = row.max_combo
        if row.play_count is not None:
            entry["play_count"] = max(entry["play_count"] or 0, row.play_count)

    for key, per_client in per_fumen_client.items():
        best_clear_type = None
        best_exscore = None
        best_rate = None
        best_rank = None
        best_min_bp = None
        best_max_combo = None
        best_client_type = None
        options = None
        play_count = None

        for client_type, entry in per_client.items():
            if entry["clear_type"] is not None and (
                best_clear_type is None or entry["clear_type"] > best_clear_type
            ):
                best_clear_type = entry["clear_type"]
                best_client_type = client_type
                options = entry["options"]
            if entry["exscore"] is not None and (
                best_exscore is None or entry["exscore"] > best_exscore
            ):
                best_exscore = entry["exscore"]
                best_rate = entry["rate"]
                best_rank = entry["rank"]
            if entry["min_bp"] is not None and (
                best_min_bp is None or entry["min_bp"] < best_min_bp
            ):
                best_min_bp = entry["min_bp"]
            if entry["max_combo"] is not None and (
                best_max_combo is None or entry["max_combo"] > best_max_combo
            ):
                best_max_combo = entry["max_combo"]
            play_count = max(play_count or 0, entry["play_count"] or 0)

        source_client, source_client_detail = aggregate_source_client(
            PerClientBest(
                client_type=client_type,
                clear_type=entry["clear_type"],
                exscore=entry["exscore"],
                rate=entry["rate"],
                rank=entry["rank"],
                min_bp=entry["min_bp"],
            )
            for client_type, entry in per_client.items()
        )
        best_state = BestScore(
            sha256=key[0],
            md5=key[1],
            level="",
            clear_type=best_clear_type,
            exscore=best_exscore,
            rate=best_rate,
            rank=best_rank,
            min_bp=best_min_bp,
        )
        history_rows = history_by_key.get(key, [])
        detail_row = resolve_best_state_row(history_rows, best_state)
        recorded_at, sort_recorded_at = (
            (detail_row.get("display_recorded_at"), detail_row.get("effective_ts"))
            if detail_row is not None
            else resolve_best_state_timestamps(history_rows, best_state)
        )
        if detail_row is not None:
            best_client_type = detail_row.get("client_type") or best_client_type
            options = detail_row.get("options")
        aggregated[key] = {
            "current_state": {
                "clear_type": best_clear_type,
                "exscore": best_exscore,
                "rate": best_rate,
                "rank": best_rank,
                "min_bp": best_min_bp,
                "max_combo": best_max_combo,
            },
            "client_type": best_client_type,
            "options": options,
            "play_count": play_count or None,
            "source_client": source_client,
            "source_client_detail": source_client_detail,
            "recorded_at": recorded_at,
            "sort_recorded_at": sort_recorded_at,
        }
    return aggregated


@router.get("/summary")
async def get_play_summary(
    client_type: str | None = Query(None, description="Filter by client: lr2, beatoraja"),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Get a summary of the current user's play statistics.

    Pass client_type=lr2 or client_type=beatoraja to filter by game client.
    Omit client_type to get combined stats across all clients.
    """
    target_user = await _resolve_target_user(user_id, current_user, db)

    base_filter = [UserScore.user_id == target_user.id, eligible_score(UserScore)]
    if client_type:
        base_filter.append(score_client_filter(UserScore.client_type, client_type))

    result = await db.execute(
        select(
            func.count(UserScore.id).label("total_scores"),
            func.sum(UserScore.play_count).label("total_play_count"),
        ).where(*base_filter)
    )
    row = result.one()

    # Use player table totals (exact) when available; fall back to per-song sum.
    # user_player_stats is now append-only, so take the latest row per client_type
    # via DISTINCT ON before summing.
    stats_latest_filter = [UserPlayerStats.user_id == target_user.id]
    if client_type:
        stats_latest_filter.append(UserPlayerStats.client_type == stats_client_type(client_type))
    latest_subq = (
        select(UserPlayerStats)
        .distinct(UserPlayerStats.client_type)
        .where(*stats_latest_filter, not_(lr2_stats_unreliable_sql(UserPlayerStats)))
        .order_by(UserPlayerStats.client_type, UserPlayerStats.synced_at.desc())
    ).subquery()
    pstats_result = await db.execute(
        select(
            func.sum(latest_subq.c.playcount),
            func.sum(latest_subq.c.playtime),
            func.max(latest_subq.c.synced_at),
        )
    )
    pstats = pstats_result.one()

    total_play_count = int(pstats[0] or 0)
    total_playtime = int(pstats[1] or 0)
    last_synced_at = pstats[2]
    has_player_stats = pstats[0] is not None

    lr2_hit_keys = {"perfect", "great", "good", "bad"}
    bea_hit_keys = {"epg", "lpg", "egr", "lgr", "egd", "lgd", "ebd", "lbd"}
    judgments_result = await db.execute(
        select(latest_subq.c.client_type, latest_subq.c.judgments)
    )
    total_notes_hit = 0
    for ct, j in judgments_result.all():
        if not j:
            continue
        keys = lr2_hit_keys if ct == "lr2" else bea_hit_keys
        total_notes_hit += sum(j.get(k, 0) for k in keys)

    rule_counts_result = await db.execute(
        select(UserScore.client_type, func.count(func.distinct(func.coalesce(UserScore.fumen_sha256, UserScore.fumen_md5))))
        .where(UserScore.user_id == target_user.id, score_client_filter(UserScore.client_type, "bmz"), eligible_score(UserScore))
        .group_by(UserScore.client_type)
    )
    bmz_rule_counts = {ct: count for ct, count in rule_counts_result.all()}

    # First sync date per client type — stored on the user object (set on first sync)
    first_synced_by_client = target_user.first_synced_at or {}

    return {
        "total_scores": row.total_scores or 0,
        "total_play_count": total_play_count,
        "total_playtime": total_playtime,
        "total_notes_hit": total_notes_hit,
        "last_synced_at": last_synced_at.isoformat() if last_synced_at else None,
        "first_synced_by_client": first_synced_by_client,
        "bmz_rule_counts": bmz_rule_counts,
        "has_player_stats": has_player_stats,
    }


def _build_activity_subquery(user: User, client_type: str | None = None):
    """Build a subquery over user_scores (fumens + courses) with LAG window
    functions to enable per-item improvement detection.

    Aggregation rules:
    - Courses (fumen_hash_others) are included.
    - LR2 and Beatoraja retain their shared comparison timeline. Each BMZ rule
      compares against the accepted state embedded in its rows, if recorded.
    - First-play numbering and per-day chart counting stay unified across clients.
    - rn_in_day prioritizes actual native improvements, then newest event order,
      so a later import/native tie cannot hide an earlier native improvement.

    Returns a subquery with columns:
        day (DATE), synced_at, client_type,
        clear_type, exscore, min_bp, max_combo (as of the play),
        prev_ct, prev_ex, prev_bp, prev_mc, rn, rn_in_day
    """
    effective_ts = func.coalesce(UserScore.recorded_at, UserScore.synced_at)
    day_col = cast(func.timezone("UTC", effective_ts), Date)
    # Courses identified by fumen_hash_others; fallback to sha256/md5 for fumens
    hash_col = func.coalesce(
        UserScore.fumen_sha256, UserScore.fumen_md5, UserScore.fumen_hash_others
    )
    # Unified window: no client_type — LR2/Beatoraja share the same timeline
    window_spec = dict(
        partition_by=[UserScore.user_id, hash_col],
        order_by=[effective_ts, score_event_order_sql(UserScore.options)],
    )
    lag_window = dict(
        partition_by=[UserScore.user_id, hash_col, case((score_client_filter(UserScore.client_type, "bmz"), UserScore.client_type), else_="legacy")],
        order_by=window_spec["order_by"],
    )

    inner_filters: list = [UserScore.user_id == user.id, _non_no_play_score_filter()]
    if client_type:
        inner_filters.append(score_client_filter(UserScore.client_type, client_type))

    has_play_state = bmz_play_state_sql(UserScore.client_type, UserScore.options)

    def as_of_play(column: Any, field: str) -> Any:
        return bmz_event_metric_sql(UserScore.client_type, UserScore.options, column, field)

    def previous(column: Any, field: str) -> Any:
        return case(
            (has_play_state, bmz_baseline_sql(UserScore.options, field)),
            else_=func.lag(column).over(**lag_window),
        )

    timeline = (
        select(
            day_col.label("day"),
            hash_col.label("hash_key"),
            effective_ts.label("effective_ts"),
            UserScore.synced_at,
            UserScore.client_type,
            UserScore.options,
            as_of_play(UserScore.clear_type, "clear_type").label("clear_type"),
            as_of_play(UserScore.exscore, "exscore").label("exscore"),
            as_of_play(UserScore.min_bp, "min_bp").label("min_bp"),
            as_of_play(UserScore.max_combo, "max_combo").label("max_combo"),
            previous(UserScore.clear_type, "clear_type").label("prev_ct"),
            previous(UserScore.exscore, "exscore").label("prev_ex"),
            previous(UserScore.min_bp, "min_bp").label("prev_bp"),
            previous(UserScore.max_combo, "max_combo").label("prev_mc"),
            func.row_number().over(**window_spec).label("rn"),
        )
        .where(*inner_filters)
    ).subquery()
    native_improvement = and_(
        not_(bmz_imported_event_sql(timeline.c.client_type, timeline.c.options)),
        _improvement_filter(timeline),
    )
    return select(*timeline.c, func.row_number().over(
        partition_by=[timeline.c.hash_key, timeline.c.day],
        order_by=[func.coalesce(native_improvement, False).desc(), timeline.c.effective_ts.desc(), score_event_order_sql(timeline.c.options).desc()],
    ).label("rn_in_day")).subquery()


def _improvement_filter(subq):
    """Return a SQLAlchemy expression that is True when the row improved at least one
    of the four tracked metrics compared with the immediately preceding state.
    First plays (rn == 1) are excluded — they are counted separately as new_plays.
    An embedded BMZ baseline is not a played chart, so it does not change that.
    """
    return and_(
        subq.c.rn > 1,
        or_(
            subq.c.clear_type > func.coalesce(subq.c.prev_ct, 0),
            subq.c.exscore > func.coalesce(subq.c.prev_ex, 0),
            and_(
                subq.c.min_bp.is_not(None),
                or_(subq.c.prev_bp.is_(None), subq.c.min_bp < subq.c.prev_bp),
            ),
            subq.c.max_combo > func.coalesce(subq.c.prev_mc, 0),
        )
    )


def _initial_sync_exclusion_for_subq(user: User, subq) -> list:
    """Like _initial_sync_exclusion_filters but operates on a subquery's columns."""
    conditions = []
    for client_type, ts_str in (user.first_synced_at or {}).items():
        cutoff = initial_sync_cutoff(ts_str)
        if cutoff is not None:
            conditions.append(
                or_(
                    not_(score_client_filter(subq.c.client_type, client_type)),
                    not_(bmz_lr2_import_sql(subq.c.options)) if client_type == "bmz" else False,
                    subq.c.synced_at > cutoff,
                )
            )
    return conditions


async def _get_daily_plays(
    user: User,
    client_type: str | None,
    from_date,
    until_date,
    db: AsyncSession,
) -> dict[str, int]:
    """Return {date_str: total_plays} from UserPlayerStats LAG deltas.

    Uses the playcount column from player_stats to compute how many plays
    occurred between consecutive syncs.  First-sync rows produce delta=0
    automatically because LAG=NULL → COALESCE(lag, playcount) = playcount.
    """
    h = UserPlayerStats
    lag_pc = func.lag(h.playcount).over(
        partition_by=[h.user_id, h.client_type],
        order_by=h.synced_at,
    )
    delta = func.greatest(0, h.playcount - func.coalesce(lag_pc, h.playcount))

    filters: list = [h.user_id == user.id]
    if client_type:
        filters.append(h.client_type == stats_client_type(client_type))

    inner = (
        select(
            cast(func.timezone("UTC", h.synced_at), Date).label("day"),
            delta.label("delta"),
        ).where(*filters, not_(lr2_stats_unreliable_sql(h)))
    ).subquery()

    result = await db.execute(
        select(inner.c.day, func.sum(inner.c.delta).label("plays"))
        .where(inner.c.day >= from_date, inner.c.day < until_date)
        .group_by(inner.c.day)
    )
    return {str(r.day): int(r.plays or 0) for r in result.all()}


async def _get_daily_goals_achieved(
    user: User,
    start: datetime,
    end: datetime,
    db: AsyncSession,
) -> dict[str, int]:
    """Return {date_str: count} of goals achieved per day.

    Groups on `func.date(...)` rather than `cast(..., Date)` — see
    `api/app/routers/goals.py`'s `/achievements` endpoint for why the latter
    silently breaks on this project's SQLite test backend.
    """
    result = await db.execute(
        select(
            func.date(UserGoal.achieved_recorded_at).label("day"),
            func.count().label("cnt"),
        )
        .where(
            UserGoal.user_id == user.id,
            UserGoal.status == "achieved",
            UserGoal.deleted_at.is_(None),
            UserGoal.achieved_recorded_at >= start,
            UserGoal.achieved_recorded_at < end,
        )
        .group_by(func.date(UserGoal.achieved_recorded_at))
    )
    return {str(r.day): int(r.cnt) for r in result.all()}


def _resolve_activity_window(
    days: int | None,
    from_: date_cls | None,
    to: date_cls | None,
) -> tuple[date_cls, date_cls, dict[str, Any]]:
    """Resolve activity window into an inclusive start and exclusive end date."""
    if (from_ is None) != (to is None):
        raise HTTPException(status_code=400, detail="both 'from' and 'to' must be provided")

    if from_ is not None and to is not None:
        if days is not None:
            raise HTTPException(status_code=400, detail="specify either days or from+to")
        if to < from_:
            raise HTTPException(status_code=400, detail="'from' must be <= 'to'")
        if (to - from_).days > _CUSTOM_RANGE_MAX_DAYS:
            raise HTTPException(
                status_code=400,
                detail=f"Date range too large (max {_CUSTOM_RANGE_MAX_DAYS} days)",
            )
        return (
            from_,
            to + timedelta(days=1),
            {"from": from_.isoformat(), "to": to.isoformat()},
        )

    resolved_days = days or 30
    end_date = datetime.now(UTC).date()
    start_date = end_date - timedelta(days=max(resolved_days - 1, 0))
    return (start_date, end_date + timedelta(days=1), {"days": resolved_days})


def _resolve_rating_update_window(
    year: int | None,
    days: int | None,
    target_date: date_cls | None,
    from_: date_cls | None,
    to: date_cls | None,
) -> tuple[date_cls | None, date_cls | None]:
    """Validate rating-update query modes and return explicit range values if used."""
    explicit_range_supplied = from_ is not None or to is not None
    if explicit_range_supplied and (from_ is None or to is None):
        raise HTTPException(status_code=400, detail="both 'from' and 'to' must be provided")

    supplied_modes = sum(
        value is not None
        for value in (
            year,
            days,
            target_date,
            from_ if from_ is not None and to is not None else None,
        )
    )
    if supplied_modes != 1:
        raise HTTPException(status_code=400, detail="Specify exactly one of year, days, date, or from+to")

    if from_ is not None and to is not None:
        if to < from_:
            raise HTTPException(status_code=400, detail="'from' must be <= 'to'")
        if (to - from_).days > _CUSTOM_RANGE_MAX_DAYS:
            raise HTTPException(
                status_code=400,
                detail=f"Date range too large (max {_CUSTOM_RANGE_MAX_DAYS} days)",
            )

    return (from_, to)


async def _get_day_stats(
    user: User,
    client_type: str | None,
    date_str: str,
    db: AsyncSession,
) -> dict:
    """Return {playcount, playtime, notes_hit} deltas for a specific date from PlayerStats.

    Uses LAG window function to compute per-sync deltas.
    First-sync rows produce delta=0 for all metrics:
      playcount: GREATEST(0, pc - COALESCE(lag_pc, pc)) → 0 when LAG=NULL
      playtime:  GREATEST(0, pt - COALESCE(lag_pt, pt)) → 0 when LAG=NULL
      notes_hit: skipped when prev_judgments is None
    """
    target_date = date_cls.fromisoformat(date_str)
    next_date = target_date + timedelta(days=1)

    h = UserPlayerStats
    lag_pc = func.lag(h.playcount).over(
        partition_by=[h.user_id, h.client_type],
        order_by=h.synced_at,
    )
    lag_pt = func.lag(h.playtime).over(
        partition_by=[h.user_id, h.client_type],
        order_by=h.synced_at,
    )
    lag_j = func.lag(h.judgments).over(
        partition_by=[h.user_id, h.client_type],
        order_by=h.synced_at,
    )
    delta_pc = func.greatest(0, h.playcount - func.coalesce(lag_pc, h.playcount))
    delta_pt = func.greatest(0, h.playtime - func.coalesce(lag_pt, h.playtime))

    filters: list = [h.user_id == user.id]
    if client_type:
        filters.append(h.client_type == stats_client_type(client_type))

    inner = select(
        h.client_type.label("client_type"),
        cast(func.timezone("UTC", h.synced_at), Date).label("day"),
        delta_pc.label("delta_pc"),
        delta_pt.label("delta_pt"),
        h.judgments.label("judgments"),
        lag_j.label("prev_judgments"),
    ).where(*filters, not_(lr2_stats_unreliable_sql(h))).subquery()

    result = await db.execute(
        select(inner).where(inner.c.day >= target_date, inner.c.day < next_date)
    )
    rows = result.all()

    total_playcount = sum(int(r.delta_pc or 0) for r in rows)
    total_playtime = sum(int(r.delta_pt or 0) for r in rows)
    total_notes_hit = 0
    for r in rows:
        j = r.judgments or {}
        pj = r.prev_judgments  # None on first sync → skip
        if pj is None:
            continue
        if r.client_type == "lr2":
            keys = ["perfect", "great", "good", "bad"]
        else:  # beatoraja
            keys = ["epg", "lpg", "egr", "lgr", "egd", "lgd", "ebd", "lbd"]
        for k in keys:
            total_notes_hit += max(0, int(j.get(k) or 0) - int(pj.get(k) or 0))

    # Uncertain when any row is a first-sync row (prev_judgments is None = LAG=NULL),
    # because delta_pt/delta_pc for that row is artificially 0 (COALESCE trick),
    # not a real "no change". Distinguish from genuine delta=0 (playtime unchanged).
    has_first_sync_row = any(r.prev_judgments is None for r in rows)
    playcount_uncertain = has_first_sync_row
    playtime_uncertain = has_first_sync_row
    notes_hit_uncertain = has_first_sync_row
    uncertain_reason = "first_sync" if has_first_sync_row else None

    # Detect if this date has only unreliable LR2 rows (corruption from LR2ALT bug).
    # An unreliable date = there exists an unreliable LR2 row for this user on this UTC
    # date AND no reliable LR2 row on this UTC date.
    unreliable_check = await db.execute(
        select(
            func.bool_or(lr2_stats_unreliable_sql(h)).label("has_unreliable"),
            func.bool_or(
                not_(lr2_stats_unreliable_sql(h)) & (h.client_type == "lr2")
            ).label("has_reliable_lr2"),
        ).where(
            h.user_id == user.id,
            h.client_type == "lr2",
            cast(func.timezone("UTC", h.synced_at), Date) == target_date,
        )
    )
    unreliable_row = unreliable_check.one()
    player_stats_unreliable = bool(unreliable_row.has_unreliable) and not bool(
        unreliable_row.has_reliable_lr2
    )

    return {
        "playcount": total_playcount,
        "playcount_uncertain": playcount_uncertain,
        "playcount_uncertain_reason": uncertain_reason,
        "playtime": total_playtime,
        "notes_hit": total_notes_hit,
        "playtime_uncertain": playtime_uncertain,
        "playtime_uncertain_reason": uncertain_reason,
        "notes_hit_uncertain": notes_hit_uncertain,
        "notes_hit_uncertain_reason": uncertain_reason,
        "has_rows": bool(rows),
        "player_stats_unreliable": player_stats_unreliable,
        "player_stats_unreliable_reason": (
            "lr2_player_stats_self_inconsistent" if player_stats_unreliable else None
        ),
    }


@router.get("/heatmap")
@timed_endpoint("api.analysis.heatmap")
async def get_activity_heatmap(
    year: int = Query(default=0, description="Year (0 = current year)"),
    client_type: str | None = Query(None, description="Filter by client: lr2, beatoraja"),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return per-day record-update, new-play, and play counts for the given year.

    updates   = rows where any metric improved vs the previous play (rn > 1).
    new_plays = first-ever plays for a fumen (rn == 1), counted separately from updates.
    plays     = user_scores.play_count LAG delta sum per day (mirrors day_summary logic).
    """
    target_user = await _resolve_target_user(user_id, current_user, db)
    target_year = year if year > 0 else datetime.now(UTC).year
    start = datetime(target_year, 1, 1, tzinfo=UTC)
    end = datetime(target_year + 1, 1, 1, tzinfo=UTC)

    subq = _build_activity_subquery(target_user, client_type)
    is_improvement = _improvement_filter(subq)

    outer_filters = [
        subq.c.day >= start.date(),
        subq.c.day < end.date(),
        not_(bmz_imported_event_sql(subq.c.client_type, subq.c.options)),
    ]
    outer_filters.extend(_initial_sync_exclusion_for_subq(target_user, subq))

    result = await db.execute(
        select(
            subq.c.day,
            func.count().filter(is_improvement & (subq.c.rn_in_day == 1)).label("updates"),
            func.count().filter(subq.c.rn == 1).label("new_plays"),
        )
        .where(*outer_filters)
        .group_by(subq.c.day)
        .order_by(subq.c.day)
    )
    updates_by_day: dict[str, int] = {}
    new_plays_by_day: dict[str, int] = {}
    for r in result.all():
        updates_by_day[str(r.day)] = r.updates
        new_plays_by_day[str(r.day)] = r.new_plays

    plays_by_day = await _get_daily_plays(
        target_user, client_type, start.date(), end.date(), db
    )
    try:
        ranking_cfg = get_ranking_config()
        rating_rows, rating_updates_pending = await _fetch_aggregated_rating_update_rows(
            target_user,
            ranking_cfg.tables,
            start.date(),
            (end - timedelta(days=1)).date(),
            db,
        )
    except RuntimeError:
        rating_rows = []
        rating_updates_pending = False
    rating_map = _rating_count_map(rating_rows)

    # Goal achievement is publicly readable (2026-08-03 policy change — the
    # goals tab is now visible on other players' dashboards, and the calendar
    # dot is how a visitor finds which day to open).
    goals_achieved_by_day = await _get_daily_goals_achieved(target_user, start, end, db)

    all_dates = sorted(
        set(updates_by_day)
        | set(new_plays_by_day)
        | set(plays_by_day)
        | set(rating_map)
        | set(goals_achieved_by_day)
    )
    return {
        "year": target_year,
        "rating_updates_pending": rating_updates_pending,
        "data": [
            {
                "date": d,
                "updates": updates_by_day.get(d, 0),
                "new_plays": new_plays_by_day.get(d, 0),
                "plays": plays_by_day.get(d, 0),
                "rating_updates": rating_map.get(d, 0),
                "goals_achieved": goals_achieved_by_day.get(d, 0),
            }
            for d in all_dates
        ],
    }


@router.get("/activity")
@timed_endpoint("api.analysis.activity")
async def get_activity_bar(
    days: int | None = Query(default=None, ge=7, le=365, description="Number of recent days"),
    from_: date_cls | None = Query(None, alias="from", description="Inclusive start date"),
    to: date_cls | None = Query(None, description="Inclusive end date"),
    client_type: str | None = Query(None, description="Filter by client: lr2, beatoraja"),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return daily record-update, new-play, and play counts for the last N days.

    updates   = rows where any metric improved vs the previous play (rn > 1).
    new_plays = first-ever plays for a fumen (rn == 1), counted separately from updates.
    plays     = user_scores.play_count LAG delta sum per day (mirrors day_summary logic).
    """
    target_user = await _resolve_target_user(user_id, current_user, db)
    from_date, until_date, window_meta = _resolve_activity_window(days, from_, to)

    subq = _build_activity_subquery(target_user, client_type)
    is_improvement = _improvement_filter(subq)

    outer_filters = [
        subq.c.day >= from_date,
        subq.c.day < until_date,
        not_(bmz_imported_event_sql(subq.c.client_type, subq.c.options)),
    ]
    outer_filters.extend(_initial_sync_exclusion_for_subq(target_user, subq))

    result = await db.execute(
        select(
            subq.c.day,
            func.count().filter(is_improvement & (subq.c.rn_in_day == 1)).label("updates"),
            func.count().filter(subq.c.rn == 1).label("new_plays"),
        )
        .where(*outer_filters)
        .group_by(subq.c.day)
        .order_by(subq.c.day)
    )
    updates_by_day: dict[str, int] = {}
    new_plays_by_day: dict[str, int] = {}
    for r in result.all():
        updates_by_day[str(r.day)] = r.updates
        new_plays_by_day[str(r.day)] = r.new_plays

    plays_by_day = await _get_daily_plays(
        target_user, client_type, from_date, until_date, db
    )
    try:
        ranking_cfg = get_ranking_config()
        rating_rows, rating_updates_pending = await _fetch_aggregated_rating_update_rows(
            target_user,
            ranking_cfg.tables,
            from_date,
            until_date - timedelta(days=1),
            db,
        )
    except RuntimeError:
        rating_rows = []
        rating_updates_pending = False
    rating_map = _rating_count_map(rating_rows)

    all_dates = sorted(set(updates_by_day) | set(new_plays_by_day) | set(plays_by_day) | set(rating_map))
    return {
        **window_meta,
        "rating_updates_pending": rating_updates_pending,
        "data": [
            {
                "date": d,
                "updates": updates_by_day.get(d, 0),
                "new_plays": new_plays_by_day.get(d, 0),
                "plays": plays_by_day.get(d, 0),
                "rating_updates": rating_map.get(d, 0),
            }
            for d in all_dates
        ],
    }


async def _read_status_snapshot(
    user_id: uuid.UUID, from_date: date_cls, to_date: date_cls, db: AsyncSession,
) -> tuple[Any, list[dict[str, Any]]]:
    """Read generation state and stored daily rows in ONE statement.

    A single statement sees one snapshot even under READ COMMITTED, so the
    returned publication identity always matches the rows, including while a
    publication commits concurrently, without a second connection or round trip.
    """
    result = await db.execute(
        select(
            UserRankingRecalcState.requested_version,
            UserRankingRecalcState.applied_version,
            UserRankingRecalcState.published_version,
            UserRankingRecalcState.legacy,
            UserRatingUpdateDaily.effective_date,
            UserRatingUpdateDaily.update_count,
        )
        .select_from(UserRankingRecalcState)
        .outerjoin(
            UserRatingUpdateDaily,
            and_(
                UserRatingUpdateDaily.user_id == UserRankingRecalcState.user_id,
                UserRatingUpdateDaily.effective_date >= from_date,
                UserRatingUpdateDaily.effective_date <= to_date,
            ),
        )
        .where(UserRankingRecalcState.user_id == user_id)
        .order_by(UserRatingUpdateDaily.effective_date.asc())
    )
    rows = result.all()
    if not rows:
        return None, []
    first = rows[0]
    state = SimpleNamespace(
        requested_version=first.requested_version, applied_version=first.applied_version,
        published_version=first.published_version, legacy=first.legacy,
    )
    return state, [
        {"date": row.effective_date.isoformat(), "count": int(row.update_count)}
        for row in rows
        if row.effective_date is not None
    ]


@router.get("/rating-update-status")
@timed_endpoint("api.analysis.rating_update_status")
async def get_rating_update_status(
    from_: date_cls = Query(..., alias="from", description="Inclusive start date"),
    to: date_cls = Query(..., description="Inclusive end date"),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return lightweight aggregated rating-update status for polling UIs."""
    if to < from_:
        raise HTTPException(status_code=400, detail="'to' must be on or after 'from'")

    target_user = await _resolve_target_user(user_id, current_user, db)
    try:
        ranking_cfg = get_ranking_config()
    except RuntimeError:
        return {"pending": False, "data": []}

    table_ids = [table.table_id for table in ranking_cfg.tables]
    if not table_ids:
        return {"pending": False, "data": []}
    state, rows = await _read_status_snapshot(target_user.id, from_, to, db)
    if state is None:
        from app.routers.sync import _schedule_ranking_recalculation
        from app.services.recalc_generation import request_if_missing

        dispatch = await request_if_missing(db, target_user.id)
        await db.commit()
        if dispatch:
            _schedule_ranking_recalculation(target_user.id)
        state, rows = await _read_status_snapshot(target_user.id, from_, to, db)
    pending = state is None or (not state.legacy and state.requested_version > state.applied_version)
    return {"pending": pending, "data": rows,
            "generation_identity": state.requested_version if state else None,
            "published_version": state.published_version if state else None}


@router.get("/rating-updates")
@timed_endpoint("api.analysis.rating_updates")
async def get_rating_updates(
    table_slug: str = Query(..., description="Ranking-enabled table slug"),
    year: int | None = Query(None, description="Whole-year heatmap mode"),
    days: int | None = Query(None, ge=1, le=365, description="Recent N days mode"),
    date: date_cls | None = Query(None, description="YYYY-MM-DD detail mode"),
    from_: date_cls | None = Query(None, alias="from", description="Inclusive start date"),
    to: date_cls | None = Query(None, description="Inclusive end date"),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return rating-update counts or date detail rows for one ranking table."""
    from_date, to_date = _resolve_rating_update_window(year, days, date, from_, to)

    target_user = await _resolve_target_user(user_id, current_user, db)

    try:
        config = get_ranking_config()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Ranking config not initialised") from exc

    table_cfg = config.get_table_by_slug(table_slug)
    if table_cfg is None:
        raise HTTPException(status_code=404, detail=f"Table '{table_slug}' not found")

    from app.models.ranking import UserRanking, UserRatingDerivedState
    from app.routers.rankings import (
        _history_build_compatible,
        _published_history_status,
    )
    from app.services.rating_derived_data import _ranking_config_fingerprint
    from app.services.recalc_generation import live_read_snapshot

    target_id = target_user.id
    await _published_history_status(target_id, table_cfg.table_id, config, db)
    async with live_read_snapshot(db, target_id, table_cfg.table_id) as (snapshot, state, user, table):
        generation = state.requested_version if state else None
        revision = table.rating_content_revision if table else None
        excluded_dates = _rating_update_excluded_dates(user)
        ranking = await snapshot.get(UserRanking, (target_id, table_cfg.table_id))
        calculated_at = ranking.calculated_at.isoformat() if ranking and ranking.calculated_at else None
        fingerprint = _ranking_config_fingerprint(config)
        if date is not None:
            cache_key = (str(target_id), table_slug, date, generation, revision, state.published_version if state else None, fingerprint,
                         tuple(sorted(day.isoformat() for day in excluded_dates)))
            cached = _RATING_UPDATES_CACHE.get(cache_key)
            if cached is not None:
                return cached
            payload = await compute_rating_updates(
                user_id=target_id, table_cfg=table_cfg, db=snapshot,
                table_symbol=table.symbol if table and table.symbol else "",
                target_date=date, excluded_dates=excluded_dates,
            )
            response = {"table_slug": table_slug, "calculated_at": calculated_at,
                        "generation_identity": generation, "content_identity": revision, **payload}
        else:
            compatible = await _history_build_compatible(target_id, table_cfg.table_id, config, state, snapshot)
            pending = state is None or not compatible or (
                not state.legacy and state.requested_version > state.applied_version
            )
            derived = await snapshot.get(UserRatingDerivedState, (target_id, table_cfg.table_id))
            publication = state.published_version if state else None
            cache_key = (str(target_id), table_slug, from_date, to_date, publication, pending,
                         compatible, derived.config_fingerprint if derived else None)
            cached = _RATING_UPDATES_CACHE.get(cache_key)
            if cached is not None:
                return cached
            rows = await fetch_user_table_rating_update_daily(
                target_id, table_cfg.table_id, from_date, to_date, snapshot,
            ) if compatible else []
            response = {"table_slug": table_slug, "calculated_at": calculated_at,
                        "dates": rows, "date": None, "count": None, "entries": [],
                        "top_n": table_cfg.top_n, "pending": pending,
                        "generation_identity": state.applied_version if state else None,
                        "published_version": publication}
        _RATING_UPDATES_CACHE[cache_key] = response
        return response


@router.get("/rating-updates/aggregated")
@timed_endpoint("api.analysis.rating_updates_aggregated")
async def get_rating_updates_aggregated(
    year: int | None = Query(None, description="Whole-year heatmap mode"),
    days: int | None = Query(None, ge=1, le=365, description="Recent N days mode"),
    date: date_cls | None = Query(None, description="YYYY-MM-DD detail mode"),
    from_: date_cls | None = Query(None, alias="from", description="Inclusive start date"),
    to: date_cls | None = Query(None, description="Inclusive end date"),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return rating-update counts aggregated across all ranking-enabled tables."""
    from_date, to_date = _resolve_rating_update_window(year, days, date, from_, to)

    target_user = await _resolve_target_user(user_id, current_user, db)

    try:
        config = get_ranking_config()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Ranking config not initialised") from exc

    target_id = target_user.id
    await _published_aggregate_status(target_id, config.tables, db)
    return await _read_published_aggregate(
        target_id, config.tables, config, from_date, to_date, date, db,
    )


@router.get("/rating-breakdown")
@timed_endpoint("api.analysis.rating_breakdown")
async def get_rating_breakdown(
    table_slug: str = Query(..., description="Ranking-enabled table slug"),
    date: str = Query(..., description="YYYY-MM-DD detail mode"),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return EXP/Rating/BMSFORCE breakdown for one date and ranking table."""
    target_user = await _resolve_target_user(user_id, current_user, db)

    try:
        config = get_ranking_config()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="Ranking config not initialised") from exc

    table_cfg = config.get_table_by_slug(table_slug)
    if table_cfg is None:
        raise HTTPException(status_code=404, detail=f"Table '{table_slug}' not found")

    from app.services.rating_derived_data import _ranking_config_fingerprint
    from app.services.recalc_generation import live_read_snapshot

    target_id = target_user.id
    async with live_read_snapshot(db, target_id, table_cfg.table_id) as (snapshot, state, user, table):
        generation = state.requested_version if state else None
        revision = table.rating_content_revision if table else None
        excluded_dates = _rating_update_excluded_dates(user)
        cache_key = (
            str(target_id), table_slug, date,
            tuple(sorted(day.isoformat() for day in excluded_dates)),
            generation, revision, _ranking_config_fingerprint(config),
        )
        cached = _RATING_BREAKDOWN_CACHE.get(cache_key)
        if cached is not None:
            return cached
        response = await compute_rating_breakdown(
            user_id=target_id,
            table_cfg=table_cfg,
            db=snapshot,
            table_symbol=table.symbol if table and table.symbol else "",
            exp_level_step=config.exp_level_step,
            target_date=date_cls.fromisoformat(date),
            excluded_dates=excluded_dates,
        )
        response["generation_identity"] = generation
        response["content_identity"] = revision
        _RATING_BREAKDOWN_CACHE[cache_key] = response
        return response


@router.get("/recent-updates")
@timed_endpoint("api.analysis.recent_updates")
async def get_recent_updates(
    limit: int = Query(default=20, ge=1, le=100),
    client_type: str | None = Query(None, description="Filter by client: lr2, beatoraja"),
    date: str | None = Query(None, description="YYYY-MM-DD — filter by recorded_at date"),
    table_slug: str | None = Query(None, description="Optional ranking table for day summary"),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return recent score entries ordered by effective play time.

    Includes song title/subtitle/artist and difficulty level badges from the user's
    favorite tables.
    Pass date=YYYY-MM-DD to filter by recorded_at date (returns up to 200 entries).
    """
    target_user = await _resolve_target_user(user_id, current_user, db)
    effective_ts = func.coalesce(UserScore.recorded_at, UserScore.synced_at)
    recent_filter = [UserScore.user_id == target_user.id, _non_no_play_score_filter(), eligible_score(UserScore)]
    if client_type:
        recent_filter.append(score_client_filter(UserScore.client_type, client_type))
    recent_filter.extend(_initial_sync_exclusion_filters(target_user))
    if date:
        effective_date = cast(func.timezone("UTC", effective_ts), Date)
        recent_filter.append(effective_date == date_cls.fromisoformat(date))
        effective_limit = 200
    else:
        effective_limit = limit

    result = await db.execute(
        select(UserScore)
        .where(*recent_filter)
        .order_by(effective_ts.desc(), score_event_order_sql(UserScore.options).desc())
        .limit(effective_limit)
    )
    entries = [event_score(row) for row in result.scalars().all()]

    # Collect hashes to look up song metadata (sha256 preferred, md5 as fallback for LR2)
    sha256s = [e.fumen_sha256 for e in entries if e.fumen_sha256]
    md5s = [e.fumen_md5 for e in entries if e.fumen_md5]

    song_map: dict[str, Any] = {}
    md5_song_map: dict[str, Any] = {}
    if sha256s:
        songs_result = await db.execute(
            select(Fumen.sha256, Fumen.title, Fumen.artist).where(
                Fumen.sha256.in_(sha256s)
            )
        )
        for row in songs_result.all():
            song_map[row.sha256] = {
                "title": row.title,
                "artist": row.artist,
            }
    if md5s:
        md5_songs_result = await db.execute(
            select(Fumen.md5, Fumen.title, Fumen.artist).where(
                Fumen.md5.in_(md5s)
            )
        )
        for row in md5_songs_result.all():
            md5_song_map[row.md5] = {
                "title": row.title,
                "artist": row.artist,
            }

    # Build sha256 → [{symbol, level}] map from user's favorite tables.
    sha256_to_levels: dict[str, list[dict[str, str]]] = {}
    sha256_to_levels_seen: dict[str, set] = {}
    if sha256s:
        fav_result = await db.execute(
                select(UserFavoriteDifficultyTable.table_id).where(
                    UserFavoriteDifficultyTable.user_id == target_user.id
                )
        )
        fav_table_ids = [r[0] for r in fav_result.all()]
        if fav_table_ids:
            tables_result = await db.execute(
                select(DifficultyTable.id, DifficultyTable.symbol).where(
                    DifficultyTable.id.in_(fav_table_ids)
                )
            )
            table_symbols: dict[str, str] = {str(row.id): row.symbol or "" for row in tables_result.all()}

            fumens_result = await db.execute(
                select(Fumen.sha256, FumenTableEntry.table_id, FumenTableEntry.level)
                .join(FumenTableEntry, FumenTableEntry.fumen_id == Fumen.fumen_id)
                .where(
                    Fumen.sha256.in_(sha256s),
                    FumenTableEntry.table_id.in_(fav_table_ids),
                )
            )
            for fumen_row in fumens_result.all():
                s256 = fumen_row.sha256
                tid_str = str(fumen_row.table_id)
                symbol = table_symbols.get(tid_str, "")
                level = str(fumen_row.level)
                key = (symbol, level)
                if key not in sha256_to_levels_seen.setdefault(s256, set()):
                    sha256_to_levels_seen[s256].add(key)
                    sha256_to_levels.setdefault(s256, []).append({"symbol": symbol, "level": level})

    # ── Day-specific summary (only when date filter is active) ───────────────
    stat_only_ids: set[str] = set()
    day_summary_out: dict | None = None
    rating_update_tables_out: list[dict[str, Any]] | None = None

    if date:
        # Dedup entries by hash key (unified basis: client_type ignored).
        # entries is already sorted by effective_ts desc → first occurrence = latest record.
        seen_hashes: set[str] = set()
        deduped_entries: list[UserScore] = []
        for e in entries:
            hash_key = e.fumen_sha256 or e.fumen_md5 or e.fumen_hash_others
            if hash_key and hash_key not in seen_hashes:
                seen_hashes.add(hash_key)
                deduped_entries.append(e)

        fumen_entries = [e for e in deduped_entries if e.fumen_hash_others is None]
        sha256s_h = [e.fumen_sha256 for e in fumen_entries if e.fumen_sha256]
        md5s_h = [
            e.fumen_md5
            for e in fumen_entries
            if e.fumen_md5 and not e.fumen_sha256
        ]

        # Batch-fetch history for all affected fumens (same pattern as get_score_updates)
        history_map: dict[tuple, list] = {}
        if sha256s_h or md5s_h:
            prev_conds = []
            if sha256s_h:
                prev_conds.append(UserScore.fumen_sha256.in_(sha256s_h))
            if md5s_h:
                prev_conds.append(
                    (UserScore.fumen_md5.in_(md5s_h)) & UserScore.fumen_sha256.is_(None)
                )
            combined_cond = prev_conds[0]
            for c in prev_conds[1:]:
                combined_cond = combined_cond | c
            hist_result = await db.execute(
                select(UserScore)
                .where(
                    UserScore.user_id == target_user.id,
                    eligible_score(UserScore),
                    UserScore.fumen_hash_others.is_(None),
                    _non_no_play_score_filter(),
                    combined_cond,
                )
                .order_by(effective_ts.asc())
            )
            for r in hist_result.scalars().all():
                k = (r.fumen_sha256 or r.fumen_md5, r.client_type)
                history_map.setdefault(k, []).append(r)

        # Per-entry previous row mapping
        entry_prev: dict[str, UserScore | None] = {
            str(e.id): _find_prev_row(e, history_map) for e in fumen_entries
        }

        # stat_only: play_count-only increase, no real performance improvement
        stat_only_ids = {
            str(e.id)
            for e in fumen_entries
            if _is_stat_only(e, entry_prev.get(str(e.id)))
        }

        day_stats = await _get_day_stats(target_user, client_type, date, db)
        is_player_stats_unreliable = day_stats.get("player_stats_unreliable", False)

        # Score records exist but no PlayerStats rows → date predates PlayerStats
        # tracking (e.g. Beatoraja recorded_at before first sync) → uncertain.
        no_stats_but_has_records = not day_stats["has_rows"] and len(entries) > 0

        # play_count: use PlayerStats LAG delta (same source as heatmap/activity).
        # None when PlayerStats has no rows for this date (predates tracking).
        if no_stats_but_has_records:
            total_play_count_out: int | None = None
        else:
            total_play_count_out = day_stats["playcount"] if day_stats["has_rows"] else None

        # Compute total_updates using the same _build_activity_subquery logic as the
        # heatmap/activity endpoints — this is the single authoritative source so that
        # all frontend widgets (calendar, bar chart, stat card) always show the same number.
        subq_day = _build_activity_subquery(target_user, client_type)
        is_imp_day = _improvement_filter(subq_day)
        target_date_obj = date_cls.fromisoformat(date)
        excl_day = _initial_sync_exclusion_for_subq(target_user, subq_day)
        counts_res = await db.execute(
            select(
                func.count().filter(is_imp_day & (subq_day.c.rn_in_day == 1)).label("updates"),
                func.count().filter(subq_day.c.rn == 1).label("new_plays"),
            )
            .where(
                subq_day.c.day == target_date_obj,
                not_(bmz_imported_event_sql(subq_day.c.client_type, subq_day.c.options)),
                *excl_day,
            )
        )
        counts_row = counts_res.one()
        total_updates_authoritative: int = counts_row.updates or 0
        total_new_plays_authoritative: int = counts_row.new_plays or 0

        day_summary_out = {
            "total_updates": total_updates_authoritative,
            "new_plays": total_new_plays_authoritative,
            "total_play_count": None if is_player_stats_unreliable else total_play_count_out,
            "play_count_uncertain": (
                False if is_player_stats_unreliable
                else (day_stats["playcount_uncertain"] or no_stats_but_has_records)
            ),
            "play_count_uncertain_reason": (
                None if is_player_stats_unreliable
                else (
                    day_stats.get("playcount_uncertain_reason")
                    or ("unsynced_date" if no_stats_but_has_records else None)
                )
            ),
            "stat_only_count": len(stat_only_ids),
            "total_playtime": None if is_player_stats_unreliable else day_stats["playtime"],
            "total_notes_hit": None if is_player_stats_unreliable else day_stats["notes_hit"],
            "playtime_uncertain": (
                False if is_player_stats_unreliable
                else (day_stats["playtime_uncertain"] or no_stats_but_has_records)
            ),
            "playtime_uncertain_reason": (
                None if is_player_stats_unreliable
                else (
                    day_stats.get("playtime_uncertain_reason")
                    or ("unsynced_date" if no_stats_but_has_records else None)
                )
            ),
            "notes_hit_uncertain": (
                False if is_player_stats_unreliable
                else (day_stats["notes_hit_uncertain"] or no_stats_but_has_records)
            ),
            "notes_hit_uncertain_reason": (
                None if is_player_stats_unreliable
                else (
                    day_stats.get("notes_hit_uncertain_reason")
                    or ("unsynced_date" if no_stats_but_has_records else None)
                )
            ),
            "player_stats_unreliable": is_player_stats_unreliable,
            "player_stats_unreliable_reason": day_stats.get("player_stats_unreliable_reason"),
            "rating_updates": 0,
        }
        try:
            ranking_cfg = get_ranking_config()
        except RuntimeError:
            ranking_cfg = None
        rating_updates_pending = False
        if ranking_cfg is not None:
            target_id = target_user.id
            await _published_aggregate_status(target_id, ranking_cfg.tables, db)
            rating_summary = await _read_published_aggregate(
                target_id, ranking_cfg.tables, ranking_cfg, target_date_obj, target_date_obj, target_date_obj, db,
            )
            rating_updates_pending = rating_summary["pending"]
            day_summary_out["rating_updates"] = rating_summary["count"]
            rating_update_tables_out = rating_summary["tables"]
        day_summary_out["rating_updates_pending"] = rating_updates_pending

    return {
        "updates": [
            {
                "id": str(e.id),
                "fumen_id": str(e.fumen_id) if e.fumen_id else None,
                "fumen_sha256": e.fumen_sha256,
                "fumen_md5": e.fumen_md5,
                "fumen_hash_others": e.fumen_hash_others,
                "client_type": e.client_type,
                "clear_type": display_clear_type(e.clear_type, exscore=e.exscore, rate=e.rate),
                "rate": e.rate,
                "rank": e.rank,
                "min_bp": e.min_bp,
                "recorded_at": e.recorded_at.isoformat() if e.recorded_at else None,
                "synced_at": e.synced_at.isoformat() if e.synced_at else None,
                "title": (
                    song_map.get(e.fumen_sha256 or "", {}).get("title")
                    or md5_song_map.get(e.fumen_md5 or "", {}).get("title")
                    or None
                ),
                "artist": (
                    song_map.get(e.fumen_sha256 or "", {}).get("artist")
                    or md5_song_map.get(e.fumen_md5 or "", {}).get("artist")
                    or None
                ),
                "difficulty_levels": sha256_to_levels.get(e.fumen_sha256 or "", []) if e.fumen_sha256 else [],
                "play_count": e.play_count,
                "is_stat_only": str(e.id) in stat_only_ids,
                "is_initial_sync": _is_initial_sync_record(e, target_user),
                "prev_play_count": (
                    (entry_prev.get(str(e.id)).play_count if entry_prev.get(str(e.id)) else None)
                    if date else None
                ),
            }
            for e in entries
        ],
        "day_summary": day_summary_out,
        "rating_update_tables": rating_update_tables_out,
    }


def _course_event_clear_type(model: Any) -> Any:
    """Use actual modern BMZ clear evidence while preserving legacy row semantics."""
    native_clear = model.options["bmz_native_best"]["clear_type"].as_integer()
    has_native_evidence = or_(
        model.options["bmz_event_order"].as_integer().is_not(None),
        native_clear.is_not(None),
    )
    return case(
        (and_(score_client_filter(model.client_type, "bmz"), has_native_evidence), native_clear),
        else_=model.clear_type,
    )


@router.get("/course-activity")
async def get_course_activity(
    year: int | None = Query(None, description="Year filter (mutually exclusive with days)"),
    days: int | None = Query(None, ge=1, le=730, description="Recent N days (mutually exclusive with year)"),
    client_type: str | None = Query(None, description="Filter by client: lr2, beatoraja"),
    date: str | None = Query(None, description="YYYY-MM-DD — filter by a specific date"),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Return course clearing events for visualization overlays.

    Uses user_scores WHERE fumen_hash_others IS NOT NULL (course records merged in Phase 5).
    Provide year= for the whole year, days= for recent N days, or date=YYYY-MM-DD for a specific day.
    """
    target_user = await _resolve_target_user(user_id, current_user, db)
    effective_ts = func.coalesce(UserScore.recorded_at, UserScore.synced_at)
    event_clear_type = _course_event_clear_type(UserScore)

    # First native clear is independent of the cumulative lamp state.
    # Keep prior native clears in the check even when hidden by first-sync policy.
    earlier = aliased(UserScore)
    earlier_effective_ts = func.coalesce(earlier.recorded_at, earlier.synced_at)
    earlier_clear_exists = (
        select(earlier.id)
        .where(
            earlier.user_id == target_user.id,
            earlier.fumen_hash_others == UserScore.fumen_hash_others,
            earlier.client_type == UserScore.client_type,
            _course_event_clear_type(earlier) >= 3,
            eligible_score(earlier),
            or_(earlier_effective_ts < effective_ts, and_(earlier_effective_ts == effective_ts, score_event_order_sql(earlier.options) < score_event_order_sql(UserScore.options))),
        )
        .correlate(UserScore)
        .exists()
    )

    filters = [
        UserScore.user_id == target_user.id,
        UserScore.fumen_hash_others.is_not(None),
        event_clear_type >= 3,  # exclude NO PLAY / FAILED / ASSIST EASY
        eligible_score(UserScore),
        ~earlier_clear_exists,      # only the first clear (not re-clears or record updates)
    ]

    if date:
        effective_date = cast(effective_ts, Date)
        filters.append(effective_date == date_cls.fromisoformat(date))
    elif year:
        start = datetime(year, 1, 1, tzinfo=UTC)
        end = datetime(year + 1, 1, 1, tzinfo=UTC)
        filters.append(effective_ts >= start)
        filters.append(effective_ts < end)
    elif days:
        since = datetime.now(UTC) - timedelta(days=days)
        filters.append(effective_ts >= since)

    if client_type:
        filters.append(score_client_filter(UserScore.client_type, client_type))
    filters.extend(_initial_sync_exclusion_filters(target_user))

    result = await db.execute(
        select(UserScore, event_clear_type.label("event_clear_type"))
        .where(*filters)
        .order_by(effective_ts.asc(), score_event_order_sql(UserScore.options).asc())
    )
    rows = result.all()

    # Build course lookup indexes from active courses for hash matching.
    # LR2:       fumen_hash_others endswith concat(md5_list)
    # Beatoraja: fumen_hash_others == concat(sha256_list)  (only when sha256_list has no nulls)
    courses_result = await db.execute(
        select(Course).where(Course.is_active.is_(True))
    )
    all_courses = courses_result.scalars().all()

    # md5_concat → course (for LR2 suffix matching)
    lr2_course_index: dict[str, Course] = {}
    # sha256_concat → course (for Beatoraja exact matching)
    bea_course_index: dict[str, Course] = {}
    for c in all_courses:
        md5_list: list = c.md5_list or []
        if md5_list:
            joined_md5 = "".join(m for m in md5_list if m)
            if joined_md5:
                lr2_course_index[joined_md5] = c
        sha256_list: list = c.sha256_list or []
        # Only index when sha256_list is complete (no nulls) and matches md5_list length
        if sha256_list and None not in sha256_list and len(sha256_list) == len(md5_list):
            joined_sha256 = "".join(sha256_list)
            if joined_sha256:
                bea_course_index[joined_sha256] = c

    def _match_course(hash_val: str, client: str) -> Course | None:
        if not hash_val:
            return None
        if client == "lr2":
            for joined_md5, course in lr2_course_index.items():
                if hash_val.endswith(joined_md5):
                    return course
        elif judgment_family(client) == "beatoraja":
            return bea_course_index.get(hash_val)
        return None

    out = []
    for e, actual_clear_type in rows:
        ts = e.recorded_at or e.synced_at
        if ts is None:
            continue
        course = _match_course(e.fumen_hash_others or "", e.client_type or "")
        if course is None:
            continue
        out.append({
            "date": ts.strftime("%Y-%m-%d"),
            "course_hash": e.fumen_hash_others,
            "clear_type": display_clear_type(actual_clear_type, exscore=e.exscore, rate=e.rate),
            "client_type": e.client_type,
            "course_name": course.name,
            "dan_title": course.dan_title,
            "song_count": len(course.md5_list),
        })
    return out


@router.get("/grade-distribution")
async def get_grade_distribution(
    client_type: str | None = Query(None),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Get grade/clear type distribution for chart rendering.

    Uses best clear_type per unique fumen (sha256 or md5) to avoid counting
    multiple history rows for the same chart.
    """
    target_user = await _resolve_target_user(user_id, current_user, db)
    filters = [
        UserScore.user_id == target_user.id,
        UserScore.fumen_hash_others.is_(None),  # exclude course records
        or_(UserScore.fumen_sha256.is_not(None), UserScore.fumen_md5.is_not(None)),
        eligible_score(UserScore),
    ]
    if client_type:
        filters.append(score_client_filter(UserScore.client_type, client_type))

    result = await db.execute(
        select(
            func.coalesce(UserScore.fumen_sha256, UserScore.fumen_md5).label("fumen_key"),
            UserScore.clear_type,
            UserScore.exscore,
            UserScore.rate,
        ).where(*filters)
    )
    best_by_fumen: dict[str, int | None] = {}
    for row in result.mappings().all():
        clear_type = display_clear_type(row["clear_type"], exscore=row["exscore"], rate=row["rate"])
        key = row["fumen_key"]
        if key is None:
            continue
        current = best_by_fumen.get(key)
        if clear_type is None and key not in best_by_fumen:
            best_by_fumen[key] = None
        elif clear_type is not None and (current is None or clear_type > current):
            best_by_fumen[key] = clear_type

    counts: dict[int | None, int] = {}
    for clear_type in best_by_fumen.values():
        counts[clear_type] = counts.get(clear_type, 0) + 1

    distribution = [
        {"clear_type": clear_type, "count": count}
        for clear_type, count in sorted(counts.items(), key=lambda item: -1 if item[0] is None else item[0])
    ]

    return {"distribution": distribution}


@router.get("/score-trend")
async def get_score_trend(
    fumen_sha256: str = Query(..., description="SHA256 of the fumen"),
    client_type: str | None = Query(None),
    limit: int = Query(30, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Get score trend for a specific fumen over time using user_scores history rows."""
    effective_ts = func.coalesce(UserScore.recorded_at, UserScore.synced_at)
    query = (
        select(UserScore)
        .where(
            UserScore.user_id == current_user.id,
            UserScore.fumen_sha256 == fumen_sha256,
            eligible_score(UserScore),
        )
        .order_by(effective_ts.desc())
        .limit(limit)
    )
    if client_type:
        query = query.where(score_client_filter(UserScore.client_type, client_type))

    result = await db.execute(query)
    histories = [event_score(row) for row in result.scalars().all()]

    trend = [
        {
            "recorded_at": h.recorded_at.isoformat() if h.recorded_at else None,
            "synced_at": h.synced_at.isoformat() if h.synced_at else None,
            "rate": h.rate,
            "rank": h.rank,
            "clear_type": display_clear_type(h.clear_type, exscore=h.exscore, rate=h.rate),
            "min_bp": h.min_bp,
        }
        for h in reversed(histories)
    ]

    return {"fumen_sha256": fumen_sha256, "trend": trend}


@router.get("/notes-activity")
async def get_notes_activity(
    days: int = Query(default=90, ge=7, le=730, description="Number of recent days"),
    date: str | None = Query(None, description="YYYY-MM-DD — return data for a single day only"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[dict[str, Any]]:
    """Return per-day delta of play count from player_stats history.

    Uses LAG window function to compute sync-to-sync deltas per client_type,
    then aggregates across clients per day.

    Pass date=YYYY-MM-DD to return data for a specific sync day instead of recent N days.
    Response: [{"date": "YYYY-MM-DD", "plays": int}, ...]
    """
    h = UserPlayerStats
    lag_plays = func.lag(h.playcount).over(
        partition_by=[h.user_id, h.client_type],
        order_by=h.synced_at,
    )
    delta_plays = func.greatest(
        0, h.playcount - func.coalesce(lag_plays, h.playcount)
    )

    now = datetime.now(UTC).date()
    since = now - timedelta(days=days)

    subq = (
        select(
            cast(func.timezone("UTC", h.synced_at), Date).label("sync_date"),
            delta_plays.label("delta_plays"),
        )
        .where(
            h.user_id == current_user.id,
        )
        .subquery()
    )

    if date:
        date_filter = subq.c.sync_date == date_cls.fromisoformat(date)
    else:
        date_filter = subq.c.sync_date >= since

    result = await db.execute(
        select(
            subq.c.sync_date,
            func.sum(subq.c.delta_plays).label("plays"),
        )
        .where(date_filter)
        .group_by(subq.c.sync_date)
        .order_by(subq.c.sync_date)
    )
    return [
        {"date": str(row.sync_date), "plays": int(row.plays or 0)}
        for row in result.all()
    ]


@router.get("/table/{table_id}/clear-distribution")
async def get_table_clear_distribution(
    table_id: uuid.UUID,
    client_type: str | None = Query(None, description="Filter by client: lr2, beatoraja"),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    as_of: date_cls | None = Query(None, description="YYYY-MM-DD snapshot date"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """
    Get per-level clear type distribution and per-song scores for a difficulty table.

    Returns:
        levels: per-level histogram data (clear_type → count)
        songs: per-song score data (title, level, clear_type, score_rate, min_bp)
        level_order: ordered list of level names from the table header
        snapshot_mode: "historical" when as_of is set, "current" otherwise
        snapshot_date: ISO date string if as_of is set, else None
        is_current_snapshot: True when no as_of filter is applied
    """
    target_user = await _resolve_target_user(user_id, current_user, db)

    table_result = await db.execute(
        select(DifficultyTable).where(DifficultyTable.id == table_id)
    )
    table = table_result.scalar_one_or_none()
    if table is None:
        raise HTTPException(status_code=404, detail="Table not found")

    source_level_order = _normalize_level_order(table.level_order)
    regular_level_order, non_regular_level_order = _split_table_level_order(
        table.level_order,
        table.display_level_order,
        table.non_regular_level_order,
    )
    level_order: list[str] = [*regular_level_order, *non_regular_level_order]
    table_id_str = str(table_id)

    # Get fumens for this table via normalized table entries.
    fumen_result = await db.execute(
        select(Fumen, FumenTableEntry.level)
        .join(FumenTableEntry, FumenTableEntry.fumen_id == Fumen.fumen_id)
        .where(FumenTableEntry.table_id == table_id)
    )
    fumen_rows = fumen_result.all()
    fumens = [row[0] for row in fumen_rows]

    if not fumens:
        return {
            "table_id": table_id_str,
            "table_name": table.name,
            "table_symbol": table.symbol or "",
            "client_type": client_type,
            "levels": [],
            "songs": [],
            "level_order": level_order,
            "source_level_order": source_level_order,
            "display_level_order": _normalize_level_order(table.display_level_order),
            "regular_level_order": regular_level_order,
            "non_regular_level_order": non_regular_level_order,
            "snapshot_date": as_of.isoformat() if as_of else None,
            "snapshot_mode": "historical" if as_of else "current",
            "is_current_snapshot": as_of is None,
        }

    # Build song list from fumens with their levels
    sha256_list, md5_list = [], []
    songs_data: list[dict[str, Any]] = []
    for f, fumen_level in fumen_rows:
        level = str(fumen_level or "").strip()
        songs_data.append({
            "fumen_id": str(f.fumen_id),
            "sha256": f.sha256 or "",
            "md5": f.md5 or "",
            "title": f.title or "",
            "artist": f.artist or "",
            "level": level,
        })
        if f.sha256:
            sha256_list.append(f.sha256)
        if f.md5:
            md5_list.append(f.md5)

    # Build OR filter across both hash types
    hash_filter = []
    if sha256_list:
        hash_filter.append(UserScore.fumen_sha256.in_(sha256_list))
    if md5_list:
        hash_filter.append(UserScore.fumen_md5.in_(md5_list))

    if not hash_filter:
        return {
            "table_id": table_id_str,
            "table_name": table.name,
            "table_symbol": table.symbol or "",
            "client_type": client_type,
            "levels": [],
            "songs": [],
            "level_order": level_order,
            "source_level_order": source_level_order,
            "display_level_order": _normalize_level_order(table.display_level_order),
            "regular_level_order": regular_level_order,
            "non_regular_level_order": non_regular_level_order,
            "snapshot_date": as_of.isoformat() if as_of else None,
            "snapshot_mode": "historical" if as_of else "current",
            "is_current_snapshot": as_of is None,
        }

    score_filter = [
        UserScore.user_id == target_user.id,
        or_(*hash_filter),
        UserScore.fumen_hash_others.is_(None),  # exclude course records
        eligible_score(UserScore),
    ]
    if client_type:
        score_filter.append(score_client_filter(UserScore.client_type, client_type))

    if as_of is not None:
        effective_ts = func.coalesce(UserScore.recorded_at, UserScore.synced_at)
        effective_date = cast(effective_ts, Date)
        score_filter.append(effective_date <= as_of)

    scores_result = await db.execute(
        select(
            UserScore.fumen_sha256,
            UserScore.fumen_md5,
            UserScore.client_type,
            UserScore.options,
            UserScore.clear_type,
            UserScore.exscore,
            UserScore.rate,
            UserScore.rank,
            UserScore.min_bp,
            UserScore.max_combo,
            UserScore.play_count,
            UserScore.options,
            UserScore.recorded_at,
            UserScore.synced_at,
        ).where(*score_filter)
    )
    score_rows = scores_result.all()
    if as_of is not None:
        # A lamp learned after the snapshot date must not appear in it.
        score_rows = [state_before(row, end_of_day(as_of)) for row in score_rows]

    md5_to_sha256 = {
        fumen["md5"]: fumen["sha256"]
        for fumen in songs_data
        if fumen["md5"] and fumen["sha256"]
    }
    aggregate_map = _build_fumen_aggregate(
        list(score_rows),
        md5_to_sha256,
        getattr(target_user, "first_synced_at", None),
    )

    # Build song list and level histogram simultaneously
    songs_out: list[dict[str, Any]] = []
    level_counts: dict[str, dict[int, int]] = {}

    for s in songs_data:
        sha256 = s["sha256"]
        md5 = s["md5"]
        level = s["level"]
        score_data = aggregate_map.get(_canonical_fumen_key(sha256 or None, md5 or None, md5_to_sha256))
        clear_type: int = (
            score_data["current_state"]["clear_type"]
            if score_data and score_data["current_state"]["clear_type"] is not None
            else 0
        )

        if level not in level_counts:
            level_counts[level] = {}
        level_counts[level][clear_type] = level_counts[level].get(clear_type, 0) + 1

        ex_score = score_data["current_state"]["exscore"] if score_data else None
        play_count = score_data["play_count"] if score_data else None

        songs_out.append({
            "fumen_id": s["fumen_id"],
            "sha256": sha256,
            "title": s["title"],
            "artist": s["artist"],
            "level": level,
            "clear_type": clear_type,
            "rate": score_data["current_state"]["rate"] if score_data else None,
            "rank": score_data["current_state"]["rank"] if score_data else None,
            "min_bp": score_data["current_state"]["min_bp"] if score_data else None,
            "client_type": score_data["client_type"] if score_data else None,
            "source_client": score_data["source_client"] if score_data else None,
            "source_client_detail": score_data["source_client_detail"] if score_data else None,
            "ex_score": ex_score,
            "play_count": play_count,
            "options": score_data["options"] if score_data else None,
            "recorded_at": score_data["recorded_at"].isoformat() if score_data and score_data["recorded_at"] else None,
            "sort_recorded_at": score_data["sort_recorded_at"].isoformat() if score_data and score_data["sort_recorded_at"] else None,
        })

    # Sort levels by admin display order, then unknowns, then non-regular levels.
    if source_level_order:
        ordered_regular = [lv for lv in regular_level_order if lv in level_counts]
        ordered_non_regular = [lv for lv in non_regular_level_order if lv in level_counts]
        known = set(ordered_regular) | set(ordered_non_regular)
        sorted_levels = ordered_regular
        sorted_levels += sorted(lv for lv in level_counts if lv not in known)
        sorted_levels += ordered_non_regular
    else:
        sorted_levels = sorted(level_counts.keys())

    levels_out = [
        {"level": lv, "counts": {str(k): v for k, v in level_counts[lv].items()}}
        for lv in sorted_levels
    ]

    return {
        "table_id": table_id_str,
        "table_name": table.name,
        "table_symbol": table.symbol or "",
        "client_type": client_type,
        "levels": levels_out,
        "songs": songs_out,
        "level_order": level_order,
        "source_level_order": source_level_order,
        "display_level_order": _normalize_level_order(table.display_level_order),
        "regular_level_order": regular_level_order,
        "non_regular_level_order": non_regular_level_order,
        "snapshot_date": as_of.isoformat() if as_of else None,
        "snapshot_mode": "historical" if as_of else "current",
        "is_current_snapshot": as_of is None,
    }


# ── Shared helper: build course lookup indexes from active courses ─────────────

async def _build_course_indexes(db: AsyncSession) -> tuple[dict, dict, list]:
    """Build md5-concat and sha256-concat lookup indexes for course matching."""
    from app.models.course import Course
    courses_result = await db.execute(select(Course).where(Course.is_active.is_(True)))
    all_courses = courses_result.scalars().all()
    lr2_index: dict[str, Any] = {}
    bea_index: dict[str, Any] = {}
    for c in all_courses:
        md5_list: list = c.md5_list or []
        if md5_list:
            joined = "".join(m for m in md5_list if m)
            if joined:
                lr2_index[joined] = c
        sha256_list: list = c.sha256_list or []
        if sha256_list and None not in sha256_list and len(sha256_list) == len(md5_list):
            joined = "".join(sha256_list)
            if joined:
                bea_index[joined] = c
    return lr2_index, bea_index, all_courses


def _match_course_from_indexes(hash_val: str, client: str, lr2_idx: dict, bea_idx: dict) -> Any:
    if not hash_val:
        return None
    if client == "lr2":
        for joined_md5, course in lr2_idx.items():
            if hash_val.endswith(joined_md5):
                return course
    elif judgment_family(client) == "beatoraja":
        return bea_idx.get(hash_val)
    return None


@router.get("/score-updates")
async def get_score_updates(
    client_type: str | None = Query(None, description="Filter by client: lr2, beatoraja"),
    date: str | None = Query(None, description="YYYY-MM-DD — filter by effective date"),
    limit: int = Query(50, ge=1, le=200),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return per-field best score updates for visualization.

    Returns structured lists:
    - course_updates: course record bests
    - clear_type_updates: fumen clear_type improvements
    - exscore_updates: fumen exscore improvements
    - other_updates: max_combo / min_bp / play_count improvements

    For each update, the 'previous best' is determined by finding the most
    recent prior row for the same (fumen, client_type) with a lower/worse value.
    """
    target_user = await _resolve_target_user(user_id, current_user, db)
    effective_ts = func.coalesce(UserScore.recorded_at, UserScore.synced_at)
    hash_expr = func.coalesce(
        UserScore.fumen_sha256, UserScore.fumen_md5, UserScore.fumen_hash_others
    )

    # ── 1. Fetch most-recent row per (hash, client_type) ─────────────────────
    # Use ROW_NUMBER() to pick the latest row per (fumen_hash, client_type) group.
    base_filters = [UserScore.user_id == target_user.id, _non_no_play_score_filter(), eligible_score(UserScore)]
    if client_type:
        base_filters.append(score_client_filter(UserScore.client_type, client_type))
    base_filters.extend(_initial_sync_exclusion_filters(target_user))
    if date:
        effective_date = cast(func.timezone("UTC", effective_ts), Date)
        base_filters.append(effective_date == date_cls.fromisoformat(date))

    inner = (
        select(
            UserScore.id.label("score_id"),
            func.row_number().over(
                partition_by=[hash_expr, UserScore.client_type],
                order_by=effective_ts.desc(),
            ).label("rn"),
            effective_ts.label("ets"),
        )
        .where(*base_filters)
        .subquery("inner_ranked")
    )
    # date 지정 시: 해당 날짜의 모든 행을 반환 (상한 없음).
    # date 미지정 시: 최신 N개만 반환 (recent-updates 위젯용 페이지네이션).
    q = (
        select(inner.c.score_id)
        .where(inner.c.rn == 1)
        .order_by(inner.c.ets.desc())
    )
    if not date:
        q = q.limit(limit)
    latest_ids_result = await db.execute(q)
    best_ids = [row.score_id for row in latest_ids_result]

    if not best_ids:
        return {"clear_type_updates": [], "exscore_updates": [], "max_combo_updates": [], "min_bp_updates": [], "play_count_updates": []}

    best_result = await db.execute(
        select(UserScore)
        .where(UserScore.id.in_(best_ids))
        .order_by(effective_ts.desc())
    )
    best_rows = best_result.scalars().all()
    # BMZ days can contain several segments. Retain an earlier real
    # improvement when a later segment only ties a best accepted in between.
    bmz_days = []
    for row in best_rows:
        if not row.client_type or not row.client_type.startswith("bmz_"):
            continue
        timestamp = row.recorded_at or row.synced_at
        if timestamp is None:
            continue
        start = timestamp.replace(hour=0, minute=0, second=0, microsecond=0)
        identity = UserScore.fumen_hash_others == row.fumen_hash_others if row.fumen_hash_others else (
            UserScore.fumen_sha256 == row.fumen_sha256 if row.fumen_sha256 else UserScore.fumen_md5 == row.fumen_md5
        )
        bmz_days.append(and_(UserScore.client_type == row.client_type, identity, effective_ts >= start, effective_ts < start + timedelta(days=1)))
    if bmz_days:
        segment_rows = await db.execute(select(UserScore).where(
            UserScore.user_id == target_user.id, eligible_score(UserScore),
            _non_no_play_score_filter(), or_(*bmz_days),
        ))
        by_id = {row.id: row for row in best_rows}
        by_id.update({row.id: row for row in segment_rows.scalars().all()})
        best_rows = sorted(by_id.values(), key=lambda row: score_event_sort_key(row.recorded_at, row.synced_at, row.options), reverse=True)

    # ── 2. Separate course records from fumen records ─────────────────────────
    fumen_best = [event_score(r) for r in best_rows if r.fumen_hash_others is None]
    course_best = [event_score(r) for r in best_rows if r.fumen_hash_others is not None]

    # ── 3. Build hash sets for bulk lookups ───────────────────────────────────
    sha256s = [r.fumen_sha256 for r in fumen_best if r.fumen_sha256]
    md5s = [r.fumen_md5 for r in fumen_best if r.fumen_md5 and not r.fumen_sha256]

    # ── 4. Fumen metadata lookup ──────────────────────────────────────────────
    fumen_meta: dict[str, dict] = {}  # sha256 or md5 → {title, artist, table_entries}
    fumen_id_to_keys: dict[uuid.UUID, list[str]] = {}
    md5_to_sha256: dict[str, str] = {}
    if sha256s:
        rows = await db.execute(
            select(Fumen.fumen_id, Fumen.sha256, Fumen.md5, Fumen.title, Fumen.artist, Fumen.notes_total)
            .where(Fumen.sha256.in_(sha256s))
        )
        for r in rows.all():
            fumen_meta[r.sha256] = {
                "title": r.title,
                "artist": r.artist,
                "notes_total": getattr(r, "notes_total", None),
                "table_entries": [],
            }
            fumen_id_to_keys.setdefault(r.fumen_id, []).append(r.sha256)
            if r.md5 and r.sha256:
                md5_to_sha256[r.md5] = r.sha256
    if md5s:
        rows = await db.execute(
            select(Fumen.fumen_id, Fumen.md5, Fumen.sha256, Fumen.title, Fumen.artist, Fumen.notes_total)
            .where(Fumen.md5.in_(md5s))
        )
        for r in rows.all():
            fumen_meta[r.md5] = {
                "title": r.title,
                "artist": r.artist,
                "notes_total": getattr(r, "notes_total", None),
                "table_entries": [],
            }
            fumen_id_to_keys.setdefault(r.fumen_id, []).append(r.md5)
            if r.md5 and r.sha256:
                md5_to_sha256[r.md5] = r.sha256
    if fumen_id_to_keys:
        entries_query = (
            select(FumenTableEntry.fumen_id, FumenTableEntry.table_id, FumenTableEntry.level)
            .where(FumenTableEntry.fumen_id.in_(list(fumen_id_to_keys)))
        )
        visible_table_ids = await resolve_visible_table_ids(db, target_user)
        non_regular_hidden = await resolve_non_regular_hidden_levels(db, target_user)
        if visible_table_ids is not None:
            if not visible_table_ids:
                pass  # skip query — entries_query will never be executed
            else:
                entries_query = entries_query.where(FumenTableEntry.table_id.in_(visible_table_ids))
        if visible_table_ids is None or visible_table_ids:
            entries_result = await db.execute(entries_query)
            for entry in entries_result.all():
                if non_regular_hidden and entry.level in non_regular_hidden.get(entry.table_id, set()):
                    continue
                entry_dict = {"table_id": str(entry.table_id), "level": entry.level}
                for key in fumen_id_to_keys.get(entry.fumen_id, []):
                    fumen_meta[key]["table_entries"].append(entry_dict)

    # ── 5. Build table_levels from preference-visible tables ──────────────────
    fav_result = await db.execute(
        select(UserFavoriteDifficultyTable.table_id, UserFavoriteDifficultyTable.display_order)
        .where(UserFavoriteDifficultyTable.user_id == target_user.id)
    )
    fav_rows = fav_result.all()
    fav_table_ids_str: set[str] = {str(r[0]) for r in fav_rows}
    fav_table_order: dict[str, int] = {str(r[0]): r[1] for r in fav_rows}

    # Collect visible table IDs from accumulated table_entries
    visible_tid_strs: set[str] = set()
    for meta in fumen_meta.values():
        for entry in meta.get("table_entries", []):
            visible_tid_strs.add(str(entry.get("table_id", "")))

    table_info: dict[str, dict[str, str]] = {}
    if visible_tid_strs:
        tsym_result = await db.execute(
            select(DifficultyTable.id, DifficultyTable.symbol, DifficultyTable.slug)
            .where(DifficultyTable.id.in_([uuid.UUID(tid) for tid in visible_tid_strs if tid]))
        )
        table_info = {str(r.id): {"symbol": r.symbol or "", "slug": r.slug or ""} for r in tsym_result.all()}

    def _get_table_levels(hash_key: str | None) -> list[dict[str, str]]:
        if not hash_key or hash_key not in fumen_meta:
            return []
        levels: list[dict[str, str]] = []
        seen: set[tuple] = set()
        for entry in fumen_meta[hash_key].get("table_entries", []):
            tid = str(entry.get("table_id", ""))
            info = table_info.get(tid, {"symbol": "", "slug": ""})
            sym = info["symbol"]
            slug = info["slug"]
            lv = str(entry.get("level", ""))
            key = (sym, lv)
            if key not in seen:
                seen.add(key)
                levels.append({"symbol": sym, "slug": slug, "level": lv, "_tid": tid})
        levels.sort(
            key=lambda x: (
                0 if x["_tid"] in fav_table_ids_str else 1,
                fav_table_order.get(x["_tid"], 999999),
                x["symbol"],
                x["level"],
            )
        )
        return [{"symbol": lv["symbol"], "slug": lv["slug"], "level": lv["level"]} for lv in levels]

    # ── 6. Bulk fetch previous rows for fumen records ─────────────────────────
    # For each best row: find the most recent prior row in same (fumen_hash, client_type)
    # Strategy: fetch all rows for the relevant hashes, sorted by recorded_at,
    # then find predecessor in Python
    prev_rows_map: dict[tuple, list] = {}  # (sha256|md5|hash_others, client_type) → sorted rows
    if fumen_best:
        prev_conditions = []
        if sha256s:
            prev_conditions.append(UserScore.fumen_sha256.in_(sha256s))
        if md5s:
            prev_conditions.append(
                (UserScore.fumen_md5.in_(md5s)) & UserScore.fumen_sha256.is_(None)
            )
        if prev_conditions:
            combined = prev_conditions[0]
            for c in prev_conditions[1:]:
                combined = combined | c
            prev_result = await db.execute(
                select(UserScore)
                .where(
                    UserScore.user_id == target_user.id,
                    eligible_score(UserScore),
                    UserScore.fumen_hash_others.is_(None),
                    combined,
                    _non_no_play_score_filter(),
                    *( [score_client_filter(UserScore.client_type, client_type)] if client_type else [] ),
                )
                .order_by(effective_ts.asc())
            )
            for r in prev_result.scalars().all():
                hash_key = r.fumen_sha256 or r.fumen_md5
                group_key = (hash_key, r.client_type)
                prev_rows_map.setdefault(group_key, []).append(r)

    aggregate_map = _build_fumen_aggregate(
        [row for rows in prev_rows_map.values() for row in rows],
        md5_to_sha256,
        getattr(target_user, "first_synced_at", None),
    )

    # ── 6b. Bulk fetch previous rows for course records ───────────────────────
    course_hash_set = [r.fumen_hash_others for r in course_best if r.fumen_hash_others]
    course_prev_rows_map: dict[tuple, list] = {}
    if course_hash_set:
        cprev_result = await db.execute(
            select(UserScore)
            .where(
                UserScore.user_id == target_user.id,
                UserScore.fumen_hash_others.in_(course_hash_set),
                _non_no_play_score_filter(),
                eligible_score(UserScore),
                *( [score_client_filter(UserScore.client_type, client_type)] if client_type else [] ),
            )
            .order_by(effective_ts.asc())
        )
        for r in cprev_result.scalars().all():
            group_key = (r.fumen_hash_others, r.client_type)
            course_prev_rows_map.setdefault(group_key, []).append(r)

    # ── 7. Course index ────────────────────────────────────────────────────────
    lr2_idx, bea_idx, _ = await _build_course_indexes(db)
    course_notes_by_md5: dict[str, int | None] = {}
    course_notes_by_sha256: dict[str, int | None] = {}
    course_md5s: set[str] = set()
    course_sha256s: set[str] = set()
    for course in set(lr2_idx.values()) | set(bea_idx.values()):
        course_md5s.update(str(md5) for md5 in (course.md5_list or []) if md5)
        course_sha256s.update(str(sha256) for sha256 in (course.sha256_list or []) if sha256)
    if course_md5s or course_sha256s:
        note_conditions = []
        if course_md5s:
            note_conditions.append(Fumen.md5.in_(course_md5s))
        if course_sha256s:
            note_conditions.append(Fumen.sha256.in_(course_sha256s))
        note_filter = note_conditions[0]
        for condition in note_conditions[1:]:
            note_filter = note_filter | condition
        note_rows = await db.execute(select(Fumen.md5, Fumen.sha256, Fumen.notes_total).where(note_filter))
        for note_row in note_rows.all():
            if note_row.md5:
                course_notes_by_md5[note_row.md5] = note_row.notes_total
            if note_row.sha256:
                course_notes_by_sha256[note_row.sha256] = note_row.notes_total

    # ── 8. Build output lists ─────────────────────────────────────────────────
    clear_type_updates: list[dict] = []
    exscore_updates: list[dict] = []
    max_combo_updates: list[dict] = []
    min_bp_updates: list[dict] = []
    play_count_updates: list[dict] = []

    def _ts(row: UserScore) -> str | None:
        ts = row.recorded_at or row.synced_at
        return ts.isoformat() if ts else None

    def _max_minus_for_row(
        row: UserScore | None,
        hash_key: str | None = None,
        course: Any | None = None,
    ) -> int | None:
        if row is None:
            return None
        notes = None
        if course is not None:
            notes = course_notes_total(course, course_notes_by_md5, course_notes_by_sha256)
        if hash_key:
            notes = fumen_meta.get(hash_key, {}).get("notes_total")
        if notes is None:
            notes = notes_from_judgments(row.client_type, row.judgments)
        return max_minus_score(row.exscore, notes)

    # Course updates (is_course=True) — clear_type / exscore / min_bp / play_count
    course_processed = {metric: set() for metric in ("clear_type", "exscore", "min_bp", "play_count")}
    for r in course_best:
        course_key = (r.fumen_hash_others, r.client_type)
        if r.clear_type is None and r.exscore is None and r.play_count is None:
            continue
        course = _match_course_from_indexes(r.fumen_hash_others or "", r.client_type or "", lr2_idx, bea_idx)
        if course is None:
            continue
        cprev = _find_course_prev_row(r, course_prev_rows_map)
        all_course_rows = course_prev_rows_map.get((r.fumen_hash_others, r.client_type), [])
        all_rows = all_course_rows if any(row.id == r.id for row in all_course_rows) else all_course_rows + [r]
        best_clear = max(
            (
                display_clear_type(row.clear_type, exscore=row.exscore, rate=row.rate)
                for row in all_rows
                if row.clear_type is not None
            ),
            default=None,
        )
        best_exscore = max((row.exscore for row in all_rows if row.exscore is not None), default=None)
        best_rate = max((row.rate for row in all_rows if row.rate is not None), default=None)
        best_rank_row = max((row for row in all_rows if row.exscore is not None), key=lambda row: row.exscore or 0, default=None)
        best_rank = best_rank_row.rank if best_rank_row else None
        best_min_bp = min((row.min_bp for row in all_rows if row.min_bp is not None), default=None)
        best_max_combo = max((row.max_combo for row in all_rows if row.max_combo is not None), default=None)
        course_base = {
            "detail_score_id": str(r.id),
            "course_hash": r.fumen_hash_others,
            "fumen_id": None,
            "fumen_sha256": None,
            "fumen_md5": None,
            "title": course.name,
            "artist": None,
            "table_levels": [],
            "client_type": r.client_type,
            "recorded_at": _ts(r),
            "is_course": True,
            "is_new_play": _find_earlier_course_row(r, course_prev_rows_map) is None,
            "course_name": course.name,
            "dan_title": course.dan_title or "",
            "options": r.options,
            "source_client": CLIENT_LABEL.get(r.client_type or "", (r.client_type or "").upper()) if r.client_type else None,
            "source_client_detail": None,
            "previous_state": {
                "clear_type": display_clear_type(cprev.clear_type, exscore=cprev.exscore, rate=cprev.rate) if cprev else None,
                "exscore": cprev.exscore if cprev else None,
                "rate": cprev.rate if cprev else None,
                "rank": cprev.rank if cprev else None,
                "min_bp": cprev.min_bp if cprev else None,
                "max_combo": cprev.max_combo if cprev else None,
            },
            "current_state": {
                "clear_type": best_clear,
                "exscore": best_exscore,
                "rate": best_rate,
                "rank": best_rank,
                "min_bp": best_min_bp,
                "max_combo": best_max_combo,
            },
        }
        if r.clear_type is not None:
            prev_ct = display_clear_type(cprev.clear_type, exscore=cprev.exscore, rate=cprev.rate) if cprev else None
            new_ct = display_clear_type(r.clear_type, exscore=r.exscore, rate=r.rate)
            if (new_ct or 0) > (prev_ct or 0) and course_key not in course_processed["clear_type"]:
                course_processed["clear_type"].add(course_key)
                clear_type_updates.append({**course_base, "prev_clear_type": prev_ct, "new_clear_type": new_ct})
        if r.exscore is not None:
            prev_ex = cprev.exscore if cprev else None
            prev_rank = cprev.rank if cprev else None
            prev_rate = cprev.rate if cprev else None
            if (r.exscore or 0) > (prev_ex or 0) and course_key not in course_processed["exscore"]:
                course_processed["exscore"].add(course_key)
                exscore_updates.append({
                    **course_base,
                    "prev_exscore": prev_ex,
                    "new_exscore": r.exscore,
                    "prev_rank": prev_rank,
                    "new_rank": r.rank,
                    "prev_rate": prev_rate,
                    "new_rate": r.rate,
                    "prev_max_minus_score": _max_minus_for_row(cprev, course=course),
                    "new_max_minus_score": _max_minus_for_row(r, course=course),
                    "best_min_bp": r.min_bp,
                })
        if r.min_bp is not None:
            prev_bp = cprev.min_bp if cprev else None
            if (prev_bp is None or r.min_bp < prev_bp) and course_key not in course_processed["min_bp"]:
                course_processed["min_bp"].add(course_key)
                min_bp_updates.append({**course_base, "prev_min_bp": prev_bp, "new_min_bp": r.min_bp})
        if r.play_count is not None:
            prev_pc = cprev.play_count if cprev else None
            if (prev_pc is None or r.play_count > prev_pc) and course_key not in course_processed["play_count"]:
                course_processed["play_count"].add(course_key)
                play_count_updates.append({
                    **course_base,
                    "prev_play_count": prev_pc,
                    "new_play_count": r.play_count,
                    "is_initial_sync": _is_initial_sync_record(r, target_user),
                })

    # Fumen updates (is_course=False)
    processed_ct: set = set()
    processed_ex: set = set()
    processed_mc: set = set()
    processed_bp: set = set()
    processed_pc: set = set()

    for r in fumen_best:
        hash_key = r.fumen_sha256 or r.fumen_md5
        fk = (hash_key, r.client_type)
        meta = fumen_meta.get(hash_key or "", {})
        table_levels = _get_table_levels(hash_key)
        prev = _find_prev_row(r, prev_rows_map)
        is_stat_only = _is_stat_only(r, prev)
        display_row = prev if is_stat_only and prev is not None else r
        aggregate_key = _canonical_fumen_key(r.fumen_sha256, r.fumen_md5, md5_to_sha256)
        aggregate = aggregate_map.get(aggregate_key, {})
        current_state = aggregate.get("current_state", {})
        current_best_min_bp = current_state.get("min_bp")

        base = {
            "detail_score_id": str(display_row.id),
            "course_hash": None,
            "fumen_id": str(display_row.fumen_id) if display_row.fumen_id else None,
            "fumen_sha256": display_row.fumen_sha256,
            "fumen_md5": display_row.fumen_md5,
            "title": meta.get("title"),
            "artist": meta.get("artist"),
            "table_levels": table_levels,
            "client_type": aggregate.get("client_type") if aggregate else display_row.client_type,
            "recorded_at": _ts(r),
            "is_course": False,
            "is_new_play": _find_earlier_row(r, prev_rows_map) is None,
            "course_name": None,
            "dan_title": None,
            "options": display_row.options if is_stat_only else (aggregate.get("options") if aggregate else r.options),
            "source_client": aggregate.get("source_client"),
            "source_client_detail": aggregate.get("source_client_detail"),
            "current_state": current_state if current_state else {
                "clear_type": display_clear_type(display_row.clear_type, exscore=display_row.exscore, rate=display_row.rate),
                "exscore": display_row.exscore,
                "rate": display_row.rate,
                "rank": display_row.rank,
                "min_bp": current_best_min_bp,
                "max_combo": display_row.max_combo,
            },
        }

        if r.clear_type is not None and fk not in processed_ct:
            prev_ct = display_clear_type(prev.clear_type, exscore=prev.exscore, rate=prev.rate) if prev else None
            new_ct = display_clear_type(r.clear_type, exscore=r.exscore, rate=r.rate)
            if (new_ct or 0) > (prev_ct or 0):
                processed_ct.add(fk)
                clear_type_updates.append({**base, "prev_clear_type": prev_ct, "new_clear_type": new_ct, "best_min_bp": current_best_min_bp})

        if r.exscore is not None and fk not in processed_ex:
            prev_ex = prev.exscore if prev else None
            prev_rank = prev.rank if prev else None
            prev_rate = prev.rate if prev else None
            if (r.exscore or 0) > (prev_ex or 0):
                processed_ex.add(fk)
                exscore_updates.append({
                    **base,
                    "prev_exscore": prev_ex,
                    "new_exscore": r.exscore,
                    "prev_rank": prev_rank,
                    "new_rank": r.rank,
                    "prev_rate": prev_rate,
                    "new_rate": r.rate,
                    "prev_max_minus_score": _max_minus_for_row(prev, hash_key),
                    "new_max_minus_score": _max_minus_for_row(r, hash_key),
                    "best_min_bp": current_best_min_bp,
                })

        if r.max_combo is not None and fk not in processed_mc:
            prev_mc = prev.max_combo if prev else None
            if (r.max_combo or 0) > (prev_mc or 0):
                processed_mc.add(fk)
                max_combo_updates.append({**base, "prev_max_combo": prev_mc, "new_max_combo": r.max_combo})

        if r.min_bp is not None and fk not in processed_bp:
            prev_bp = prev.min_bp if prev else None
            if prev_bp is None or r.min_bp < prev_bp:
                processed_bp.add(fk)
                min_bp_updates.append({**base, "prev_min_bp": prev_bp, "new_min_bp": r.min_bp})

        if r.play_count is not None and fk not in processed_pc:
            prev_pc = prev.play_count if prev else None
            if prev_pc is None or r.play_count > prev_pc:
                processed_pc.add(fk)
                play_count_updates.append({
                    **base,
                    "prev_play_count": prev_pc,
                    "new_play_count": r.play_count,
                    "is_initial_sync": _is_initial_sync_record(r, target_user),
                })

    return {
        "clear_type_updates": clear_type_updates,
        "exscore_updates": exscore_updates,
        "max_combo_updates": max_combo_updates,
        "min_bp_updates": min_bp_updates,
        "play_count_updates": play_count_updates,
    }

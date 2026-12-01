"""Rankings API router."""
import hashlib
import json
import uuid
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user_optional
from app.models.user import User
from app.services.ranking_calculator import check_dan_clearance
from app.services.ranking_config import (
    RankingConfig,
    TableRankingConfig,
    find_dan_config,
    get_ranking_config,
)
from app.services.ranking_dashboard import (
    build_user_contribution_rows,
    build_user_contribution_rows_at_date,
    compute_exp_progress_fields,
)
from app.services.rating_derived_data import (
    fetch_user_table_rating_history_points,
)
from app.utils.response_cache import ResponseCache
from app.utils.timing import timed_endpoint

router = APIRouter(prefix="/rankings", tags=["rankings"])
_CONTRIBUTION_CACHE: ResponseCache[tuple[Any, ...], dict[str, Any]] = ResponseCache(2048, 3600)
# RankingConfig is loaded once at process startup and is immutable for the
# process lifetime (see _get_config_or_503 usage throughout this file), so
# the calc-params fingerprint only needs to be computed once per table_slug.
_CALC_PARAMS_FINGERPRINT_CACHE: dict[str, str] = {}


# ── Helpers ───────────────────────────────────────────────────────────────────

async def _enrich_contribution_fumen_ids(
    entries: list[dict[str, Any]],
    user_id: uuid.UUID,
    db: AsyncSession,
) -> list[dict[str, Any]]:
    """Add fumen_id to legacy stored contribution JSON when possible."""
    missing = [entry for entry in entries if not entry.get("fumen_id")]
    hashes = {
        value
        for entry in missing
        for value in (entry.get("sha256"), entry.get("md5"), entry.get("hash"))
        if isinstance(value, str) and value
    }
    if not hashes:
        return entries

    hash_list = sorted(hashes)
    hash_to_fumen_id: dict[str, str] = {}
    fumen_rows = await db.execute(
        text("""
            SELECT fumen_id, sha256, md5
            FROM fumens
            WHERE sha256 = ANY(:hashes)
               OR md5 = ANY(:hashes)
        """),
        {"hashes": hash_list},
    )
    for row in fumen_rows.mappings().all():
        if row["sha256"]:
            hash_to_fumen_id[row["sha256"]] = str(row["fumen_id"])
        if row["md5"]:
            hash_to_fumen_id[row["md5"]] = str(row["fumen_id"])

    score_rows = await db.execute(
        text("""
            SELECT DISTINCT fumen_id, fumen_sha256, fumen_md5
            FROM user_scores
            WHERE user_id = :user_id
              AND fumen_id IS NOT NULL
              AND (
                  fumen_sha256 = ANY(:hashes)
                  OR fumen_md5 = ANY(:hashes)
              )
        """),
        {"user_id": str(user_id), "hashes": hash_list},
    )
    for row in score_rows.mappings().all():
        if row["fumen_sha256"]:
            hash_to_fumen_id[row["fumen_sha256"]] = str(row["fumen_id"])
        if row["fumen_md5"]:
            hash_to_fumen_id[row["fumen_md5"]] = str(row["fumen_id"])

    for entry in missing:
        for key in (entry.get("sha256"), entry.get("md5"), entry.get("hash")):
            if isinstance(key, str) and key in hash_to_fumen_id:
                entry["fumen_id"] = hash_to_fumen_id[key]
                break
    return entries

def _resolve_dan_decoration(
    dan_title: str | None,
    table_cfg: TableRankingConfig,
    config: RankingConfig,
) -> dict | None:
    """Resolve dan_title string → decoration dict from TOML config."""
    dan = find_dan_config(dan_title, table_cfg, config)
    if dan is not None:
        return {
            "dan_title": dan.dan_title,
            "display_text": dan.display_text,
            "color": dan.color,
            "glow_intensity": dan.glow_intensity,
        }
    return None


def _best_dan_across_tables(
    title_a: str | None,
    cfg_a: TableRankingConfig,
    title_b: str | None,
    cfg_b: TableRankingConfig,
) -> tuple[str | None, TableRankingConfig]:
    """두 테이블의 dan_title을 비교해 global 우선순위가 높은 쪽을 반환.

    global_priority = cross_dan_tier * 10000 + dan.priority
    cross_dan_tier 가 높은 테이블(stella=2)이 낮은 테이블(satellite=1)보다 항상 우선.
    """
    def global_priority(title: str | None, cfg: TableRankingConfig) -> int:
        if not title:
            return -1
        for d in cfg.dans:
            if d.dan_title == title:
                return cfg.cross_dan_tier * 10000 + d.priority
        return -1

    if global_priority(title_a, cfg_a) >= global_priority(title_b, cfg_b):
        return title_a, cfg_a
    return title_b, cfg_b


def _get_config_or_503() -> RankingConfig:
    try:
        return get_ranking_config()
    except RuntimeError:
        raise HTTPException(status_code=503, detail="Ranking config not initialised")


def _calc_params_fingerprint(table_slug: str, body: dict[str, Any]) -> str:
    """Return a stable "sha256:<hex>" fingerprint for a calc-params body.

    Cached per table_slug in a module-level dict (not an LRU — there are
    only ~10-15 tables) since RankingConfig never changes for the process
    lifetime, so re-hashing on every request would be wasted work.
    """
    cached = _CALC_PARAMS_FINGERPRINT_CACHE.get(table_slug)
    if cached is not None:
        return cached
    serialized = json.dumps(body, sort_keys=True, default=str)
    fingerprint = "sha256:" + hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    _CALC_PARAMS_FINGERPRINT_CACHE[table_slug] = fingerprint
    return fingerprint


async def _resolve_target_user(
    user_id: uuid.UUID | None,
    current_user: User | None,
    db: AsyncSession,
) -> User:
    """Resolve the requested ranking target user."""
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


def _trim_leading_empty_rating_points(points: list[Any]) -> list[Any]:
    """Drop leading zero-rating points so charts start at the first real rating state."""
    for index, point in enumerate(points):
        if point.exp != 0 or point.rating != 0 or point.rating_norm != 0:
            return points[index:]
    return []


def _serialize_rating_history_points(points: list[Any]) -> list[dict[str, Any]]:
    """Serialize ranking history points for the public API response."""
    return [
        {
            "date": p.date.isoformat(),
            "exp": round(p.exp, 2),
            "exp_level": p.exp_level,
            "rating": round(p.rating, 2),
            "rating_norm": round(p.rating_norm, 3),
        }
        for p in points
    ]


# ── GET /rankings/tables ──────────────────────────────────────────────────────

@router.get("/tables")
async def list_ranking_tables() -> list[dict[str, Any]]:
    """Return the list of ranking-enabled difficulty tables."""
    try:
        config = get_ranking_config()
    except RuntimeError:
        return []

    return [
        {
            "slug": t.slug,
            "table_id": str(t.table_id),
            "display_name": t.display_name,
            "display_order": t.display_order,
            "top_n": t.top_n,
            "has_exp": True,
            "has_rating": True,
            "has_bmsforce": True,
            "dan_decorations": [d.dan_title for d in t.dans],
        }
        for t in sorted(config.tables, key=lambda table: table.display_order)
    ]


@router.get("/display-config")
async def get_ranking_display_config() -> dict[str, Any]:
    """Return public ranking display metadata shared across views."""
    try:
        config = get_ranking_config()
    except RuntimeError:
        return {"bmsforce_emblems": []}

    return {
        "bmsforce_emblems": [
            {
                "tier": emblem.tier,
                "min_value": emblem.min_value,
                "max_value": emblem.max_value,
                "color": emblem.color,
                "glow_intensity": emblem.glow_intensity,
                "label": emblem.label,
            }
            for emblem in config.bmsforce_emblems
        ]
    }


@router.get("/{table_slug}/calc-params")
async def get_calc_params(table_slug: str) -> dict[str, Any]:
    """Return the per-table rating-formula config for client-side what-if calculation.

    Pure static calculation config (no user data) — no auth required.
    `rank_mult` is already the effective merged value (global defaults with
    table overrides applied at config-load time in ranking_config.py's
    `load_ranking_config`), so it is returned as-is with no extra merge step.
    """
    config = _get_config_or_503()
    table_cfg = config.get_table_by_slug(table_slug)
    if table_cfg is None:
        raise HTTPException(status_code=404, detail=f"Table '{table_slug}' not found")

    body: dict[str, Any] = {
        "slug": table_cfg.slug,
        "top_n": table_cfg.top_n,
        "max_level": table_cfg.max_level,
        "exp_level_step": config.exp_level_step,
        "c_table": table_cfg.c_table,
        "level_weights": table_cfg.level_weights,
        "base_lamp_mult": table_cfg.base_lamp_mult,
        "upper_lamp_bonus": table_cfg.upper_lamp_bonus,
        "rank_mult": table_cfg.rank_mult,
        "bonus": {
            "bp_weight": table_cfg.bonus.bp_weight,
            "rate_weight": table_cfg.bonus.rate_weight,
            "bp_floor": table_cfg.bonus.bp_floor,
            "bp_slope": table_cfg.bonus.bp_slope,
            "rate_floor": table_cfg.bonus.rate_floor,
            "rate_slope": table_cfg.bonus.rate_slope,
        },
        "level_overrides": [
            {
                "fumen_sha256": override.fumen_sha256,
                "fumen_md5": override.fumen_md5,
                "lamp_to_level": override.lamp_to_level,
                "note": override.note,
            }
            for override in table_cfg.level_overrides
        ],
    }
    body["config_fingerprint"] = _calc_params_fingerprint(table_slug, body)
    return body


async def _load_build_rows(user_id, db):
    """Load the user's derived-state rows and their ranking generations in one query.

    A ranking row matters only for a table that also has a derived-state row
    (``_table_build_compatible`` rejects a missing derived row first), so a left
    join from derived state is sufficient and saves a round trip per read.
    """
    from sqlalchemy import and_

    from app.models.ranking import UserRanking, UserRatingDerivedState

    rows = (await db.execute(
        select(UserRatingDerivedState, UserRanking.table_id, UserRanking.source_version)
        .outerjoin(UserRanking, and_(
            UserRanking.user_id == UserRatingDerivedState.user_id,
            UserRanking.table_id == UserRatingDerivedState.table_id,
        ))
        .where(UserRatingDerivedState.user_id == user_id)
        .execution_options(populate_existing=True)
    )).all()
    derived = {row[0].table_id: row[0] for row in rows}
    rankings = {ranking_table: version for _derived, ranking_table, version in rows if ranking_table is not None}
    return derived, rankings


def _table_build_compatible(table_id, state, derived, rankings, fingerprint) -> bool:
    """Return whether a table's stored build may be served for this state."""
    from app.services.rating_derived_data import (
        RATING_DERIVED_SCHEMA_VERSION,
        _requires_full_rating_derived_rebuild,
    )

    if state is None:
        return False
    stored = derived.get(table_id)
    if _requires_full_rating_derived_rebuild(
        stored, schema_version=RATING_DERIVED_SCHEMA_VERSION, config_fingerprint=fingerprint,
    ):
        return False
    if table_id not in rankings:
        return False
    if state.legacy:
        return True
    return rankings[table_id] == state.applied_version and stored.source_version == state.applied_version


async def _history_build_compatible(user_id, table_id, config, state, db):
    """Validate the table's stored generation and schema inside the caller's snapshot."""
    from app.services.rating_derived_data import _ranking_config_fingerprint

    if state is None:
        return False
    derived, rankings = await _load_build_rows(user_id, db)
    return _table_build_compatible(table_id, state, derived, rankings, _ranking_config_fingerprint(config))


async def _tables_build_compatible(user_id, table_ids, config, state, db) -> bool:
    """Validate several tables with one load of the user's build rows."""
    from app.services.rating_derived_data import _ranking_config_fingerprint

    if state is None:
        return False
    derived, rankings = await _load_build_rows(user_id, db)
    fingerprint = _ranking_config_fingerprint(config)
    return all(_table_build_compatible(table_id, state, derived, rankings, fingerprint) for table_id in table_ids)


async def _published_tables_status(user_id, table_ids, config, db):
    """Reserve a missing or incompatible build without waiting for the broker."""
    from app.models.ranking import UserRankingRecalcState
    from app.routers.sync import _schedule_ranking_recalculation
    from app.services.recalc_generation import (
        request_full,
        request_if_missing,
        reserve_read_wakeup,
    )

    state = await db.get(UserRankingRecalcState, user_id)
    compatible = await _tables_build_compatible(user_id, table_ids, config, state, db)
    if state is None:
        dispatch = await request_if_missing(db, user_id)
        await db.commit()
        if dispatch:
            _schedule_ranking_recalculation(user_id)
        state = await db.get(UserRankingRecalcState, user_id)
    elif not compatible and (state.legacy or state.requested_version == state.applied_version):
        state = (await db.execute(
            select(UserRankingRecalcState).where(UserRankingRecalcState.user_id == user_id).with_for_update().execution_options(populate_existing=True)
        )).scalar_one()
        if (state.legacy or state.requested_version == state.applied_version) and not await _tables_build_compatible(user_id, table_ids, config, state, db):
            await request_full(db, user_id)
            await db.commit()
            _schedule_ranking_recalculation(user_id)
            await db.refresh(state)
    elif state.requested_version > state.applied_version and not state.legacy:
        if await reserve_read_wakeup(db, user_id):
            await db.commit()
            _schedule_ranking_recalculation(user_id)
    pending = state is None or not compatible or (
        not state.legacy and state.requested_version > state.applied_version
    )
    return compatible, pending, state.applied_version if state else None


async def _published_history_status(user_id, table_id, config, db):
    """Single-table form of ``_published_tables_status``."""
    return await _published_tables_status(user_id, [table_id], config, db)


async def _read_published_history(user_id, table_cfg, config, from_date, to_date, db):
    """Read generation metadata and checkpoints from one read-only snapshot."""
    from app.models.ranking import UserRankingRecalcState

    engine = db.bind if hasattr(db.bind, "connect") else db.bind.engine
    # Release the request's read transaction before checking out the snapshot.
    await db.rollback()
    async with engine.connect() as connection:
        await connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        async with AsyncSession(bind=connection, expire_on_commit=False) as snapshot:
            state = await snapshot.get(UserRankingRecalcState, user_id)
            compatible = await _history_build_compatible(user_id, table_cfg.table_id, config, state, snapshot)
            pending = state is None or not compatible or (
                not state.legacy and state.requested_version > state.applied_version
            )
            points = await fetch_user_table_rating_history_points(
                user_id, table_cfg.table_id, from_date, to_date,
                config.exp_level_step, table_cfg.max_level, snapshot,
            ) if compatible else []
            return points, pending, state.applied_version if state else None


# ── GET /rankings/{table_slug} ────────────────────────────────────────────────

@router.get("/{table_slug}/history")
@timed_endpoint("api.rankings.history")
async def get_ranking_history(
    table_slug: str,
    from_: date = Query(..., alias="from"),
    to: date = Query(...),
    user_id: uuid.UUID | None = Query(None),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return day-by-day EXP/Rating/BMSFORCE for a user over [from, to]."""
    config = _get_config_or_503()

    target_user = await _resolve_target_user(user_id, current_user, db)
    if to < from_:
        raise HTTPException(status_code=400, detail="'from' must be <= 'to'")
    if (to - from_).days > 730:
        raise HTTPException(status_code=400, detail="Date range too large (max 730 days)")

    table_cfg = config.get_table_by_slug(table_slug)
    if table_cfg is None:
        raise HTTPException(status_code=404, detail=f"Table '{table_slug}' not found")

    target_id = target_user.id
    await _published_history_status(target_id, table_cfg.table_id, config, db)
    points, pending, generation = await _read_published_history(
        target_id, table_cfg, config, from_, to, db,
    )
    points = _trim_leading_empty_rating_points(points)

    return {
        "table_slug": table_slug,
        "user_id": str(target_id),
        "from": from_.isoformat(),
        "to": to.isoformat(),
        "points": _serialize_rating_history_points(points),
        "pending": pending,
        "generation_identity": generation,
    }


@router.get("/{table_slug}/me")
@timed_endpoint("api.rankings.me")
async def get_my_rank(
    table_slug: str,
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return the authenticated user's ranking data for a table."""
    target_user = await _resolve_target_user(user_id, current_user, db)
    config = _get_config_or_503()

    table_cfg = config.get_table_by_slug(table_slug)
    if table_cfg is None:
        raise HTTPException(status_code=404, detail=f"Table '{table_slug}' not found")

    row = await db.execute(
        text("""
            SELECT ur.exp, ur.exp_level, ur.rating, ur.rating_norm, ur.dan_title,
                   ur.rating_contributions, ur.exp_top_contributions,
                   ur.calculated_at
            FROM user_rankings ur
            WHERE ur.user_id = :user_id AND ur.table_id = :table_id
        """),
        {"user_id": str(target_user.id), "table_id": str(table_cfg.table_id)},
    )
    ranking = row.mappings().one_or_none()
    if ranking is None:
        score_exists = await db.execute(
            text("SELECT 1 FROM user_scores WHERE user_id = :uid LIMIT 1"),
            {"uid": str(target_user.id)},
        )
        has_scores = score_exists.scalar_one_or_none() is not None
        progress_fields = compute_exp_progress_fields(
            0.0,
            0,
            config.exp_level_step,
            table_cfg.max_level,
        )
        return {
            "table_slug": table_slug,
            "status": "pending" if has_scores else "no_scores",
            "exp": 0, "exp_level": 0, "exp_rank": 0, "exp_total_users": 0,
            "rating": 0.0, "rating_rank": 0, "rating_total_users": 0,
            "rating_norm": 0.0, "rating_norm_rank": 0, "rating_norm_total_users": 0,
            "last_synced_at": None, "calculated_at": None,
            "dan_decoration": None,
            "top_n": table_cfg.top_n,
            "max_level": table_cfg.max_level,
            **progress_fields,
            "rating_contributions": [], "exp_top_contributions": [],
        }

    my_exp = float(ranking["exp"])
    my_rating = float(ranking["rating"])
    my_rating_norm = float(ranking["rating_norm"])
    table_id_str = str(table_cfg.table_id)

    exp_rank_result = await db.execute(
        text("SELECT COUNT(*) + 1 FROM user_rankings WHERE table_id = :t AND exp > :v"),
        {"t": table_id_str, "v": my_exp},
    )
    exp_rank = exp_rank_result.scalar_one()

    rating_rank_result = await db.execute(
        text("SELECT COUNT(*) + 1 FROM user_rankings WHERE table_id = :t AND rating > :v"),
        {"t": table_id_str, "v": my_rating},
    )
    rating_rank = rating_rank_result.scalar_one()

    rating_norm_rank_result = await db.execute(
        text("SELECT COUNT(*) + 1 FROM user_rankings WHERE table_id = :t AND rating_norm > :v"),
        {"t": table_id_str, "v": my_rating_norm},
    )
    rating_norm_rank = rating_norm_rank_result.scalar_one()

    total_result = await db.execute(
        text("SELECT COUNT(*) FROM user_rankings WHERE table_id = :t"),
        {"t": table_id_str},
    )
    total_users = total_result.scalar_one()

    last_synced_result = await db.execute(
        text("SELECT MAX(synced_at) FROM user_scores WHERE user_id = :uid"),
        {"uid": str(target_user.id)},
    )
    last_synced_at = last_synced_result.scalar_one()

    # cross-table 최고단 resolve: satellite ↔ stella
    my_dan_title = ranking["dan_title"]
    my_dan_cfg = table_cfg
    if table_cfg.cross_dan_peer:
        peer_cfg = config.get_table_by_slug(table_cfg.cross_dan_peer)
        if peer_cfg is not None:
            peer_row = await db.execute(
                text("""
                    SELECT dan_title
                    FROM user_rankings
                    WHERE user_id = :user_id AND table_id = :peer_table_id
                """),
                {"user_id": str(target_user.id), "peer_table_id": str(peer_cfg.table_id)},
            )
            peer_dan = peer_row.scalar_one_or_none()
            my_dan_title, my_dan_cfg = _best_dan_across_tables(
                my_dan_title, table_cfg, peer_dan, peer_cfg
            )

    dan_deco = _resolve_dan_decoration(my_dan_title, my_dan_cfg, config)
    progress_fields = compute_exp_progress_fields(
        my_exp,
        ranking["exp_level"],
        config.exp_level_step,
        table_cfg.max_level,
    )
    rating_contributions = await _enrich_contribution_fumen_ids(
        list(ranking["rating_contributions"] or []),
        target_user.id,
        db,
    )
    exp_top_contributions = await _enrich_contribution_fumen_ids(
        list(ranking["exp_top_contributions"] or []),
        target_user.id,
        db,
    )

    return {
        "table_slug": table_slug,
        "status": "ok",
        "exp": round(my_exp, 2),
        "exp_level": ranking["exp_level"],
        "exp_rank": exp_rank,
        "exp_total_users": total_users,
        "rating": round(my_rating, 2),
        "rating_rank": rating_rank,
        "rating_total_users": total_users,
        "rating_norm": round(my_rating_norm, 3),
        "rating_norm_rank": rating_norm_rank,
        "rating_norm_total_users": total_users,
        "last_synced_at": last_synced_at.isoformat() if last_synced_at else None,
        "calculated_at": ranking["calculated_at"].isoformat(),
        "dan_decoration": dan_deco,
        "top_n": table_cfg.top_n,
        "max_level": table_cfg.max_level,
        **progress_fields,
        "rating_contributions": rating_contributions,
        "exp_top_contributions": exp_top_contributions,
    }


@router.get("/{table_slug}/me/contributions")
@timed_endpoint("api.rankings.contributions")
async def get_my_contributions(
    table_slug: str,
    metric: str = Query("exp", pattern="^(exp|rating)$"),
    scope: str = Query("top", pattern="^(top|all)$"),
    sort_by: str = Query(
        "value",
        pattern="^(rank|value|level|title|clear_type|min_bp|rate|rank_grade|env|recorded_at)$",
    ),
    sort_dir: str = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1),
    limit: int = Query(100, ge=1, le=200),
    query: str | None = Query(None, max_length=200),
    user_id: uuid.UUID | None = Query(None, description="Target user ID"),
    as_of: date | None = Query(None, description="YYYY-MM-DD snapshot date"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return contribution rows for the authenticated user's rating detail view."""
    target_user = await _resolve_target_user(user_id, current_user, db)
    config = _get_config_or_503()

    table_cfg = config.get_table_by_slug(table_slug)
    if table_cfg is None:
        raise HTTPException(status_code=404, detail=f"Table '{table_slug}' not found")

    from app.models.ranking import UserRanking
    from app.services.rating_derived_data import _ranking_config_fingerprint
    from app.services.recalc_generation import live_read_snapshot

    target_id = target_user.id
    await _published_history_status(target_id, table_cfg.table_id, config, db)
    async with live_read_snapshot(db, target_id, table_cfg.table_id) as (snapshot, state, _user, table):
        db = snapshot
        generation = state.requested_version if state else None
        revision = table.rating_content_revision if table else None
        table_symbol = table.symbol if table and table.symbol else ""
        ranking = await snapshot.get(UserRanking, (target_id, table_cfg.table_id))
        calculated_at = ranking.calculated_at.isoformat() if ranking and ranking.calculated_at else None
        effective_sort_by = "value" if scope == "top" else sort_by
        effective_sort_dir = "desc" if scope == "top" else sort_dir
        effective_page = 1 if scope == "all" else page
        effective_limit = limit if scope == "top" else 0
        cache_key = (
            str(target_id), table_slug, metric, scope, effective_sort_by, effective_sort_dir,
            effective_page, effective_limit, query or "", generation, revision, state.published_version if state else None,
            _ranking_config_fingerprint(config), as_of.isoformat() if as_of else None,
        )
        cached = _CONTRIBUTION_CACHE.get(cache_key)
        if cached is not None:
            return cached

        if as_of is None:
            payload = await build_user_contribution_rows(
                user_id=target_id,
                table_cfg=table_cfg,
                db=db,
                metric=metric,
                scope=scope,
                sort_by=effective_sort_by,
                sort_dir=effective_sort_dir,
                page=page,
                limit=limit,
                query=query,
                table_symbol=table_symbol,
            )
        else:
            payload = await build_user_contribution_rows_at_date(
                user_id=target_id,
                table_cfg=table_cfg,
                db=db,
                metric=metric,
                scope=scope,
                sort_by=effective_sort_by,
                sort_dir=effective_sort_dir,
                page=page,
                limit=limit,
                query=query,
                table_symbol=table_symbol,
                as_of=as_of,
                exp_level_step=config.exp_level_step,
            )

        # For historical snapshots, compute the dan title as of that date.
        hist_dan_deco: dict | None = None
        if as_of is not None:
            hist_dan_title = await check_dan_clearance(target_id, table_cfg, config, db, as_of=as_of)
            hist_dan_cfg = table_cfg
            if table_cfg.cross_dan_peer:
                peer_cfg = config.get_table_by_slug(table_cfg.cross_dan_peer)
                if peer_cfg is not None:
                    peer_dan_title = await check_dan_clearance(target_id, peer_cfg, config, db, as_of=as_of)
                    hist_dan_title, hist_dan_cfg = _best_dan_across_tables(
                        hist_dan_title, table_cfg, peer_dan_title, peer_cfg
                    )
            hist_dan_deco = _resolve_dan_decoration(hist_dan_title, hist_dan_cfg, config)

        response = {
            "table_slug": table_slug,
            "metric": metric,
            "scope": scope,
            "calculated_at": calculated_at,
            "generation_identity": generation,
            "content_identity": revision,
            "snapshot_date": as_of.isoformat() if as_of else None,
            "snapshot_mode": "historical" if as_of else "current",
            "is_current_snapshot": as_of is None,
            **({"dan_decoration": hist_dan_deco} if as_of is not None else {}),
            **payload,
        }
        _CONTRIBUTION_CACHE[cache_key] = response
        return response


@router.get("/{table_slug}")
async def get_rankings(
    table_slug: str,
    type: str = Query(..., pattern="^(exp|rating|bmsforce)$"),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return paginated ranking entries for a table.

    type: "exp" → sort by exp | "rating" → sort by raw top-N | "bmsforce" → sort by rating_norm
    """
    config = _get_config_or_503()

    table_cfg = config.get_table_by_slug(table_slug)
    if table_cfg is None:
        raise HTTPException(status_code=404, detail=f"Table '{table_slug}' not found")

    offset = (page - 1) * limit

    order_col = {
        "exp": "exp",
        "rating": "rating",
        "bmsforce": "rating_norm",
    }[type]

    result = await db.execute(
        text(f"""
            SELECT
                ur.user_id, ur.exp, ur.exp_level, ur.rating, ur.rating_norm,
                ur.dan_title,
                u.username,
                COALESCE(
                    u.avatar_url,
                    CASE
                        WHEN oa.discord_avatar_hash IS NULL THEN oa.discord_avatar_url
                        WHEN LEFT(oa.discord_avatar_hash, 2) = 'a_' THEN
                            'https://cdn.discordapp.com/avatars/' || oa.provider_account_id || '/' || oa.discord_avatar_hash || '.gif'
                        ELSE
                            'https://cdn.discordapp.com/avatars/' || oa.provider_account_id || '/' || oa.discord_avatar_hash || '.png'
                    END
                ) AS avatar_url,
                COUNT(*) OVER () AS total_count
            FROM user_rankings ur
            JOIN users u ON u.id = ur.user_id
            LEFT JOIN oauth_accounts oa
                ON oa.user_id = u.id AND oa.provider = 'discord'
            WHERE ur.table_id = :table_id
            ORDER BY ur.{order_col} DESC
            LIMIT :limit OFFSET :offset
        """),
        {"table_id": str(table_cfg.table_id), "limit": limit, "offset": offset},
    )
    rows = result.mappings().all()

    # cross-table 최고단 resolve: satellite ↔ stella
    peer_dan_by_uid: dict[str, str | None] = {}
    peer_cfg: TableRankingConfig | None = None
    if rows and table_cfg.cross_dan_peer:
        peer_cfg = config.get_table_by_slug(table_cfg.cross_dan_peer)
        if peer_cfg is not None:
            user_ids = [str(row["user_id"]) for row in rows]
            peer_result = await db.execute(
                text("""
                    SELECT user_id::text, dan_title
                    FROM user_rankings
                    WHERE table_id = :peer_table_id
                      AND user_id = ANY(:user_ids)
                """),
                {"peer_table_id": str(peer_cfg.table_id), "user_ids": user_ids},
            )
            for pr in peer_result.mappings().all():
                peer_dan_by_uid[pr["user_id"]] = pr["dan_title"]

    total_count = rows[0]["total_count"] if rows else 0
    entries = []
    for i, row in enumerate(rows):
        rank = offset + i + 1
        uid_str = str(row["user_id"])
        if peer_cfg is not None:
            best_title, best_cfg = _best_dan_across_tables(
                row["dan_title"], table_cfg,
                peer_dan_by_uid.get(uid_str), peer_cfg,
            )
        else:
            best_title, best_cfg = row["dan_title"], table_cfg
        dan_deco = _resolve_dan_decoration(best_title, best_cfg, config)
        entry: dict[str, Any] = {
            "rank": rank,
            "user_id": uid_str,
            "username": row["username"],
            "avatar_url": row["avatar_url"],
            "dan_decoration": dan_deco,
            "exp_level": row["exp_level"],
        }
        if type == "exp":
            entry["exp"] = round(float(row["exp"]), 2)
            entry["rating"] = None
            entry["bms_force"] = None
        else:
            entry["exp"] = round(float(row["exp"]), 2)
            entry["rating"] = round(float(row["rating"]), 2)
            entry["bms_force"] = round(float(row["rating_norm"]), 3)
        entries.append(entry)

    return {
        "table_slug": table_slug,
        "display_name": table_cfg.display_name,
        "type": type,
        "total_count": total_count,
        "page": page,
        "limit": limit,
        "entries": entries,
    }

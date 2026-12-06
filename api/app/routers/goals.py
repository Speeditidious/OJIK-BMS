"""User goal (quest) endpoints — HTTP CRUD layer over Task 7's `UserGoal`
model and Task 8's `goal_evaluator.py` service.

Achievement transitions (status active -> achieved) are never performed
here — that is Task 10's sync-time job (`goal_evaluator.evaluate_and_mark_achieved`).
This router only creates, lists, soft-deletes, and reports on goals.
"""
from __future__ import annotations

import uuid
from dataclasses import asdict
from datetime import UTC, date, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import Date as SqlDate
from sqlalchemy import case, func, literal, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user, get_current_user_optional
from app.models.course import Course
from app.models.difficulty_table import DifficultyTable, UserFavoriteDifficultyTable
from app.models.fumen import Fumen, FumenTableEntry
from app.models.goal import UserGoal
from app.models.score import UserPlayerStats, UserScore
from app.models.user import User
from app.schemas import MessageResponse
from app.services.goal_evaluator import (
    GoalBaseline,
    compute_chart_baseline,
    compute_course_baseline,
    validate_goal_target,
)
from app.services.level_display_preferences import normalize_level_display_preferences
from app.services.ranking_calculator import CLEAR_TYPE_TO_LAMP_NAME
from app.services.ranking_calculator import _song_rating as _rate_chart
from app.services.ranking_config import get_effective_dans, get_ranking_config
from app.services.table_level_order import split_table_level_order
from app.utils.client_types import BMZ_SCORE_CLIENT_TYPES, eligible_score
from app.utils.course_hashes import course_stage_count

router = APIRouter(prefix="/goals", tags=["goals"])


# ── Request schema ───────────────────────────────────────────────────────────

class GoalCreate(BaseModel):
    """Creatable fields for a new goal (plan §3.7)."""

    goal_type: Literal["chart", "course"]
    client_type: str
    table_slug: str | None = None
    fumen_sha256: str | None = None
    fumen_md5: str | None = None
    course_id: uuid.UUID | None = None
    target_clear_type: int | None = None
    target_min_bp: int | None = None
    target_rank: str | None = None
    target_rate: float | None = None
    comment: str | None = None


class GoalReorderRequest(BaseModel):
    """Owner-defined ordering for the active goal list, most-important first."""

    goal_ids: list[uuid.UUID]


def _goal_achieved_recorded_date_filter(target_date: date):
    """Return a cross-dialect date filter for achieved_recorded_at."""
    return func.date(UserGoal.achieved_recorded_at) == literal(target_date, SqlDate())


# ── Fumen / course metadata resolution helpers ──────────────────────────────

async def _resolve_fumen(
    db: AsyncSession, fumen_sha256: str | None, fumen_md5: str | None
) -> Fumen | None:
    """Look up the canonical `Fumen` row for a chart target.

    Dual sha256/md5 lookup per CLAUDE.md's "Fumen hash lookups" rule — a
    caller may only know one of the two hashes (e.g. an LR2-only chart).
    """
    conditions = []
    if fumen_sha256:
        conditions.append(Fumen.sha256 == fumen_sha256)
    if fumen_md5:
        conditions.append(Fumen.md5 == fumen_md5)
    if not conditions:
        return None
    result = await db.execute(select(Fumen).where(or_(*conditions)))
    return result.scalars().first()


async def _resolve_level_for_table(
    db: AsyncSession, fumen_id: uuid.UUID | None, table_slug: str | None
) -> str | None:
    """Return the fumen's level within the given table_slug, or None if
    either is missing or the table/entry no longer exists (defensive —
    tables/entries can be discontinued after a goal is created)."""
    if fumen_id is None or table_slug is None:
        return None
    result = await db.execute(
        select(FumenTableEntry.level)
        .join(DifficultyTable, DifficultyTable.id == FumenTableEntry.table_id)
        .where(FumenTableEntry.fumen_id == fumen_id, DifficultyTable.slug == table_slug)
    )
    return result.scalars().first()


def _compute_projected_rating(
    *,
    table_slug: str | None,
    level: str | None,
    baseline: GoalBaseline,
    target_clear_type: int | None,
    target_min_bp: int | None,
    target_rank: str | None,
    target_rate: float | None,
) -> float | None:
    """Display-only projected rating for a chart goal target (plan §3.1/§3.2).

    Reuses `ranking_calculator._song_rating` — the same per-chart rating
    formula backing `/rankings/{slug}/calc-params` — rather than
    reimplementing the formula a third time (see Task 9 report for the
    judgment call this required: `_song_rating` is a "private" (leading
    underscore) module function, but it is the only synchronous,
    already-importable entry point for the pure per-chart formula that
    doesn't pull in ranking-aggregation machinery).

    Metrics the goal doesn't target fall back to the user's current
    baseline value, so the projection reflects "if I hit this target while
    everything else stays as it is today". Returns None whenever there
    isn't enough information to compute a meaningful value (no table_slug,
    unresolved level, ranking config not loaded, or the resulting lamp is
    NOPLAY) rather than a misleading 0.0.
    """
    if table_slug is None or level is None:
        return None
    try:
        config = get_ranking_config()
    except RuntimeError:
        return None
    table_cfg = config.get_table_by_slug(table_slug)
    if table_cfg is None or level not in table_cfg.level_weights:
        return None

    clear_type = target_clear_type if target_clear_type is not None else baseline.clear_type
    lamp = CLEAR_TYPE_TO_LAMP_NAME.get(clear_type, "NOPLAY")
    if lamp == "NOPLAY":
        return None

    rank = target_rank if target_rank is not None else (baseline.rank or "F")
    min_bp = target_min_bp if target_min_bp is not None else baseline.min_bp
    rate = target_rate if target_rate is not None else baseline.rate
    rate_01 = (rate / 100.0) if rate is not None else None

    rating = _rate_chart(
        level, lamp, rank,
        float(min_bp) if min_bp is not None else None,
        rate_01,
        table_cfg,
    )
    return round(rating, 3)


def _goal_base_dict(goal: UserGoal) -> dict[str, Any]:
    """Fields present on every goal response, independent of metadata lookups."""
    return {
        "goal_id": str(goal.goal_id),
        "goal_type": goal.goal_type,
        "client_type": goal.client_type,
        "table_slug": goal.table_slug,
        "fumen_sha256": goal.fumen_sha256,
        "fumen_md5": goal.fumen_md5,
        "course_id": str(goal.course_id) if goal.course_id else None,
        "target_clear_type": goal.target_clear_type,
        "target_min_bp": goal.target_min_bp,
        "target_rank": goal.target_rank,
        "target_rate": goal.target_rate,
        "projected_rating": goal.projected_rating,
        "comment": goal.comment,
        "status": goal.status,
        "created_at": goal.created_at.isoformat() if goal.created_at else None,
        "achieved_at": goal.achieved_at.isoformat() if goal.achieved_at else None,
        "achieved_recorded_at": (
            goal.achieved_recorded_at.isoformat() if goal.achieved_recorded_at else None
        ),
        "baseline_snapshot": goal.baseline_snapshot,
    }


def _resolve_course_dan_title(course: Course) -> str | None:
    """Recognized-dan badge text for a course, matching `list_target_courses`'s
    resolution: prefer the course's own `dan_title` column, falling back to an
    admin-configured dan (`config.toml`'s `[[tables.dans]]`) matched by course
    name for courses that carry the dan status only through ranking config.
    """
    if course.dan_title:
        return course.dan_title
    try:
        ranking_config = get_ranking_config()
    except RuntimeError:
        return None
    for table_cfg in ranking_config.tables:
        for dan in get_effective_dans(table_cfg, ranking_config):
            if dan.course_name == course.name:
                return dan.display_text
    return None


async def _enrich_goals(goals: list[UserGoal], db: AsyncSession) -> list[dict[str, Any]]:
    """Attach display metadata (title/artist/level/table memberships, or course
    name/dan_title) to a batch of goals using a fixed number of queries.

    Batched rather than per-goal because the goals panel renders the user's
    entire list at once; the previous per-goal implementation issued two
    queries per chart goal, and the frontend then issued one more per card to
    recover the chart's other table memberships.

    Defensive: if the referenced Fumen/Course/DifficultyTable was deleted or
    renamed after the goal was created, the metadata fields are simply left
    null/empty rather than raising — goals can outlive their source data.
    """
    chart_goals = [g for g in goals if g.goal_type == "chart"]

    # 1) Every chart goal's Fumen row in one query. sha256 and md5 are both
    #    matched (CLAUDE.md "Fumen hash lookups") — LR2 goals carry md5 only.
    sha_values = {g.fumen_sha256 for g in chart_goals if g.fumen_sha256}
    md5_values = {g.fumen_md5 for g in chart_goals if g.fumen_md5}
    fumens: list[Fumen] = []
    if sha_values or md5_values:
        conditions = []
        if sha_values:
            conditions.append(Fumen.sha256.in_(sha_values))
        if md5_values:
            conditions.append(Fumen.md5.in_(md5_values))
        fumens = list((await db.execute(select(Fumen).where(or_(*conditions)))).scalars().all())
    fumen_by_sha = {f.sha256: f for f in fumens if f.sha256}
    fumen_by_md5 = {f.md5: f for f in fumens if f.md5}

    # 2) Every resolved fumen's table memberships in one query.
    fumen_ids = {f.fumen_id for f in fumens if f.fumen_id is not None}
    levels_by_fumen: dict[uuid.UUID, list[dict[str, str]]] = {}
    if fumen_ids:
        rows = await db.execute(
            select(
                FumenTableEntry.fumen_id,
                DifficultyTable.slug,
                DifficultyTable.symbol,
                FumenTableEntry.level,
            )
            .join(DifficultyTable, DifficultyTable.id == FumenTableEntry.table_id)
            .where(
                FumenTableEntry.fumen_id.in_(fumen_ids),
                DifficultyTable.slug.isnot(None),
            )
        )
        for fumen_id, slug, symbol, level in rows.all():
            levels_by_fumen.setdefault(fumen_id, []).append(
                {"slug": slug, "symbol": symbol or "", "level": level}
            )

    # 3) Every course goal's Course row in one query.
    course_ids = {g.course_id for g in goals if g.goal_type == "course" and g.course_id is not None}
    courses_by_id: dict[uuid.UUID, Course] = {}
    if course_ids:
        course_rows = await db.execute(select(Course).where(Course.id.in_(course_ids)))
        courses_by_id = {c.id: c for c in course_rows.scalars().all()}

    # 4) Source difficulty table of every course goal — the course filter axis
    #    groups by table, and courses carry only a table id.
    course_table_ids = {
        c.source_table_id for c in courses_by_id.values() if c.source_table_id is not None
    }
    course_table_slug_by_id: dict[uuid.UUID, str] = {}
    if course_table_ids:
        slug_rows = await db.execute(
            select(DifficultyTable.id, DifficultyTable.slug).where(
                DifficultyTable.id.in_(course_table_ids),
                DifficultyTable.slug.isnot(None),
            )
        )
        course_table_slug_by_id = {table_id: slug for table_id, slug in slug_rows.all()}

    bodies: list[dict[str, Any]] = []
    for goal in goals:
        body = _goal_base_dict(goal)
        body.update(
            {
                "title": None,
                "artist": None,
                "level": None,
                "table_levels": [],
                "course_name": None,
                "dan_title": None,
                "course_table_slug": None,
            }
        )

        if goal.goal_type == "chart":
            fumen = None
            if goal.fumen_sha256:
                fumen = fumen_by_sha.get(goal.fumen_sha256)
            if fumen is None and goal.fumen_md5:
                fumen = fumen_by_md5.get(goal.fumen_md5)
            if fumen is not None:
                body["title"] = fumen.title
                body["artist"] = fumen.artist
                table_levels = levels_by_fumen.get(fumen.fumen_id, [])
                body["table_levels"] = table_levels
                if goal.table_slug:
                    body["level"] = next(
                        (tl["level"] for tl in table_levels if tl["slug"] == goal.table_slug),
                        None,
                    )
        elif goal.goal_type == "course" and goal.course_id is not None:
            course = courses_by_id.get(goal.course_id)
            if course is not None:
                body["course_name"] = course.name
                body["dan_title"] = _resolve_course_dan_title(course)
                body["course_table_slug"] = course_table_slug_by_id.get(course.source_table_id)

        bodies.append(body)

    return bodies


async def _enrich_goal(goal: UserGoal, db: AsyncSession) -> dict[str, Any]:
    """Single-goal convenience wrapper over `_enrich_goals` (POST /goals/ response)."""
    return (await _enrich_goals([goal], db))[0]


async def _build_goal_tables(
    bodies: list[dict[str, Any]],
    target_user: User,
    db: AsyncSession,
) -> list[dict[str, Any]]:
    """Difficulty tables referenced by a goal list, ordered for the filter UI.

    The order is the dashboard owner's: their favourites in their own
    ``display_order``, then server default tables by ``default_order``, then
    everything else by name. Resolving it here rather than in the frontend
    keeps the goals panel to a single request.

    ``level_order`` is the table's canonical display order narrowed to the
    levels the goals actually use, so the filter chips match the ordering the
    clear-distribution view already shows.
    """
    levels_by_slug: dict[str, set[str]] = {}
    slugs: set[str] = set()
    for body in bodies:
        for entry in body.get("table_levels") or []:
            slugs.add(entry["slug"])
            levels_by_slug.setdefault(entry["slug"], set()).add(entry["level"])
        course_slug = body.get("course_table_slug")
        if course_slug:
            slugs.add(course_slug)

    if not slugs:
        return []

    table_rows = await db.execute(select(DifficultyTable).where(DifficultyTable.slug.in_(slugs)))
    tables = list(table_rows.scalars().all())

    favorite_rows = await db.execute(
        select(
            UserFavoriteDifficultyTable.table_id,
            UserFavoriteDifficultyTable.display_order,
        ).where(UserFavoriteDifficultyTable.user_id == target_user.id)
    )
    favorite_order = {table_id: order for table_id, order in favorite_rows.all()}
    raw_preferences = getattr(target_user, "preferences", None) or {}
    prefs = normalize_level_display_preferences(raw_preferences.get("level_display"))

    def _table_scopes(table: DifficultyTable) -> list[str]:
        scopes: list[str] = []
        if table.id in favorite_order:
            scopes.append("favorite")
        if table.is_default:
            scopes.append("server_default")
        elif table.source_url:
            scopes.append("user_added")
        else:
            scopes.append("ojik_custom")
        return scopes

    def _preference_visible(table: DifficultyTable) -> bool:
        scopes = _table_scopes(table)
        return not scopes or any(prefs[scope] for scope in scopes)

    def _hide_non_regular(table: DifficultyTable) -> bool:
        scopes = _table_scopes(table)
        return bool(scopes) and all(not prefs[f"{scope}_show_non_regular"] for scope in scopes)

    # Tuple sort key: (bucket, within-bucket order, name tiebreak).
    def _sort_key(table: DifficultyTable) -> tuple[int, int, str]:
        if table.id in favorite_order:
            return (0, favorite_order[table.id], table.name or "")
        if table.is_default:
            # Defaults without an explicit order sink below the ordered ones.
            return (1, table.default_order if table.default_order is not None else 1_000_000, table.name or "")
        return (2, 0, table.name or "")

    result: list[dict[str, Any]] = []
    for table in sorted(tables, key=_sort_key):
        regular, non_regular = split_table_level_order(
            table.level_order, table.display_level_order, table.non_regular_level_order
        )
        present = levels_by_slug.get(table.slug, set())
        ordered = [level for level in (*regular, *non_regular) if level in present]
        # Levels a goal references that the table's own order does not list —
        # keep them selectable rather than silently dropping the chip.
        ordered.extend(sorted(present - set(ordered)))
        preference_level_order = ordered
        preference_visible = _preference_visible(table)
        if not preference_visible:
            preference_level_order = []
        elif _hide_non_regular(table):
            non_regular_set = set(non_regular)
            preference_level_order = [level for level in ordered if level not in non_regular_set]
        result.append(
            {
                "slug": table.slug,
                "name": table.name,
                "symbol": table.symbol or "",
                "level_order": ordered,
                "preference_visible": preference_visible,
                "preference_level_order": preference_level_order,
            }
        )
    return result


@router.get("/target-courses")
async def list_target_courses(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """List all courses (active and inactive) available as goal targets (plan §3.4-1 step 2).

    Inactive courses (``is_active=False``, e.g. superseded by a newer table
    version) are still selectable as goal targets — the UI marks them
    distinctly rather than hiding them.

    ``is_recognized`` distinguishes admin-configured dan courses (non-empty
    ``dan_title``, matched from `config.toml`'s `[[tables.dans]]`) from
    plain courses sourced from a difficulty table's own course listing.
    """
    try:
        ranking_config = get_ranking_config()
    except RuntimeError:
        ranking_config = None

    default_client_type = await _resolve_default_client_type(current_user.id, db)
    site_supported_names_by_slug: dict[str, set[str]] = {}
    dan_display_by_course_name: dict[str, str] = {}
    dan_order_by_course_name: dict[str, int] = {}
    if ranking_config is not None:
        for table_cfg in ranking_config.tables:
            effective_dans = get_effective_dans(table_cfg, ranking_config)
            dan_course_names = {dan.course_name for dan in effective_dans}
            if dan_course_names:
                site_supported_names_by_slug[table_cfg.slug] = dan_course_names
            for dan in effective_dans:
                dan_display_by_course_name.setdefault(dan.course_name, dan.display_text)
                dan_order_by_course_name.setdefault(dan.course_name, dan.priority)

    result = await db.execute(
        select(Course, DifficultyTable.slug)
        .outerjoin(DifficultyTable, DifficultyTable.id == Course.source_table_id)
        .order_by(Course.dan_title.desc(), Course.name)
    )
    courses = []
    for course, table_slug in result.all():
        site_supported_table_slugs = []
        for slug, course_names in site_supported_names_by_slug.items():
            if course.name in course_names:
                site_supported_table_slugs.append(slug)
        baseline = (
            await compute_course_baseline(db, current_user.id, default_client_type, course.id)
            if default_client_type is not None
            else GoalBaseline(None, None, None, None)
        )
        dan_title = course.dan_title or dan_display_by_course_name.get(course.name) or None
        courses.append(
            {
                "course_id": str(course.id),
                "name": course.name,
                "dan_title": dan_title,
                "dan_order": dan_order_by_course_name.get(course.name),
                "is_recognized": bool(dan_title),
                "table_slug": table_slug,
                "site_supported_table_slug": site_supported_table_slugs[0] if site_supported_table_slugs else None,
                "site_supported_table_slugs": site_supported_table_slugs,
                "chart_count": course_stage_count(course),
                "is_active": bool(course.is_active),
                "clear_type": baseline.clear_type,
                "min_bp": baseline.min_bp,
                "rank": baseline.rank,
                "rate": baseline.rate,
            }
        )
    return {
        "courses": courses,
    }


@router.get("/baseline")
async def get_goal_baseline(
    goal_type: Literal["chart", "course"],
    client_type: str,
    fumen_sha256: str | None = Query(default=None),
    fumen_md5: str | None = Query(default=None),
    course_id: uuid.UUID | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Preview the current best-ever baseline for a candidate goal target,
    for the goal-setup dialog's immediate frontend validation (plan §3.2's
    "프론트(즉시 피드백) + 백엔드 POST(권위 검증) 이중" — this is the frontend half,
    reusing the exact same baseline computation POST /goals/ uses for its
    authoritative check).
    """
    if goal_type == "chart":
        if not fumen_sha256 and not fumen_md5:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="chart baseline requires fumen_sha256 or fumen_md5",
            )
        baseline = await compute_chart_baseline(db, current_user.id, client_type, fumen_sha256, fumen_md5)
    else:
        if course_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="course baseline requires course_id",
            )
        baseline = await compute_course_baseline(db, current_user.id, client_type, course_id)

    return asdict(baseline)


async def _resolve_default_client_type(user_id: uuid.UUID, db: AsyncSession) -> str | None:
    """Return the user's most-recently-synced client_type (plan §3.2's
    "기본 구동기 = 유저의 가장 최근 동기화 client_type"), or None if the user has
    never synced. No existing endpoint exposes this single field (checked
    `users.py`'s `_resolve_last_synced_at`, which only resolves a timestamp,
    not which client produced it) — see Task 9 report for the judgment call
    to surface it as a field on this list response rather than a dedicated
    endpoint, matching the `user_player_stats` query pattern used at
    `analysis.py:467`.
    """
    result = await db.execute(
        select(UserPlayerStats.client_type)
        .where(UserPlayerStats.user_id == user_id)
        .order_by(
            UserPlayerStats.synced_at.desc(),
            case((UserPlayerStats.client_type == "lr2", 0), else_=1),
        )
        .limit(1)
    )
    client_type = result.scalars().first()
    if client_type != "bmz":
        return client_type
    rules = await db.execute(
        select(UserScore.client_type)
        .where(UserScore.user_id == user_id, UserScore.client_type.in_(BMZ_SCORE_CLIENT_TYPES), eligible_score(UserScore))
        .order_by(UserScore.synced_at.desc(), UserScore.recorded_at.desc(), UserScore.id.desc())
        .limit(1)
    )
    return rules.scalars().first() or "bmz_beatoraja"


# ── Target user resolution ───────────────────────────────────────────────────

async def _resolve_target_user(
    user_id: uuid.UUID | None,
    current_user: User | None,
    db: AsyncSession,
) -> User:
    """Resolve whose goals are being requested.

    Mirrors `analysis.py` / `scores.py` / `rankings.py`'s helper of the same
    name: `user_id=None` means "the caller", any other id means a public
    read of that user's dashboard.
    """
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


# ── GET /goals/ ──────────────────────────────────────────────────────────────

@router.get("/")
async def list_goals(
    goal_status: Literal["active", "achieved"] = Query(default="active", alias="status"),
    user_id: uuid.UUID | None = Query(default=None, description="Target user; defaults to the caller"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """List a user's goals, filtered by status (default active).

    Goals are publicly readable so a visitor can browse another player's goal
    tab; mutation (POST / DELETE) stays owner-only. `is_owner` tells the
    frontend whether to render the create/delete affordances.
    """
    target_user = await _resolve_target_user(user_id, current_user, db)

    query = select(UserGoal).where(
        UserGoal.user_id == target_user.id,
        UserGoal.deleted_at.is_(None),
        UserGoal.status == goal_status,
    )
    if goal_status == "active":
        # Owner-defined order; goals without one fall back to recency.
        query = query.order_by(
            UserGoal.display_order.asc().nullslast(),
            UserGoal.created_at.desc(),
        )
    else:
        # The achieved tab surfaces the achievement date on each card, so
        # "most recently achieved" is the only order matching what is shown.
        query = query.order_by(
            UserGoal.achieved_recorded_at.desc().nullslast(),
            UserGoal.created_at.desc(),
        )

    result = await db.execute(query)
    goals = result.scalars().all()

    goal_dicts = await _enrich_goals(list(goals), db)
    default_client_type = await _resolve_default_client_type(target_user.id, db)

    return {
        "goals": goal_dicts,
        "default_client_type": default_client_type,
        "is_owner": current_user is not None and current_user.id == target_user.id,
        "tables": await _build_goal_tables(goal_dicts, target_user, db),
    }


# ── POST /goals/ ─────────────────────────────────────────────────────────────

@router.post("/", status_code=status.HTTP_201_CREATED)
async def create_goal(
    body: GoalCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Create a new goal after validating the target improves on the user's
    baseline (Task 8's `validate_goal_target`) and doesn't duplicate an
    existing active goal for the same target."""
    fumen: Fumen | None = None
    course: Course | None = None

    if body.goal_type == "chart":
        if not body.fumen_sha256 and not body.fumen_md5:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="chart goal requires fumen_sha256 or fumen_md5",
            )
        fumen = await _resolve_fumen(db, body.fumen_sha256, body.fumen_md5)
        # Prefer the canonical Fumen row's hashes (covers both sha256 and
        # md5) so the stored goal matches achievement candidates from either
        # client, but fall back to whatever the caller supplied if the
        # fumen isn't registered yet.
        resolved_sha256 = fumen.sha256 if fumen is not None else body.fumen_sha256
        resolved_md5 = fumen.md5 if fumen is not None else body.fumen_md5

        baseline = await compute_chart_baseline(
            db, current_user.id, body.client_type, body.fumen_sha256, body.fumen_md5
        )
    else:
        if body.course_id is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="course goal requires course_id",
            )
        course = await db.get(Course, body.course_id)
        resolved_sha256 = None
        resolved_md5 = None
        baseline = await compute_course_baseline(db, current_user.id, body.client_type, body.course_id)

    validation = validate_goal_target(
        baseline,
        target_clear_type=body.target_clear_type,
        target_min_bp=body.target_min_bp,
        target_rank=body.target_rank,
        target_rate=body.target_rate,
    )
    if not validation.ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"errors": validation.errors, "improved_metrics": validation.improved_metrics},
        )

    # Application-level duplicate-active-goal check (friendlier than a raw
    # DB constraint violation) — mirrors the partial unique indexes exactly
    # (COALESCE(...,'') pairing for chart, plain equality for course).
    dup_query = select(UserGoal.goal_id).where(
        UserGoal.user_id == current_user.id,
        UserGoal.client_type == body.client_type,
        UserGoal.goal_type == body.goal_type,
        UserGoal.status == "active",
        UserGoal.deleted_at.is_(None),
    )
    if body.goal_type == "chart":
        dup_query = dup_query.where(
            UserGoal.table_slug == body.table_slug,
            (UserGoal.fumen_sha256 == resolved_sha256) if resolved_sha256 else UserGoal.fumen_sha256.is_(None),
            (UserGoal.fumen_md5 == resolved_md5) if resolved_md5 else UserGoal.fumen_md5.is_(None),
        )
    else:
        dup_query = dup_query.where(UserGoal.course_id == body.course_id)

    if (await db.execute(dup_query)).first() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An active goal already exists for this target",
        )

    level = None
    if body.goal_type == "chart" and fumen is not None:
        level = await _resolve_level_for_table(db, fumen.fumen_id, body.table_slug)

    projected_rating = None
    if body.goal_type == "chart":
        projected_rating = _compute_projected_rating(
            table_slug=body.table_slug,
            level=level,
            baseline=baseline,
            target_clear_type=body.target_clear_type,
            target_min_bp=body.target_min_bp,
            target_rank=body.target_rank,
            target_rate=body.target_rate,
        )

    # New goals appear at the top of the active list, matching the pre-
    # display_order behaviour (created_at DESC). Negative values accumulate
    # only until the next PUT /goals/reorder renumbers the list 0..n-1.
    min_order = await db.scalar(
        select(func.min(UserGoal.display_order)).where(
            UserGoal.user_id == current_user.id,
            UserGoal.deleted_at.is_(None),
            UserGoal.status == "active",
        )
    )
    next_display_order = 0 if min_order is None else min_order - 1

    goal = UserGoal(
        goal_id=uuid.uuid4(),
        user_id=current_user.id,
        goal_type=body.goal_type,
        client_type=body.client_type,
        table_slug=body.table_slug if body.goal_type == "chart" else None,
        fumen_sha256=resolved_sha256,
        fumen_md5=resolved_md5,
        course_id=body.course_id if body.goal_type == "course" else None,
        course_md5_list=(course.md5_list if course is not None else None),
        target_clear_type=body.target_clear_type,
        target_min_bp=body.target_min_bp,
        target_rank=body.target_rank,
        target_rate=body.target_rate,
        projected_rating=projected_rating,
        comment=body.comment,
        status="active",
        baseline_snapshot=asdict(baseline),
        display_order=next_display_order,
    )
    db.add(goal)
    try:
        await db.commit()
    except IntegrityError:
        # Backstop for a race between the pre-check above and the insert
        # (e.g. two concurrent requests) — the partial unique index still
        # protects correctness; convert its raw violation into the same
        # friendly 409 the pre-check would have returned.
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An active goal already exists for this target",
        ) from None
    await db.refresh(goal)

    return await _enrich_goal(goal, db)


# ── PUT /goals/reorder ───────────────────────────────────────────────────────

@router.put("/reorder", response_model=MessageResponse)
async def reorder_goals(
    body: GoalReorderRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MessageResponse:
    """Renumber the caller's active goals to match the given order.

    IDs that are not the caller's own live active goals are ignored rather
    than rejected — a stale client list (a goal achieved or deleted in
    another tab) should still reorder everything else instead of failing.
    """
    result = await db.execute(
        select(UserGoal).where(
            UserGoal.user_id == current_user.id,
            UserGoal.deleted_at.is_(None),
            UserGoal.status == "active",
        )
    )
    goals: dict[uuid.UUID, UserGoal] = {goal.goal_id: goal for goal in result.scalars().all()}

    for order, goal_id in enumerate(body.goal_ids):
        goal = goals.get(goal_id)
        if goal is not None:
            goal.display_order = order

    await db.commit()
    return MessageResponse(message="Goals reordered")


# ── DELETE /goals/{goal_id} ──────────────────────────────────────────────────

@router.delete("/{goal_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_goal(
    goal_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Soft-delete a goal (active or achieved) owned by the current user.

    Sets `deleted_at` rather than physically deleting the row per plan
    §3.7's last bullet — goals remain available for audit/history.
    """
    result = await db.execute(
        select(UserGoal).where(
            UserGoal.goal_id == goal_id,
            UserGoal.user_id == current_user.id,
            UserGoal.deleted_at.is_(None),
        )
    )
    goal = result.scalar_one_or_none()
    if goal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Goal not found")

    goal.deleted_at = datetime.now(UTC)
    await db.commit()


# ── GET /goals/achievements ──────────────────────────────────────────────────

@router.get("/achievements")
async def list_goal_achievements(
    date: date = Query(..., description="YYYY-MM-DD, matched against achieved_recorded_at's date"),
    user_id: uuid.UUID | None = Query(default=None, description="Target user; defaults to the caller"),
    current_user: User | None = Depends(get_current_user_optional),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return goals achieved on the given calendar date, for the day-detail
    page's "goals achieved" sections (DayStatSheet and the update-detail tab).

    Publicly readable for the same reason as `list_goals`.

    Uses `func.date(...)` rather than `cast(..., Date)` — both Postgres and
    SQLite provide a `date()` function that extracts the calendar date from
    a timestamp/text value; `CAST(... AS DATE)` is unreliable on SQLite
    because "DATE" isn't a recognized type-affinity keyword there, so the
    cast falls back to NUMERIC affinity and silently mis-parses the value.
    """
    target_user = await _resolve_target_user(user_id, current_user, db)

    result = await db.execute(
        select(UserGoal)
        .where(
            UserGoal.user_id == target_user.id,
            UserGoal.deleted_at.is_(None),
            UserGoal.status == "achieved",
            _goal_achieved_recorded_date_filter(date),
        )
        .order_by(UserGoal.achieved_recorded_at.desc())
    )
    goals = result.scalars().all()

    return {
        "goals": await _enrich_goals(list(goals), db),
        "is_owner": current_user is not None and current_user.id == target_user.id,
    }

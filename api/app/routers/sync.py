"""Local agent synchronization endpoints."""
import asyncio
import logging
from datetime import UTC, datetime
from datetime import date as date_cls
from types import SimpleNamespace
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, field_validator
from sqlalchemy import Date, cast, func, literal, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import get_current_user
from app.models.course import Course
from app.models.fumen import Fumen
from app.models.goal import UserGoal
from app.models.score import UserPlayerStats, UserScore
from app.models.user import User
from app.services.goal_evaluator import (
    GoalAchievementCandidate,
    evaluate_and_mark_achieved,
)
from app.services.ranking_content import record_fumen_tables
from app.services.recalc_generation import finalize, mark_dirty
from app.services.score_row_detail import match_course_from_hash
from app.utils.client_types import (
    SCORE_CLIENT_TYPES,
    STATS_CLIENT_TYPES,
    eligible_score,
    is_bmz,
    is_eligible_score,
    judgment_family,
    score_event_sort_key,
)
from app.utils.score_rank import rank_from_exscore, rate_from_exscore
from app.utils.timing import StepTimer, log_timing

router = APIRouter(prefix="/sync", tags=["sync"])
logger = logging.getLogger(__name__)


def _queue_ranking_recalculation(user_id) -> None:
    """Dispatch a committed ranking request without failing a successful sync."""
    try:
        from app.tasks.ranking_calculator import recalculate_user_rankings
        recalculate_user_rankings.delay(str(user_id))
    except Exception:
        logger.warning("Failed to dispatch ranking recalculation", exc_info=True)


# Bound concurrent broker attempts. Dropped wakeups remain durable for the reconciler.
_READ_WAKEUP_TASKS: set[asyncio.Task] = set()
_MAX_READ_WAKEUPS = 32


def _dispatch_off_loop(function, *args) -> None:
    """Run a broker wakeup in a thread, bounded, without awaiting it.

    Callers must have committed the durable work first: a dropped or failed
    wakeup is recovered by the corresponding reconciler/beat task.
    """
    if len(_READ_WAKEUP_TASKS) >= _MAX_READ_WAKEUPS:
        return
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    _READ_WAKEUP_TASKS.add(task)
    task.add_done_callback(_READ_WAKEUP_TASKS.discard)


def _schedule_ranking_recalculation(user_id) -> None:
    """Dispatch read-side wakeups off the event loop without waiting for Redis."""
    _dispatch_off_loop(_queue_ranking_recalculation, user_id)


def _queue_popularity_refresh(fumen_ids: list[str]) -> None:
    """Wake the popularity worker; dirty rows are already committed."""
    try:
        from app.tasks.fumen_popularity import (
            refresh_fumen_popularity_windows_for_fumens_task,
        )

        refresh_fumen_popularity_windows_for_fumens_task.delay(fumen_ids)
    except Exception:
        logger.warning(
            "Failed to queue fumens for popularity refresh; counts will catch up later",
            exc_info=True,
        )


class _RankingScope:
    """Collect the ranking scope of score rows changed in one sync transaction.

    The dirty date covers the old and new effective time of every touched row
    and every BMZ ``bmz_state_history`` time involved in event expansion. Table
    scope covers both the touched rows' old/new fumens and every fumen matched
    by the item hashes. Anything unknown falls back to a full rebuild.
    """

    def __init__(self) -> None:
        self.row_ids: set[Any] = set()
        self.old_times: list[datetime] = []
        self.fumen_ids: set[Any] = set()
        self.sha256s: set[str] = set()
        self.md5s: set[str] = set()
        self.changed = False
        self.force_full = False

    def touch(self, row_id: Any, item: Any, *, old: Any = None) -> None:
        """Record a written chart row; ``old`` is its pre-update stored state."""
        self.changed = True
        if row_id is not None:
            self.row_ids.add(row_id)
        if item is not None:
            if item.fumen_sha256:
                self.sha256s.add(item.fumen_sha256)
            if item.fumen_md5:
                self.md5s.add(item.fumen_md5)
        if old is not None:
            effective = old.recorded_at or old.synced_at
            if effective is None:
                self.force_full = True
            else:
                self.old_times.append(effective)
            if item is not None and is_bmz(item.client_type):
                times = _bmz_history_times(old.options)
                if times is None:
                    self.force_full = True
                else:
                    self.old_times.extend(times)
            if old.fumen_id is not None:
                self.fumen_ids.add(old.fumen_id)

    def touch_course(self) -> None:
        """Courses do not belong to chart tables; dan titles are always rechecked."""
        self.changed = True

    async def mark(self, db: AsyncSession, user_id: Any) -> None:
        """Persist the merged scope with the generation increment."""
        if not self.changed:
            return
        if self.force_full:
            await mark_dirty(db, user_id, None, None)
            return
        earliest_times = list(self.old_times)
        fumen_ids = set(self.fumen_ids)
        if self.row_ids:
            # BMZ history is client evidence: only numeric in-range ``at`` values are
            # trusted as times. Anything else cannot bound the dirty date, so the
            # scope widens to a full rebuild instead of failing the whole batch.
            row = (await db.execute(text("""
                WITH history AS (
                    SELECT us.id, entry,
                           -- CASE fixes evaluation order: the cast only sees JSON numbers.
                           CASE WHEN jsonb_typeof(entry) = 'object' AND jsonb_typeof(entry->'at') = 'number'
                                THEN (entry->>'at')::numeric BETWEEN :min_epoch AND :max_epoch
                                ELSE false END AS valid
                    FROM user_scores us
                    CROSS JOIN LATERAL jsonb_array_elements(
                        CASE WHEN us.client_type LIKE 'bmz_%'
                                  AND jsonb_typeof(us.options->'bmz_state_history') = 'array'
                             THEN us.options->'bmz_state_history' ELSE '[]'::jsonb END
                    ) AS entry
                    WHERE us.id = ANY(:ids)
                )
                SELECT
                    MIN(LEAST(
                        COALESCE(us.recorded_at, us.synced_at),
                        (SELECT MIN(to_timestamp(CASE WHEN h.valid THEN (h.entry->>'at')::double precision END))
                         FROM history h WHERE h.id = us.id)
                    )) AS earliest,
                    BOOL_OR(COALESCE(us.recorded_at, us.synced_at) IS NULL) AS undated,
                    EXISTS (SELECT 1 FROM history h WHERE NOT h.valid) AS malformed,
                    ARRAY_AGG(DISTINCT us.fumen_id) FILTER (WHERE us.fumen_id IS NOT NULL) AS fumen_ids
                FROM user_scores us
                WHERE us.id = ANY(:ids)
            """), {"ids": list(self.row_ids), "min_epoch": _MIN_EPOCH, "max_epoch": _MAX_EPOCH})).one()
            if row.undated or row.malformed or (row.earliest is None and not earliest_times):
                await mark_dirty(db, user_id, None, None)
                return
            if row.earliest is not None:
                earliest_times.append(row.earliest)
            fumen_ids.update(row.fumen_ids or [])
        if not earliest_times:
            # Only course rows changed: republish so dan titles are rechecked.
            await mark_dirty(db, user_id, None, set())
            return
        from app.services.ranking_content import fumen_table_ids

        table_ids = await fumen_table_ids(db, fumen_ids)
        if self.sha256s or self.md5s:
            result = await db.execute(text("""
                SELECT DISTINCT fte.table_id
                FROM fumen_table_entries fte
                JOIN fumens f ON f.fumen_id = fte.fumen_id
                WHERE f.sha256 = ANY(CAST(:sha AS text[])) OR f.md5 = ANY(CAST(:md5 AS text[]))
            """), {"sha": sorted(self.sha256s), "md5": sorted(self.md5s)})
            table_ids.update(result.scalars().all())
        dirty_from = min(_utc_date(value) for value in earliest_times)
        await mark_dirty(db, user_id, dirty_from, table_ids)


def _utc_date(value: datetime) -> date_cls:
    """Return the UTC calendar date used by derived effective dates."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).date()


# Python datetime range (years 1..9999) in UTC epoch seconds.
_MIN_EPOCH = -62135596800
_MAX_EPOCH = 253402300799


def _bmz_history_times(options: dict | None) -> list[datetime] | None:
    """Return the times of later accepted BMZ states embedded in a row.

    ``None`` means an entry has no usable time, so the dirty date is unknown.
    """
    history = (options or {}).get("bmz_state_history")
    if not isinstance(history, list):
        return []
    times: list[datetime] = []
    for entry in history:
        at = entry.get("at") if isinstance(entry, dict) else None
        if isinstance(at, bool) or not isinstance(at, int | float) or not _MIN_EPOCH <= at <= _MAX_EPOCH:
            return None
        times.append(datetime.fromtimestamp(at, UTC))
    return times


def _compute_score_fields(
    client_type: str,
    judgments: dict | None,
    notes: int | None,
) -> tuple[int | None, float | None, str | None]:
    """Compute exscore, rate (%), and rank from judgments and note count."""
    if not judgments or not notes:
        return None, None, None
    if client_type == "lr2":
        exscore = judgments.get("perfect", 0) * 2 + judgments.get("great", 0)
    elif judgment_family(client_type) == "beatoraja":
        exscore = (
            (judgments.get("epg", 0) + judgments.get("lpg", 0)) * 2
            + judgments.get("egr", 0)
            + judgments.get("lgr", 0)
        )
    else:
        return None, None, None
    max_ex = notes * 2
    if max_ex <= 0:
        return exscore, None, None
    rate = rate_from_exscore(exscore, notes)
    rank = rank_from_exscore(exscore, notes)
    return exscore, rate, rank


# Keys older clients may still send; they are never stored.
_OBSOLETE_OPTION_KEYS = frozenset({"bmz_evidence"})


def _without_obsolete_options(options: dict[str, Any] | None) -> dict[str, Any] | None:
    """Return options without retired keys, whatever their values."""
    if options is None:
        return None
    return {key: value for key, value in options.items() if key not in _OBSOLETE_OPTION_KEYS}


class ScoreSyncItem(BaseModel):
    scorehash: str | None = None
    fumen_sha256: str | None = None
    fumen_md5: str | None = None
    fumen_hash_others: str | None = None  # course records
    client_type: str  # lr2 / beatoraja / qwilight
    clear_type: int | None = None
    notes: int | None = None
    exscore: int | None = None  # pre-computed exscore (e.g. from scorelog.db)
    max_combo: int | None = None
    min_bp: int | None = None
    judgments: dict[str, Any] | None = None
    options: dict[str, Any] | None = None
    play_count: int | None = None
    clear_count: int | None = None
    recorded_at: datetime | None = None
    song_hashes: list[dict[str, Any]] = []  # for course definition

    @field_validator("options")
    @classmethod
    def _discard_obsolete_options(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        """Drop retired option keys before any value can be persisted."""
        return _without_obsolete_options(value)


class PlayerStats(BaseModel):
    client_type: str
    playcount: int | None = None
    clearcount: int | None = None
    playtime: int | None = None
    judgments: dict[str, Any] | None = None


class SyncRequest(BaseModel):
    scores: list[ScoreSyncItem] = []
    player_stats: list[PlayerStats] = []
    is_final_batch: bool = True
    has_previous_score_changes: bool = False
    # Client fingerprint protocol 1: request explicit per-item cacheability acks.
    fingerprint_ack: bool = False


class SyncResponse(BaseModel):
    synced_scores: int
    inserted_scores: int = 0
    skipped_scores: int = 0
    metadata_updated: int = 0
    has_event_metadata_changes: bool = False
    errors: list[str] = []
    debug_updates: list[dict] = []
    # Indices into the request's ``scores`` whose resend has no pending server-side
    # repair and may be skipped by a fingerprinting client. Absent unless requested.
    cacheable_indices: list[int] | None = None


FINGERPRINT_PROTOCOL = 1


async def _cacheable_indices(
    db: AsyncSession, payload: "SyncRequest", resolved: dict[int, Any], failed: set[int],
) -> list[int] | None:
    """Acknowledge only items whose unchanged resend cannot repair anything.

    Courses (server-derived notes/rate/rank, hash healing) and BMZ rows (own
    checkpoint) are never cacheable. A chart qualifies only when it was
    processed without error, resolved to a fumen, and that fumen holds every
    hash the item carries, so later sha256 backfill, fumen_id fill and pairing
    repairs cannot depend on this resend. Items the server never stores
    (unplayed/misclassified) are cacheable: their resend is always skipped.
    """
    from app.core.config import settings

    if not payload.fingerprint_ack or not settings.SYNC_FINGERPRINT_ENABLED:
        return None
    fumen_ids = sorted({str(value) for value in resolved.values() if value is not None})
    fumens: dict[str, Any] = {}
    if fumen_ids:
        rows = await db.execute(
            select(Fumen.fumen_id, Fumen.sha256, Fumen.md5).where(Fumen.fumen_id.in_(fumen_ids))
        )
        fumens = {str(row.fumen_id): row for row in rows}
    indices: list[int] = []
    for index, item in enumerate(payload.scores):
        if item.fumen_hash_others or item.client_type not in SCORE_CLIENT_TYPES or is_bmz(item.client_type):
            continue
        if not _is_syncable_score(item):
            indices.append(index)
            continue
        fumen = fumens.get(str(resolved.get(index))) if resolved.get(index) is not None else None
        if index in failed or fumen is None:
            continue
        if item.fumen_sha256 and fumen.sha256 != item.fumen_sha256:
            continue
        if item.fumen_md5 and fumen.md5 != item.fumen_md5:
            continue
        indices.append(index)
    return indices


LR2_JUDGMENT_KEYS = ("perfect", "great", "good", "bad", "poor")


def _score_best_key(
    fumen_sha256: str | None,
    fumen_md5: str | None,
    fumen_hash_others: str | None,
    client_type: str,
) -> tuple[str | None, str | None, str | None, str]:
    """Return the canonical key used for per-chart best lookups."""
    if fumen_sha256:
        return (fumen_sha256, None, None, client_type)
    if fumen_md5:
        return (None, fumen_md5, None, client_type)
    return (None, None, fumen_hash_others, client_type)


def _is_misclassified_lr2_record(item: ScoreSyncItem) -> bool:
    """Return True for Beatoraja score rows that legacy clients sent as LR2."""
    if item.client_type != "lr2" or item.recorded_at is None or item.judgments is None:
        return False
    return all(item.judgments.get(key, 0) == 0 for key in LR2_JUDGMENT_KEYS)


def _is_syncable_score(item: ScoreSyncItem) -> bool:
    """Return whether a score item should enter the server-side upsert path."""
    return item.clear_type != 0 and not _is_misclassified_lr2_record(item)


def _should_enqueue_ranking_recalculation(
    payload: SyncRequest,
    synced_scores: int,
    inserted_scores: int,
) -> bool:
    """Return whether this sync request should trigger user ranking recalculation."""
    return payload.is_final_batch and (
        payload.has_previous_score_changes
        or synced_scores > 0
        or inserted_scores > 0
    )


def _dialect_name(db: AsyncSession) -> str:
    """Return the bound DB dialect name, defaulting to PostgreSQL."""
    get_bind = getattr(db, "get_bind", None)
    if get_bind is None:
        return "unknown"
    bind = get_bind()
    return bind.dialect.name if bind is not None else "unknown"


# ── Best-value helpers ────────────────────────────────────────────────────────

def _fumen_key(item: ScoreSyncItem) -> tuple[str | None, str | None, str | None]:
    """Return (sha256, md5, hash_others) key for grouping."""
    return (item.fumen_sha256, item.fumen_md5, item.fumen_hash_others)


ScorehashIdentityKey = tuple[str, str, str | None, str | None, str | None]


def _scorehash_identity_key(item: ScoreSyncItem) -> ScorehashIdentityKey | None:
    """Return the scorehash dedup key, including fumen identity."""
    if item.scorehash is None:
        return None
    return (
        item.scorehash,
        item.client_type,
        item.fumen_sha256,
        item.fumen_md5,
        item.fumen_hash_others,
    )


def _scorehash_conflict_index_elements() -> list[Any]:
    """Return the PostgreSQL ON CONFLICT target for scorehash deduplication."""
    return [
        "scorehash",
        "user_id",
        "client_type",
        text("COALESCE(fumen_sha256, '')"),
        text("COALESCE(fumen_md5, '')"),
        text("COALESCE(fumen_hash_others, '')"),
    ]


async def _resolve_fumen_id_map(
    db: AsyncSession,
    sha256s: set[str],
    md5s: set[str],
) -> dict[tuple[str | None, str | None], Any]:
    """Resolve incoming fumen hashes to registered fumen_id values in bulk."""
    conditions = []
    if sha256s:
        conditions.append(Fumen.sha256.in_(sha256s))
    if md5s:
        conditions.append(Fumen.md5.in_(md5s))
    if not conditions:
        return {}

    combined = conditions[0]
    for condition in conditions[1:]:
        combined = combined | condition

    result = await db.execute(select(Fumen.fumen_id, Fumen.sha256, Fumen.md5).where(combined))
    out: dict[tuple[str | None, str | None], Any] = {}
    for row in result.all():
        if row.sha256:
            out[(row.sha256, None)] = row.fumen_id
        if row.md5:
            out[(None, row.md5)] = row.fumen_id
    return out


async def _resolve_course_notes_map(
    items: list[ScoreSyncItem],
    db: AsyncSession,
) -> dict[str, int]:
    """Resolve course hash -> summed member notes from incoming course song hashes."""
    course_items = [item for item in items if item.fumen_hash_others and item.song_hashes]
    md5s = {
        str(song_hash.get("song_md5"))
        for item in course_items
        for song_hash in item.song_hashes
        if song_hash.get("song_md5")
    }
    sha256s = {
        str(song_hash.get("song_sha256"))
        for item in course_items
        for song_hash in item.song_hashes
        if song_hash.get("song_sha256")
    }
    if not md5s and not sha256s:
        return {}

    conditions = []
    if md5s:
        conditions.append(Fumen.md5.in_(md5s))
    if sha256s:
        conditions.append(Fumen.sha256.in_(sha256s))
    combined = conditions[0]
    for condition in conditions[1:]:
        combined = combined | condition

    result = await db.execute(select(Fumen.md5, Fumen.sha256, Fumen.notes_total).where(combined))
    notes_by_md5: dict[str, int] = {}
    notes_by_sha256: dict[str, int] = {}
    for row in result.all():
        if row.notes_total is None:
            continue
        if row.md5:
            notes_by_md5[row.md5] = int(row.notes_total)
        if row.sha256:
            notes_by_sha256[row.sha256] = int(row.notes_total)

    out: dict[str, int] = {}
    for item in course_items:
        md5_values = [
            notes_by_md5.get(str(song_hash.get("song_md5")))
            for song_hash in item.song_hashes
            if song_hash.get("song_md5")
        ]
        sha256_values = [
            notes_by_sha256.get(str(song_hash.get("song_sha256")))
            for song_hash in item.song_hashes
            if song_hash.get("song_sha256")
        ]
        values = sha256_values or md5_values
        if values and len(values) == len(item.song_hashes) and all(value is not None for value in values):
            out[item.fumen_hash_others or ""] = sum(int(value or 0) for value in values)
    return out


async def _fetch_current_bests(
    user_id: Any,
    sha256s: set[str],
    md5s: set[str],
    hash_others: set[str],
    client_types: set[str],
    db: AsyncSession,
) -> dict[tuple, dict[str, Any]]:
    """Bulk-fetch per-field best values for the given fumen hashes.

    Returns a dict keyed by canonical fumen identity + client_type
    with values: {clear_type, exscore, min_bp, max_combo, play_count}.
    Aggregates in Python after fetching all rows for the target hashes.
    """
    bests: dict[tuple, dict[str, Any]] = {}

    conditions = []
    if sha256s:
        conditions.append(
            (UserScore.fumen_sha256.in_(sha256s)) & (UserScore.fumen_sha256.isnot(None))
        )
    if md5s:
        conditions.append(
            (UserScore.fumen_md5.in_(md5s)) & (UserScore.fumen_md5.isnot(None)) &
            UserScore.fumen_sha256.is_(None)
        )
    if hash_others:
        conditions.append(
            (UserScore.fumen_hash_others.in_(hash_others)) & (UserScore.fumen_hash_others.isnot(None))
        )

    if not conditions:
        return bests

    combined = conditions[0]
    for c in conditions[1:]:
        combined = combined | c

    result = await db.execute(
        select(UserScore).where(
            UserScore.user_id == user_id,
            UserScore.client_type.in_(client_types),
            combined,
        )
    )
    rows = result.scalars().all()

    for row in rows:
        key = _score_best_key(row.fumen_sha256, row.fumen_md5, row.fumen_hash_others, row.client_type)
        if key not in bests:
            bests[key] = {
                "clear_type": None,
                "exscore": None,
                "min_bp": None,
                "max_combo": None,
                "play_count": None,
                "_latest_row_id": None,
                "_latest_recorded_at": None,
                "_latest_synced_at": None,
                "_latest_sort_key": None,
                "_latest_judgments": None,
                "_latest_options": None,
                "_latest_clear_count": None,
                "_latest_scorehash": None,
                "_latest_fumen_id": None,
            }
        entry = bests[key]
        if is_bmz(row.client_type) and row.scorehash:
            # Excluded rows stay addressable for exact-scorehash metadata repair.
            entry.setdefault("_bmz_rows_by_scorehash", {})[_scorehash_identity_key(row)] = row
        if not is_eligible_score(row.client_type, row.options):
            continue
        if row.clear_type is not None and (entry["clear_type"] is None or row.clear_type > entry["clear_type"]):
            entry["clear_type"] = row.clear_type
        if row.exscore is not None and (entry["exscore"] is None or row.exscore > entry["exscore"]):
            entry["exscore"] = row.exscore
        if row.min_bp is not None and (entry["min_bp"] is None or row.min_bp < entry["min_bp"]):
            entry["min_bp"] = row.min_bp
        if row.max_combo is not None and (entry["max_combo"] is None or row.max_combo > entry["max_combo"]):
            entry["max_combo"] = row.max_combo
        if row.play_count is not None and (entry["play_count"] is None or row.play_count > entry["play_count"]):
            entry["play_count"] = row.play_count
        # Track metadata from the latest effective row. LR2 rows often have no
        # recorded_at, so synced_at provides a stable fallback for repeat syncs.
        sort_key = (*score_event_sort_key(row.recorded_at, row.synced_at, row.options), str(row.id))
        if entry["_latest_sort_key"] is None or sort_key > entry["_latest_sort_key"]:
            entry["_latest_recorded_at"] = row.recorded_at
            entry["_latest_synced_at"] = row.synced_at
            entry["_latest_sort_key"] = sort_key
            entry["_latest_row_id"] = row.id
            entry["_latest_judgments"] = row.judgments
            entry["_latest_options"] = row.options
            entry["_latest_clear_count"] = row.clear_count
            entry["_latest_scorehash"] = row.scorehash
            entry["_latest_fumen_id"] = row.fumen_id

    return bests


async def _fetch_existing_scorehashes(
    user_id: Any,
    scorehashes: set[str],
    client_types: set[str],
    db: AsyncSession,
) -> set[ScorehashIdentityKey]:
    """Return existing scorehash identity keys for conflict-counting."""
    if not scorehashes or not client_types:
        return set()
    result = await db.execute(
        select(
            UserScore.scorehash,
            UserScore.client_type,
            UserScore.fumen_sha256,
            UserScore.fumen_md5,
            UserScore.fumen_hash_others,
        ).where(
            UserScore.user_id == user_id,
            UserScore.scorehash.in_(scorehashes),
            UserScore.client_type.in_(client_types),
        )
    )
    return {
        (row.scorehash, row.client_type, row.fumen_sha256, row.fumen_md5, row.fumen_hash_others)
        for row in result.all()
        if row.scorehash
    }


# ── Same-day merge helpers ─────────────────────────────────────────────────────

def _pick(a: Any, b: Any, *, higher_better: bool) -> Any:
    """Return the better of two nullable values (None treated as worst)."""
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b) if higher_better else min(a, b)


def _merge_into_existing(
    existing: UserScore,
    item: "ScoreSyncItem",
    new_exscore: int | None,
    new_rate: float | None,
    new_rank: str | None,
) -> dict[str, Any]:
    """Return UPDATE kwargs that merge item into existing row, keeping best per field.

    Performance fields (clear_type/exscore/min_bp/max_combo/play_count) each
    take the better value independently.  recorded_at takes the later timestamp.
    judgments/options/scorehash/clear_count come from whichever side has the
    later recorded_at.
    """
    merged_clear_type = _pick(item.clear_type, existing.clear_type, higher_better=True)
    merged_exscore = _pick(new_exscore, existing.exscore, higher_better=True)
    merged_min_bp = _pick(item.min_bp, existing.min_bp, higher_better=False)
    merged_max_combo = _pick(item.max_combo, existing.max_combo, higher_better=True)
    merged_play_count = _pick(item.play_count, existing.play_count, higher_better=True)

    # recorded_at: take the later timestamp
    item_ts = item.recorded_at
    existing_ts = existing.recorded_at
    if item_ts is not None and existing_ts is not None:
        use_new_side = item_ts >= existing_ts
    elif item_ts is not None:
        use_new_side = True
    else:
        use_new_side = False
    merged_recorded_at = item_ts if use_new_side else existing_ts

    # rate/rank follow merged_exscore source
    if merged_exscore == new_exscore and new_exscore is not None:
        merged_rate, merged_rank = new_rate, new_rank
    else:
        merged_rate, merged_rank = existing.rate, existing.rank

    # judgments/options/scorehash/clear_count: take from later recorded_at side
    if use_new_side:
        merged_judgments = item.judgments
        merged_options = item.options
        merged_scorehash = item.scorehash
        merged_clear_count = item.clear_count
    else:
        merged_judgments = existing.judgments
        merged_options = existing.options
        merged_scorehash = existing.scorehash
        merged_clear_count = existing.clear_count

    return {
        "clear_type": merged_clear_type,
        "exscore": merged_exscore,
        "rate": merged_rate,
        "rank": merged_rank,
        "min_bp": merged_min_bp,
        "max_combo": merged_max_combo,
        "play_count": merged_play_count,
        "clear_count": merged_clear_count,
        "judgments": merged_judgments,
        "options": merged_options,
        "scorehash": merged_scorehash,
        "recorded_at": merged_recorded_at,
    }


def _same_day_merge_changes(existing: UserScore, merged: dict[str, Any], fumen_id: Any | None) -> dict[str, Any]:
    """Return only same-day merge fields whose stored value would actually change."""
    update_vals = {
        field: value
        for field, value in merged.items()
        if getattr(existing, field) != value
    }
    if fumen_id is not None and existing.fumen_id is None:
        update_vals["fumen_id"] = fumen_id
    return update_vals


async def _fetch_same_day_rows(
    user_id: Any,
    sha256s: set[str],
    md5s: set[str],
    dates: set[date_cls],
    db: AsyncSession,
) -> dict[tuple, UserScore]:
    """Batch-fetch existing fumen rows that fall on any of the given UTC dates.

    Returns {(sha256_or_md5, client_type, utc_date): UserScore}.
    When multiple rows share the same key, the one with the latest recorded_at
    is kept (will be further merged at insert time).
    """
    result_map: dict[tuple, UserScore] = {}
    if not dates or not (sha256s or md5s):
        return result_map

    conds = []
    if sha256s:
        conds.append(
            UserScore.fumen_sha256.in_(sha256s) & UserScore.fumen_sha256.isnot(None)
        )
    if md5s:
        conds.append(
            UserScore.fumen_md5.in_(md5s)
            & UserScore.fumen_md5.isnot(None)
            & UserScore.fumen_sha256.is_(None)
        )
    combined = conds[0]
    for c in conds[1:]:
        combined = combined | c

    rows_result = await db.execute(
        select(UserScore).where(
            UserScore.user_id == user_id,
            UserScore.fumen_hash_others.is_(None),
            combined,
            cast(func.timezone("UTC", UserScore.recorded_at), Date).in_([literal(d, Date) for d in dates]),
        )
    )
    for row in rows_result.scalars().all():
        if row.recorded_at is None or not is_eligible_score(row.client_type, row.options):
            continue
        d = row.recorded_at.date()
        hash_key = row.fumen_sha256 or row.fumen_md5
        k = (hash_key, row.client_type, d)
        existing = result_map.get(k)
        if existing is None or score_event_sort_key(row.recorded_at, row.synced_at, row.options) > score_event_sort_key(existing.recorded_at, existing.synced_at, existing.options):
            result_map[k] = row
    return result_map


# Options describing the play itself; the rest follow the winning EX record.
_BMZ_CONTRACT_KEYS = (
    "bmz_import_only", "bmz_event_order", "bmz_baseline", "bmz_native_best",
    "bmz_event_state", "bmz_state_history", "bmz_revision", "source_kinds", "imported_play_count",
    "battle_best",
)


def _bmz_revision(options: dict | None) -> tuple[int, ...]:
    """Return a payload's chart-and-rule source revision, ordered oldest first."""
    return tuple((options or {}).get("bmz_revision") or (0, 0))


def _affects_bmz_events(existing: UserScore, changes: dict[str, Any]) -> bool:
    """Return whether a refresh changes anything beyond the source revision."""
    if set(changes) != {"options"}:
        return True
    before, after = (
        {key: value for key, value in (options or {}).items() if key != "bmz_revision"}
        for options in (existing.options, changes["options"])
    )
    return before != after


def _refresh_bmz_play(
    existing: UserScore,
    item: "ScoreSyncItem",
    exscore: int | None,
    rate: float | None,
    rank: str | None,
) -> dict[str, Any]:
    """Return changes refreshing the stored row of an already synchronized play.

    Performance only ever improves. Play evidence is replaced by the payload of
    an equal or newer source revision, even when it narrows this play (a
    backdated record can split a same-day group); older revisions change nothing.
    """
    if _bmz_revision(item.options) < _bmz_revision(existing.options):
        return {}
    incoming_wins = exscore is not None and (existing.exscore is None or exscore >= existing.exscore)
    values: dict[str, Any] = {
        "clear_type": _pick(item.clear_type, existing.clear_type, higher_better=True),
        "exscore": _pick(exscore, existing.exscore, higher_better=True),
        "min_bp": _pick(item.min_bp, existing.min_bp, higher_better=False),
        "max_combo": _pick(item.max_combo, existing.max_combo, higher_better=True),
        "play_count": _pick(item.play_count, existing.play_count, higher_better=True),
        "clear_count": _pick(item.clear_count, existing.clear_count, higher_better=True),
    }
    if incoming_wins:
        values.update(rate=rate, rank=rank, judgments=item.judgments)
    base = (item.options if incoming_wins else _without_obsolete_options(existing.options)) or {}
    options = {key: value for key, value in base.items() if key not in _BMZ_CONTRACT_KEYS}
    options.update({key: value for key, value in (item.options or {}).items() if key in _BMZ_CONTRACT_KEYS})
    claimed = {"clear_type": item.clear_type, "exscore": exscore, "min_bp": item.min_bp, "max_combo": item.max_combo}
    if "bmz_event_state" not in options and any(values[key] != value for key, value in claimed.items()):
        # A kept better value must not become part of the play.
        options["bmz_event_state"] = {
            **claimed, "notes": item.notes, "play_count": item.play_count, "clear_count": item.clear_count,
        }
    # A row without metadata stays NULL instead of turning into an empty object.
    values["options"] = options if options or existing.options else existing.options
    changes = {field: value for field, value in values.items() if getattr(existing, field) != value}
    if item.recorded_at and (
        existing.recorded_at is None
        or score_event_sort_key(item.recorded_at, None, None) != score_event_sort_key(existing.recorded_at, None, None)
    ):
        changes["recorded_at"] = item.recorded_at
    return changes


def _goal_event_fields(item: ScoreSyncItem, rate: float | None, rank: str | None) -> dict[str, Any]:
    """Use actual BMZ native-segment performance instead of the accepted cumulative best."""
    if not is_bmz(item.client_type):
        return {"clear_type": item.clear_type, "min_bp": item.min_bp, "rate": rate, "rank": rank}
    native = (item.options or {}).get("bmz_native_best")
    if not isinstance(native, dict):
        # Without play evidence, inherited cumulative values cannot be credited to a play.
        return dict.fromkeys(("clear_type", "min_bp", "rate", "rank"))
    notes = native.get("notes")
    native_exscore, native_rate, native_rank = _compute_score_fields(item.client_type, native.get("judgments"), notes)
    if native_exscore is None and native.get("exscore") is not None and notes:
        native_rate = rate_from_exscore(native["exscore"], notes)
        native_rank = rank_from_exscore(native["exscore"], notes)
    return {"clear_type": native.get("clear_type"), "min_bp": native.get("min_bp"), "rate": native_rate, "rank": native_rank}


def _is_improvement(
    item: ScoreSyncItem,
    exscore: int | None,
    best: dict[str, Any] | None,
) -> bool:
    """Return True if the new score strictly improves at least one tracked field over current bests.

    All comparisons are strict (>, <) so that unchanged records on re-sync are not inserted again.
    play_count uses strict > as it is a cumulative counter.
    """
    if best is None:
        return True  # no existing record — always insert

    # Regular fumen record
    if item.clear_type is not None:
        if best["clear_type"] is None or item.clear_type > best["clear_type"]:
            return True

    if exscore is not None:
        if best["exscore"] is None or exscore > best["exscore"]:
            return True

    if item.min_bp is not None:
        if best["min_bp"] is None or item.min_bp < best["min_bp"]:
            return True

    if item.max_combo is not None:
        if best["max_combo"] is None or item.max_combo > best["max_combo"]:
            return True

    if item.play_count is not None:
        if best["play_count"] is None or item.play_count > best["play_count"]:
            return True

    return False


# ── LR2 course hash healing ───────────────────────────────────────────────────

async def _heal_lr2_course_hash(
    user_id: Any,
    item: "ScoreSyncItem",
    db: AsyncSession,
) -> int:
    """Fix legacy LR2 course rows whose fumen_hash_others was stripped by the old parser.

    If the incoming item is an LR2 course record with a full raw_hash, look up
    an existing row for the same user+client whose fumen_hash_others equals
    item.fumen_hash_others[32:] (the old stripped form). If found, update only
    fumen_hash_others in-place — keep synced_at, recorded_at, and all performance
    fields untouched — so the data is corrected transparently.

    Returns the number of existing rows healed. The best-key cache should be
    remapped by the caller when this is non-zero.
    """
    if item.client_type != "lr2" or not item.fumen_hash_others:
        return 0
    if len(item.fumen_hash_others) <= 32:
        return 0  # nothing to heal; value already short

    stripped_form = item.fumen_hash_others[32:]
    result = await db.execute(
        text("""
            UPDATE user_scores
               SET fumen_hash_others = :full_hash
             WHERE user_id = :user_id
               AND client_type = 'lr2'
               AND fumen_hash_others = :stripped_hash
        """),
        {
            "user_id": str(user_id),
            "full_hash": item.fumen_hash_others,
            "stripped_hash": stripped_form,
        },
    )
    return max(result.rowcount or 0, 0)


# ── Endpoint ──────────────────────────────────────────────────────────────────

@router.post("/", response_model=SyncResponse)
async def sync_data(
    payload: SyncRequest,
    debug: bool = Query(False, description="Return before/after detail for each metadata-only update"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> SyncResponse:
    """
    Bulk upsert scores from the local agent.

    Accumulating model:
    - If scorehash is not None: INSERT with ON CONFLICT
      (scorehash, user_id, client_type, fumen identity)
      DO UPDATE (partial unique index applies only when scorehash IS NOT NULL).
    - If scorehash is None: plain INSERT (no dedup).
    - Course records: fumen_hash_others is set (course_hash from client); stored as-is in user_scores.
    - Improvement check: if no field improves over existing per-field bests, the row is skipped.
    """
    errors: list[str] = []
    debug_updates_list: list[dict] = []
    synced_scores = 0
    inserted_scores = 0
    skipped_scores = 0
    metadata_updated = 0
    bmz_event_metadata_changed = False
    now = datetime.now(UTC)
    touched_fumen_ids: set[Any] = set()
    ranking_scope = _RankingScope()
    timer = StepTimer()
    # Fingerprint acknowledgment bookkeeping keyed by the item's request index.
    item_positions = {id(item): index for index, item in enumerate(payload.scores)}
    ack_resolved: dict[int, Any] = {}
    ack_failed: set[int] = set()

    if not payload.scores and not payload.player_stats:
        pending = await finalize(db, current_user.id) if payload.is_final_batch else False
        await db.commit()
        if pending:
            _schedule_ranking_recalculation(current_user.id)
        return SyncResponse(synced_scores=0, skipped_scores=0, errors=[],
                            cacheable_indices=[] if payload.fingerprint_ack else None)

    for item in payload.scores:
        if item.client_type not in SCORE_CLIENT_TYPES:
            errors.append(f"Unsupported score client_type: {item.client_type}")
    for item in payload.player_stats:
        if item.client_type not in STATS_CLIENT_TYPES:
            errors.append(f"Unsupported stats client_type: {item.client_type}")
    payload = payload.model_copy(update={"player_stats": [item for item in payload.player_stats if item.client_type in STATS_CLIENT_TYPES]})
    syncable_scores = [item for item in payload.scores if item.client_type in SCORE_CLIENT_TYPES and _is_syncable_score(item)]
    skipped_scores = len(payload.scores) - len(syncable_scores)
    if not syncable_scores and not payload.player_stats:
        pending = await finalize(db, current_user.id) if payload.is_final_batch else False
        await db.commit()
        if pending:
            _schedule_ranking_recalculation(current_user.id)
        return SyncResponse(
            synced_scores=0, skipped_scores=skipped_scores, errors=errors,
            cacheable_indices=await _cacheable_indices(db, payload, {}, set()),
        )

    # ── Goal achievement detection (Task 10) ────────────────────────────────────
    # Cheap existence check so the (currently 100%) of users with no goals pay
    # ~zero cost for this feature — no candidate building, no course lookup.
    active_goal_count_result = await db.execute(
        select(func.count(UserGoal.goal_id)).where(
            UserGoal.user_id == current_user.id,
            UserGoal.status == "active",
            UserGoal.deleted_at.is_(None),
        )
    )
    has_active_goals = bool(active_goal_count_result.scalar_one_or_none())
    achievement_candidates: list[GoalAchievementCandidate] = []
    # Lazily populated the first time a course item reaches the hook point in
    # this batch; courses are a small, bounded config-driven table so a single
    # full-table fetch per sync batch (not per item) is cheap.
    courses_for_matching: list[Course] | None = None

    async def collect_goal_candidate(item: ScoreSyncItem, rate: float | None, rank: str | None) -> None:
        nonlocal courses_for_matching
        is_course = bool(item.fumen_hash_others)
        event_fields = _goal_event_fields(item, rate, rank)
        resolved_course_id = None
        if is_course:
            if courses_for_matching is None:
                courses_result = await db.execute(
                    select(Course).where(Course.is_active.is_(True))
                )
                courses_for_matching = list(courses_result.scalars().all())
            matched_course = match_course_from_hash(
                courses_for_matching, item.fumen_hash_others, item.client_type
            )
            if matched_course is not None:
                resolved_course_id = matched_course.id
        if not is_course or resolved_course_id is not None:
            achievement_candidates.append(
                GoalAchievementCandidate(
                    user_id=current_user.id,
                    client_type=item.client_type,
                    goal_type="course" if is_course else "chart",
                    fumen_sha256=None if is_course else item.fumen_sha256,
                    fumen_md5=None if is_course else item.fumen_md5,
                    course_id=resolved_course_id,
                    clear_type=event_fields["clear_type"],
                    min_bp=event_fields["min_bp"],
                    rank=event_fields["rank"],
                    rate=event_fields["rate"],
                    recorded_at=item.recorded_at or now,
                )
            )

    # ── Bulk pre-fetch per-field bests ──────────────────────────────────────────
    current_bests: dict[tuple, dict[str, Any]] = {}
    same_day_map: dict[tuple, UserScore] = {}
    existing_scorehashes: set[ScorehashIdentityKey] = set()
    resolved_fumen_ids: dict[tuple[str | None, str | None], Any] = {}
    course_notes_map: dict[str, int] = {}
    if syncable_scores:
        sha256s = {item.fumen_sha256 for item in syncable_scores if item.fumen_sha256}
        md5s = {item.fumen_md5 for item in syncable_scores if item.fumen_md5}
        md5s_for_best = {item.fumen_md5 for item in syncable_scores if item.fumen_md5 and not item.fumen_sha256}
        hash_others = {item.fumen_hash_others for item in syncable_scores if item.fumen_hash_others}
        client_types = {item.client_type for item in syncable_scores}
        scorehashes = {item.scorehash for item in syncable_scores if item.scorehash}
        resolved_fumen_ids = await _resolve_fumen_id_map(db, sha256s, md5s)
        course_notes_map = await _resolve_course_notes_map(syncable_scores, db)
        current_bests = await _fetch_current_bests(
            current_user.id, sha256s, md5s_for_best, hash_others, client_types, db
        )
        existing_scorehashes = await _fetch_existing_scorehashes(
            current_user.id, scorehashes, client_types, db
        )

        # ── Pre-fetch same-day rows for fumen records (courses excluded) ─────
        fumen_dates: set[date_cls] = {
            item.recorded_at.date()
            for item in syncable_scores
            if item.recorded_at and not item.fumen_hash_others
        }
        same_day_map = await _fetch_same_day_rows(
            current_user.id, sha256s, md5s_for_best, fumen_dates, db
        )

    timer.step("prefetch")
    if syncable_scores:
        for item in syncable_scores:
            position = item_positions.get(id(item))
            try:
                if not _is_syncable_score(item):
                    skipped_scores += 1
                    continue

                # ── Legacy LR2 course hash healing (Issue #6) ──────────────
                # 구버전 클라이언트가 저장한 stripped hash(32자 헤더 제거)를
                # 수정된 클라이언트가 보내는 full raw_hash로 in-place UPDATE.
                # synced_at / recorded_at / 기타 성능 필드 전부 불변.
                if item.fumen_hash_others:
                    healed_count = await _heal_lr2_course_hash(current_user.id, item, db)
                    if healed_count:
                        metadata_updated += healed_count
                        ranking_scope.touch_course()
                        old_key = (None, None, item.fumen_hash_others[32:], item.client_type)
                        new_key = (None, None, item.fumen_hash_others, item.client_type)
                        if old_key in current_bests:
                            current_bests[new_key] = current_bests.pop(old_key)

                notes_for_score = item.notes
                if notes_for_score is None and item.fumen_hash_others:
                    notes_for_score = course_notes_map.get(item.fumen_hash_others)
                exscore, rate, rank = _compute_score_fields(
                    item.client_type, item.judgments, notes_for_score
                )
                # Fall back to client-supplied exscore when judgments/notes are unavailable
                if exscore is None and item.exscore is not None:
                    exscore = item.exscore
                    if notes_for_score is not None:
                        rate = rate_from_exscore(exscore, notes_for_score)
                        rank = rank_from_exscore(exscore, notes_for_score)

                is_course = bool(item.fumen_hash_others)
                resolved_fumen_id = None
                if not is_course:
                    if item.fumen_sha256:
                        resolved_fumen_id = resolved_fumen_ids.get((item.fumen_sha256, None))
                    if resolved_fumen_id is None and item.fumen_md5:
                        resolved_fumen_id = resolved_fumen_ids.get((None, item.fumen_md5))
                    if position is not None:
                        ack_resolved[position] = resolved_fumen_id

                # ── Best key for lookup ─────────────────────────────────────
                # sha256 takes priority; md5-only if sha256 absent; hash_others for courses
                best_key = _score_best_key(
                    item.fumen_sha256,
                    item.fumen_md5,
                    item.fumen_hash_others,
                    item.client_type,
                )

                best = current_bests.get(best_key)
                modern_segment = is_bmz(item.client_type)
                # BMZ accepts only identified native plays; import-only and
                # import-accumulating payloads are neither history nor lane state.
                if modern_segment and not (
                    item.scorehash and is_eligible_score(item.client_type, item.options)
                ):
                    skipped_scores += 1
                    continue
                identity = _scorehash_identity_key(item)
                if modern_segment and identity in existing_scorehashes:
                    existing_play = (best or {}).get("_bmz_rows_by_scorehash", {}).get(identity)
                    changes = (
                        _refresh_bmz_play(existing_play, item, exscore, rate, rank)
                        if existing_play is not None
                        else {}
                    )
                    if not changes:
                        skipped_scores += 1
                        continue
                    new_evidence = "recorded_at" in changes or (
                        (existing_play.options or {}).get("bmz_native_best") != (item.options or {}).get("bmz_native_best")
                    )
                    # A newer revision alone must not invalidate derived events.
                    affects_events = _affects_bmz_events(existing_play, changes)
                    previous_play = SimpleNamespace(
                        recorded_at=existing_play.recorded_at, synced_at=existing_play.synced_at,
                        options=existing_play.options, fumen_id=existing_play.fumen_id,
                    )
                    async with db.begin_nested():
                        await db.execute(
                            update(UserScore)
                            .where(UserScore.id == existing_play.id)
                            .values(**changes, **({"synced_at": now} if affects_events else {}))
                        )
                    if is_course:
                        ranking_scope.touch_course()
                    else:
                        ranking_scope.touch(existing_play.id, item, old=previous_play)
                    for field, value in changes.items():
                        setattr(existing_play, field, value)
                    metadata_updated += 1
                    bmz_event_metadata_changed = bmz_event_metadata_changed or affects_events
                    if resolved_fumen_id is not None:
                        touched_fumen_ids.add(resolved_fumen_id)
                    if has_active_goals and new_evidence:
                        await collect_goal_candidate(item, rate, rank)
                    continue

                # ── Improvement check ───────────────────────────────────────
                improves = _is_improvement(item, exscore, best)
                if not improves and not modern_segment:
                    # Check if non-performance metadata changed on the most recent existing row.
                    # judgments/options/clear_count from the client may have been updated
                    # even when the score itself did not improve.
                    if best is not None:
                        row_id = best.get("_latest_row_id")
                        target_scorehash = best.get("_latest_scorehash")
                        # Guard: only update the row whose scorehash matches the incoming item.
                        # Beatoraja courses can produce multiple user_scores rows with the same
                        # fumen_hash_others but different scorehashes (one per mode/option combo).
                        # Without this check, items from different rows oscillate — each sync
                        # overwrites the previous item's metadata onto the same row, causing
                        # metadata_updated to fire indefinitely on every re-sync.
                        scorehash_matches_target = (
                            target_scorehash is None
                            or item.scorehash == target_scorehash
                        )
                        if row_id is not None:
                            update_vals: dict[str, Any] = {}
                            if (
                                scorehash_matches_target
                                and item.judgments is not None
                                and item.judgments != best.get("_latest_judgments")
                            ):
                                update_vals["judgments"] = item.judgments
                            if (
                                scorehash_matches_target
                                and item.options is not None
                                and item.options != best.get("_latest_options")
                            ):
                                update_vals["options"] = item.options
                            if (
                                scorehash_matches_target
                                and item.clear_count is not None
                                and item.clear_count != best.get("_latest_clear_count")
                            ):
                                update_vals["clear_count"] = item.clear_count
                            if (
                                scorehash_matches_target
                                and item.scorehash is not None
                                and item.scorehash != best.get("_latest_scorehash")
                                and _scorehash_identity_key(item) not in existing_scorehashes
                            ):
                                update_vals["scorehash"] = item.scorehash
                            if resolved_fumen_id is not None and best.get("_latest_fumen_id") is None:
                                update_vals["fumen_id"] = resolved_fumen_id
                            if update_vals:
                                if debug:
                                    identifier = item.fumen_sha256 or item.fumen_md5 or item.fumen_hash_others or "?"
                                    debug_updates_list.append({
                                        "identifier": identifier,
                                        "client_type": item.client_type,
                                        "row_id": str(row_id),
                                        "changed_fields": list(update_vals.keys()),
                                        "before": {
                                            "clear_type": best.get("clear_type"),
                                            "exscore": best.get("exscore"),
                                            "min_bp": best.get("min_bp"),
                                            "max_combo": best.get("max_combo"),
                                            "play_count": best.get("play_count"),
                                            "clear_count": best.get("_latest_clear_count"),
                                            "judgments": best.get("_latest_judgments"),
                                            "options": best.get("_latest_options"),
                                            "scorehash": best.get("_latest_scorehash"),
                                            "recorded_at": best.get("_latest_recorded_at").isoformat() if best.get("_latest_recorded_at") else None,
                                        },
                                        "after": {
                                            "clear_type": item.clear_type,
                                            "exscore": item.exscore,
                                            "min_bp": item.min_bp,
                                            "max_combo": item.max_combo,
                                            "play_count": item.play_count,
                                            "clear_count": item.clear_count,
                                            "judgments": item.judgments,
                                            "options": item.options,
                                            "scorehash": item.scorehash,
                                            "recorded_at": item.recorded_at.isoformat() if item.recorded_at else None,
                                        },
                                    })
                                # Intentionally do NOT update synced_at here.
                                # This branch only repairs row metadata on a previously recorded score that
                                # did not improve. Bumping synced_at would
                                # move the displayed recorded date for LR2 rows (recorded_at is NULL and
                                # falls back to synced_at in ranking_calculator) to the sync date even
                                # though no new play happened.
                                async with db.begin_nested():
                                    await db.execute(
                                        update(UserScore)
                                        .where(UserScore.id == row_id)
                                        .values(**update_vals)
                                    )
                                # Dates are unchanged; the stored row supplies them.
                                if is_course:
                                    ranking_scope.touch_course()
                                else:
                                    ranking_scope.touch(row_id, item)
                                metadata_updated += 1
                                for field, value in update_vals.items():
                                    best[f"_latest_{field}"] = value
                                scorehash_key = _scorehash_identity_key(item)
                                if scorehash_key is not None:
                                    existing_scorehashes.add(scorehash_key)
                                continue
                    skipped_scores += 1
                    continue

                # ── Same-day merge for fumen records ────────────────────────
                # Courses keep the legacy insert path (no same-day dedup).
                # Fumen records: if a row already exists for this (hash, client_type, UTC date),
                # UPDATE that row with the per-field best values rather than inserting a new one.
                same_day_key: tuple | None = None
                existing_same_day: UserScore | None = None
                if not is_course and item.recorded_at:
                    hash_key = item.fumen_sha256 or item.fumen_md5
                    same_day_key = (hash_key, item.client_type, item.recorded_at.date())
                    existing_same_day = same_day_map.get(same_day_key)
                    if modern_segment:
                        # Segments have stable identities; replay must not merge across later origins.
                        existing_same_day = None

                async with db.begin_nested():
                    if existing_same_day is not None:
                        # Merge into the existing same-day row
                        merged = _merge_into_existing(existing_same_day, item, exscore, rate, rank)
                        update_vals = _same_day_merge_changes(
                            existing_same_day,
                            merged,
                            resolved_fumen_id,
                        )
                        if update_vals:
                            previous_row = SimpleNamespace(
                                recorded_at=existing_same_day.recorded_at,
                                synced_at=getattr(existing_same_day, "synced_at", None) or existing_same_day.recorded_at,
                                options=existing_same_day.options, fumen_id=existing_same_day.fumen_id,
                            )
                            await db.execute(
                                update(UserScore)
                                .where(UserScore.id == existing_same_day.id)
                                .values(
                                    **update_vals,
                                    synced_at=now,
                                )
                            )
                            ranking_scope.touch(existing_same_day.id, item, old=previous_row)
                            metadata_updated += 1
                        new_id = existing_same_day.id
                        if resolved_fumen_id is not None:
                            touched_fumen_ids.add(resolved_fumen_id)
                        # Reflect merged values back so in-memory best cache stays accurate
                        exscore = merged["exscore"]
                        rate = merged["rate"]
                        rank = merged["rank"]
                        item = item.model_copy(update={
                            "clear_type": merged["clear_type"],
                            "min_bp": merged["min_bp"],
                            "max_combo": merged["max_combo"],
                            "play_count": merged["play_count"],
                        })
                        # Reflect merged field values onto the in-memory object so subsequent
                        # merges for the same key compare against up-to-date values.
                        for _f, _v in merged.items():
                            setattr(existing_same_day, _f, _v)
                        same_day_map[same_day_key] = existing_same_day
                    else:
                        # No same-day row — insert new
                        values = dict(
                            user_id=current_user.id,
                            client_type=item.client_type,
                            scorehash=item.scorehash,
                            fumen_sha256=item.fumen_sha256,
                            fumen_md5=item.fumen_md5,
                            fumen_hash_others=item.fumen_hash_others,
                            fumen_id=resolved_fumen_id,
                            clear_type=item.clear_type,
                            exscore=exscore,
                            rate=rate,
                            rank=rank,
                            max_combo=item.max_combo,
                            min_bp=item.min_bp,
                            play_count=item.play_count,
                            clear_count=item.clear_count,
                            judgments=item.judgments,
                            options=item.options,
                            recorded_at=item.recorded_at,
                            synced_at=now,
                        )
                        _ins = insert(UserScore).values(**values)
                        scorehash_key = _scorehash_identity_key(item)
                        updates_existing_scorehash = (
                            scorehash_key is not None and scorehash_key in existing_scorehashes
                        )
                        stmt = (
                            _ins
                            .on_conflict_do_update(
                                index_elements=_scorehash_conflict_index_elements(),
                                index_where=text("scorehash IS NOT NULL"),
                                set_={
                                    "clear_type": func.coalesce(_ins.excluded.clear_type, UserScore.clear_type),
                                    "exscore": func.coalesce(_ins.excluded.exscore, UserScore.exscore),
                                    "rate": func.coalesce(_ins.excluded.rate, UserScore.rate),
                                    "rank": func.coalesce(_ins.excluded.rank, UserScore.rank),
                                    "max_combo": func.coalesce(_ins.excluded.max_combo, UserScore.max_combo),
                                    "min_bp": func.coalesce(_ins.excluded.min_bp, UserScore.min_bp),
                                    "play_count": func.coalesce(_ins.excluded.play_count, UserScore.play_count),
                                    "clear_count": func.coalesce(_ins.excluded.clear_count, UserScore.clear_count),
                                    "judgments": func.coalesce(_ins.excluded.judgments, UserScore.judgments),
                                    "options": func.coalesce(_ins.excluded.options, UserScore.options),
                                    # Heal legacy stripped fumen_hash_others on re-sync
                                    "fumen_hash_others": func.coalesce(
                                        _ins.excluded.fumen_hash_others, UserScore.fumen_hash_others
                                    ),
                                    "fumen_id": func.coalesce(_ins.excluded.fumen_id, UserScore.fumen_id),
                                },
                            )
                            .returning(UserScore.id)
                        )
                        result = await db.execute(stmt)
                        new_id = result.scalar_one_or_none()
                        if new_id is None:
                            skipped_scores += 1
                            continue
                        if resolved_fumen_id is not None:
                            touched_fumen_ids.add(resolved_fumen_id)
                        if is_course:
                            ranking_scope.touch_course()
                        else:
                            ranking_scope.touch(new_id, item)
                        if updates_existing_scorehash:
                            metadata_updated += 1
                        else:
                            inserted_scores += 1
                            if scorehash_key is not None:
                                existing_scorehashes.add(scorehash_key)
                        # Register in same_day_map so subsequent items in same payload can merge into it
                        if same_day_key is not None:
                            # Store a lightweight sentinel (we only need the id and field values)
                            new_row_sentinel = UserScore(
                                id=new_id,
                                user_id=current_user.id,
                                client_type=item.client_type,
                                fumen_sha256=item.fumen_sha256,
                                fumen_md5=item.fumen_md5,
                                fumen_id=resolved_fumen_id,
                                clear_type=item.clear_type,
                                exscore=exscore,
                                rate=rate,
                                rank=rank,
                                min_bp=item.min_bp,
                                max_combo=item.max_combo,
                                play_count=item.play_count,
                                clear_count=item.clear_count,
                                judgments=item.judgments,
                                options=item.options,
                                scorehash=item.scorehash,
                                recorded_at=item.recorded_at,
                            )
                            same_day_map[same_day_key] = new_row_sentinel

                # Update in-memory best cache for subsequent items in same payload
                effective_best: dict[str, Any] = best or {
                    "clear_type": None, "exscore": None,
                    "min_bp": None, "max_combo": None, "play_count": None,
                    "_latest_row_id": None,
                    "_latest_recorded_at": None,
                    "_latest_synced_at": None,
                    "_latest_sort_key": None,
                    "_latest_judgments": None,
                    "_latest_options": None,
                    "_latest_clear_count": None,
                    "_latest_scorehash": None,
                    "_latest_fumen_id": None,
                }
                if best_key not in current_bests:
                    current_bests[best_key] = effective_best.copy()
                entry = current_bests[best_key]
                if item.clear_type is not None and (entry["clear_type"] is None or item.clear_type >= entry["clear_type"]):
                    entry["clear_type"] = item.clear_type
                if exscore is not None and (entry["exscore"] is None or exscore >= entry["exscore"]):
                    entry["exscore"] = exscore
                if not is_course:
                    if item.min_bp is not None and (entry["min_bp"] is None or item.min_bp <= entry["min_bp"]):
                        entry["min_bp"] = item.min_bp
                    if item.max_combo is not None and (entry["max_combo"] is None or item.max_combo >= entry["max_combo"]):
                        entry["max_combo"] = item.max_combo
                incoming_sort_key = (*score_event_sort_key(item.recorded_at, now, item.options), str(new_id))
                latest_sort_key = (*score_event_sort_key(entry.get("_latest_recorded_at"), entry.get("_latest_synced_at"), entry.get("_latest_options")), str(entry.get("_latest_row_id") or ""))
                if incoming_sort_key >= latest_sort_key:
                    entry["_latest_row_id"] = new_id
                    entry["_latest_recorded_at"] = item.recorded_at
                    entry["_latest_synced_at"] = now
                    entry["_latest_sort_key"] = incoming_sort_key
                    entry["_latest_judgments"] = item.judgments
                    entry["_latest_options"] = item.options
                    entry["_latest_clear_count"] = item.clear_count
                    entry["_latest_scorehash"] = item.scorehash

                # ── Goal achievement candidate (Task 10) ────────────────────
                # Every code path reaching this point represents an item that
                # was inserted or improved the stored best (metadata-only
                # updates and skips `continue` before this line) — so it's the
                # single correct place to collect achievement candidates.
                if has_active_goals:
                    await collect_goal_candidate(item, rate, rank)

                synced_scores += 1
            except Exception as e:
                if position is not None:
                    ack_failed.add(position)
                identifier = item.scorehash or item.fumen_sha256 or item.fumen_md5 or item.fumen_hash_others or "?"
                errors.append(f"Score sync error for {identifier}: {str(e)}")

    timer.step("items")
    # Upsert player stats — one row per (user_id, client_type, UTC date); synced_at updated on same-day conflict.
    # ON CONFLICT with the functional index is not directly usable via SQLAlchemy dialect,
    # so we use SELECT + UPDATE/INSERT pattern.
    if payload.player_stats:
        today = now.date()
        for ps in payload.player_stats:
            existing = await db.execute(
                select(UserPlayerStats).where(
                    UserPlayerStats.user_id == current_user.id,
                    UserPlayerStats.client_type == ps.client_type,
                    text("CAST(synced_at AT TIME ZONE 'UTC' AS date) = :d"),
                ),
                {"d": today},
            )
            row = existing.scalar_one_or_none()
            if row:
                await db.execute(
                    update(UserPlayerStats)
                    .where(UserPlayerStats.id == row.id)
                    .values(
                        playcount=ps.playcount,
                        clearcount=ps.clearcount,
                        playtime=ps.playtime,
                        judgments=ps.judgments,
                        synced_at=now,
                    )
                )
            else:
                # Check if anything actually changed since the last recorded row
                latest_result = await db.execute(
                    select(UserPlayerStats)
                    .where(
                        UserPlayerStats.user_id == current_user.id,
                        UserPlayerStats.client_type == ps.client_type,
                    )
                    .order_by(UserPlayerStats.synced_at.desc())
                    .limit(1)
                )
                latest_row = latest_result.scalar_one_or_none()
                if (
                    latest_row is not None
                    and latest_row.playcount == ps.playcount
                    and latest_row.clearcount == ps.clearcount
                    and latest_row.playtime == ps.playtime
                ):
                    continue
                db.add(UserPlayerStats(
                    user_id=current_user.id,
                    client_type=ps.client_type,
                    synced_at=now,
                    playcount=ps.playcount,
                    clearcount=ps.clearcount,
                    playtime=ps.playtime,
                    judgments=ps.judgments,
                ))

    timer.step("player_stats")
    # Set first_synced_at[client_type] if not already recorded
    first_clients = {ps.client_type for ps in payload.player_stats}
    if any(
        is_bmz(item.client_type) and is_eligible_score(item.client_type, item.options)
        for item in syncable_scores
    ):
        first_clients.add("bmz")
    first_sync_changed = False
    for ct in first_clients:
        first_sync_result = await db.execute(
            text("""
                UPDATE users
                SET first_synced_at = (
                    CASE WHEN first_synced_at IS NOT NULL AND jsonb_typeof(first_synced_at) = 'object'
                         THEN first_synced_at
                         ELSE '{}'::jsonb
                    END
                ) || jsonb_build_object(:ct, CAST(:ts AS TEXT))
                WHERE id = :uid
                  AND (
                    first_synced_at IS NULL
                    OR jsonb_typeof(first_synced_at) != 'object'
                    OR first_synced_at->:ct IS NULL
                  )
            """),
            {"uid": str(current_user.id), "ct": ct, "ts": now.isoformat()},
        )
        first_sync_changed = first_sync_changed or first_sync_result.rowcount == 1


    # fumens.sha256 backfill — Beatoraja sync 에 포함된 (sha256, md5) 페어로
    # fumens 테이블의 sha256=NULL 행을 즉시 채운다. 이렇게 하면 이후 단위인정
    # 집계에서 _build_sha256_list 가 user_scores fallback 없이도 sha256 확보.
    # sync 실패를 막기 위해 try/except 로 격리 — backfill 실패해도 score commit 유지.
    pairs: list[tuple[str, str]] = [
        (item.fumen_sha256, item.fumen_md5)
        for item in syncable_scores
        if item.fumen_sha256 and item.fumen_md5
    ]
    if pairs:
        try:
            unique_pairs = list({(s, m): None for s, m in pairs}.keys())
            sha_arr = [s for s, _ in unique_pairs]
            md5_arr = [m for _, m in unique_pairs]
            backfilled = await db.execute(
                text("""
                    UPDATE fumens f
                       SET sha256 = p.sha256
                      FROM (SELECT UNNEST(CAST(:sha_arr AS TEXT[])) AS sha256,
                                   UNNEST(CAST(:md5_arr AS TEXT[])) AS md5) AS p
                     WHERE f.md5 = p.md5
                       AND f.sha256 IS NULL
                       AND NOT EXISTS (
                           SELECT 1 FROM fumens f2
                           WHERE f2.sha256 = p.sha256
                       )
                    RETURNING f.fumen_id
                """),
                {"sha_arr": sha_arr, "md5_arr": md5_arr},
            )
            # Shared canonical identity changed: advance those tables' content revisions.
            await record_fumen_tables(db, backfilled.scalars().all())
        except Exception:
            pass  # Non-fatal: backfill failure must not break sync response

    # Evaluate goal achievement candidates as part of the same transaction as
    # the score writes above — atomic all-or-nothing with the rest of sync,
    # and evaluate_and_mark_achieved's own `WHERE status='active'` guard makes
    # this safe to re-run on a client sync retry (no double-transition).
    if achievement_candidates:
        achieved_goal_ids = await evaluate_and_mark_achieved(db, achievement_candidates)
        if achieved_goal_ids:
            logger.info(
                "Sync marked %d goal(s) achieved for user %s",
                len(achieved_goal_ids), current_user.id,
            )

    if first_sync_changed:
        # First-sync exclusion dates change rating-update counting everywhere.
        await mark_dirty(db, current_user.id, None, None)
    elif synced_scores or inserted_scores or metadata_updated or bmz_event_metadata_changed:
        if not ranking_scope.changed:
            ranking_scope.force_full = ranking_scope.changed = True
        await ranking_scope.mark(db, current_user.id)
    pending = await finalize(db, current_user.id) if payload.is_final_batch else False
    # After the sha256 backfill above so pairing repaired in this batch counts.
    cacheable_indices = await _cacheable_indices(db, payload, ack_resolved, ack_failed)
    timer.step("finish")
    await db.commit()
    timer.step("commit")
    log_timing(
        "api.sync.batch", timer, user=current_user.id, items=len(payload.scores),
        synced=synced_scores, inserted=inserted_scores, metadata=metadata_updated,
        skipped=skipped_scores, errors=len(errors), final=payload.is_final_batch,
        scope_rows=len(ranking_scope.row_ids), full=ranking_scope.force_full or first_sync_changed,
    )

    if touched_fumen_ids:
        try:
            from app.services.fumen_popularity import mark_fumens_dirty

            await mark_fumens_dirty(db, touched_fumen_ids)
            await db.commit()
            # Durable dirty rows are drained by the periodic popularity task even
            # if this wakeup is dropped, fails or stalls on the broker.
            _dispatch_off_loop(_queue_popularity_refresh, [str(fid) for fid in touched_fumen_ids])
        except Exception:
            await db.rollback()
            logger.warning(
                "Failed to queue fumens for popularity refresh; counts will catch up later",
                exc_info=True,
            )

    # Trigger ranking recalculation for this user in the background
    if bmz_event_metadata_changed:
        payload = payload.model_copy(update={"has_previous_score_changes": True})
    if pending:
        _schedule_ranking_recalculation(current_user.id)

    return SyncResponse(
        synced_scores=synced_scores,
        inserted_scores=inserted_scores,
        skipped_scores=skipped_scores,
        metadata_updated=metadata_updated,
        has_event_metadata_changes=bmz_event_metadata_changed,
        errors=errors,
        debug_updates=debug_updates_list,
        cacheable_indices=cacheable_indices,
    )


@router.get("/capabilities")
async def get_sync_capabilities(current_user: User = Depends(get_current_user)) -> dict[str, Any]:
    """Return lightweight sync capabilities and play-data replay version.

    No score-table access: the version is ``{SYNC_CACHE_VERSION}.{user version}``
    from validated settings and the already loaded user row. Clients compare it
    with inequality only. ``fingerprint_enabled`` is the server disable switch;
    clients must treat a missing/false flag or an unknown protocol as "resend".
    """
    from app.core.config import settings

    return {
        "sync_cache_version": f"{settings.SYNC_CACHE_VERSION}.{current_user.sync_cache_version}",
        "fingerprint_enabled": settings.SYNC_FINGERPRINT_ENABLED,
        "fingerprint_protocol": FINGERPRINT_PROTOCOL,
        "final_batch_finalization": True,
    }


@router.get("/status")
async def get_sync_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Get sync status for the current user."""
    scores_count = await db.execute(
        select(func.count(UserScore.id)).where(UserScore.user_id == current_user.id, eligible_score(UserScore))
    )
    last_synced = await db.execute(
        select(func.max(UserScore.synced_at)).where(UserScore.user_id == current_user.id)
    )

    return {
        "user_id": str(current_user.id),
        "total_scores": scores_count.scalar_one(),
        "last_synced_at": last_synced.scalar_one(),
    }

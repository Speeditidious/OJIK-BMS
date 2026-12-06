"""Atomic per-user ranking input generation bookkeeping."""
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.services.ranking_content import read_content_revisions


@asynccontextmanager
async def ranking_lock(engine: AsyncEngine, user_id: UUID) -> AsyncIterator[AsyncConnection | None]:
    """Hold one user's advisory lock on a dedicated physical connection."""
    key = int.from_bytes(hashlib.sha256(b"ojik-ranking:" + user_id.bytes).digest()[:8], "big", signed=True)
    async with engine.connect() as conn:
        claimed = False
        failed = False
        owner_pid = None
        try:
            # A healthy long calculation must not be cut off by a session timeout on
            # this dedicated connection only; it is always discarded afterwards.
            await conn.execute(text("SET idle_in_transaction_session_timeout = 0"))
            await conn.execute(text("SET idle_session_timeout = 0"))
            await conn.execute(text("SET statement_timeout = 0"))
            claimed = bool(await conn.scalar(text("SELECT pg_try_advisory_lock(:key)"), {"key": key}))
            owner_pid = await conn.scalar(text("SELECT pg_backend_pid()"))
            await conn.execution_options(ojik_ranking_owner_pid=owner_pid)
            await conn.commit()
            yield conn if claimed else None
        except BaseException:
            failed = True
            raise
        finally:
            try:
                if conn.in_transaction():
                    await conn.rollback()
                # An invalidated logical connection can reconnect on execute.
                # Its replacement does not own the original session's lock.
                if claimed and not conn.invalidated:
                    current_pid = await conn.scalar(text("SELECT pg_backend_pid()"))
                    if current_pid != owner_pid:
                        raise RuntimeError("ranking lock connection was replaced")
                    unlocked = await conn.scalar(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
                    if not unlocked:
                        raise RuntimeError("ranking advisory lock ownership lost")
                    await conn.commit()
            except BaseException:
                # Cleanup must not hide the calculation/publication failure.
                if not failed:
                    raise
            finally:
                # Discard rather than allow modified session settings or an uncertain lock into the pool.
                await conn.invalidate()


@asynccontextmanager
async def live_read_snapshot(db, user_id, table_id):
    """Yield live inputs on one read-only snapshot from a GET-only session."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.difficulty_table import DifficultyTable
    from app.models.ranking import UserRankingRecalcState
    from app.models.user import User

    engine = db.bind if hasattr(db.bind, "connect") else db.bind.engine
    expire_on_commit = db.sync_session.expire_on_commit
    db.sync_session.expire_on_commit = False
    try:
        await db.commit()
    finally:
        db.sync_session.expire_on_commit = expire_on_commit
    async with engine.connect() as connection:
        await connection.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        async with AsyncSession(bind=connection, expire_on_commit=False) as snapshot:
            from sqlalchemy import func, literal, select

            from app.models.ranking import RankingContentRevision

            # One round trip establishes the snapshot and reads user, state, table
            # symbol and content revision (identity captured with the live inputs).
            table_symbol = select(DifficultyTable.symbol).where(DifficultyTable.id == table_id).scalar_subquery()
            table_exists = select(literal(True)).where(DifficultyTable.id == table_id).exists()
            revision = select(RankingContentRevision.revision).where(
                RankingContentRevision.table_id == table_id).scalar_subquery()
            head = (await snapshot.execute(
                select(User, UserRankingRecalcState, table_exists, table_symbol, func.coalesce(revision, 0))
                .outerjoin(UserRankingRecalcState, UserRankingRecalcState.user_id == User.id)
                .where(User.id == user_id)
            )).one_or_none()
            if head is None:
                state = await snapshot.get(UserRankingRecalcState, user_id)
                user = None
                table_row = await snapshot.get(DifficultyTable, table_id)
                revision_value = (await read_content_revisions(snapshot, [table_id])).get(table_id, 0)
                table = SimpleNamespace(symbol=table_row.symbol, rating_content_revision=revision_value) if table_row else None
            else:
                user, state, has_table, symbol, revision_value = head
                table = SimpleNamespace(symbol=symbol, rating_content_revision=int(revision_value)) if has_table else None
            yield snapshot, state, user, table


async def mark_dirty(
    db: AsyncConnection, user_id: UUID, dirty_from: date | None, table_ids: set[UUID] | None,
    *, force_full: bool | None = None,
) -> None:
    """Record a change in the transaction that writes its source data.

    ``table_ids`` are ranking tables whose derived history may change from
    ``dirty_from`` (UTC effective date) onward. ``table_ids=None`` means the
    scope is unknown and forces a full rebuild. An empty set with no date is a
    change that needs only a republication (for example a course row, whose
    dan titles are always rechecked).
    """
    full = table_ids is None if force_full is None else force_full
    await db.execute(text("""
        INSERT INTO user_ranking_recalc_state
            (user_id, requested_version, completed_version, applied_version, dirty_from,
             affected_table_ids, force_full, last_change_at)
        VALUES (:user_id, 1, 0, 0, :dirty_from, CAST(:table_ids AS jsonb), :force_full, now())
        ON CONFLICT (user_id) DO UPDATE SET
            requested_version = user_ranking_recalc_state.requested_version + 1,
            dirty_from = CASE
                WHEN user_ranking_recalc_state.requested_version = user_ranking_recalc_state.applied_version THEN EXCLUDED.dirty_from
                ELSE LEAST(user_ranking_recalc_state.dirty_from, EXCLUDED.dirty_from)
            END,
            affected_table_ids = CASE
                WHEN user_ranking_recalc_state.force_full OR EXCLUDED.force_full THEN '[]'::jsonb
                ELSE (SELECT COALESCE(jsonb_agg(DISTINCT item), '[]'::jsonb)
                      FROM jsonb_array_elements(user_ranking_recalc_state.affected_table_ids || EXCLUDED.affected_table_ids) AS item)
            END,
            force_full = user_ranking_recalc_state.force_full OR EXCLUDED.force_full,
            legacy = false,
            last_change_at = now()
    """), {"user_id": user_id, "dirty_from": dirty_from,
            "table_ids": json.dumps(sorted(str(value) for value in table_ids or set())),
            "force_full": full})


async def publish_generation(db: AsyncConnection, user_id: UUID, generation: int) -> None:
    """Record published coverage while retaining work from later changes."""
    await db.execute(text("""
        UPDATE user_ranking_recalc_state SET
            applied_version = :generation,
            published_version = published_version + 1,
            legacy = false,
            dirty_from = CASE WHEN requested_version = :generation THEN NULL ELSE dirty_from END,
            affected_table_ids = CASE WHEN requested_version = :generation THEN '[]'::jsonb ELSE affected_table_ids END,
            force_full = CASE WHEN requested_version = :generation THEN false ELSE force_full END,
            next_retry_at = CASE
                WHEN requested_version = :generation THEN NULL
                WHEN completed_version >= requested_version THEN now()
                ELSE next_retry_at END
        WHERE user_id = :user_id AND applied_version <= :generation AND requested_version >= :generation
    """), {"user_id": user_id, "generation": generation})


async def finalize(db: AsyncConnection, user_id: UUID) -> bool:
    """Make all committed outstanding changes eligible for dispatch."""
    result = await db.execute(text("""
        WITH pending AS (
            SELECT user_id, (next_retry_at IS NULL OR next_retry_at <= now()) AS reserve
            FROM user_ranking_recalc_state
            WHERE user_id = :user_id AND requested_version > applied_version
            FOR UPDATE
        )
        UPDATE user_ranking_recalc_state s
        SET completed_version = s.requested_version, legacy = false,
            next_retry_at = CASE WHEN pending.reserve THEN now() + interval '60 seconds' ELSE s.next_retry_at END
        FROM pending WHERE s.user_id = pending.user_id
        RETURNING pending.reserve
    """), {"user_id": user_id})
    return bool(result.scalar_one_or_none())


async def reserve_read_wakeup(db: AsyncConnection, user_id: UUID) -> bool:
    """Reserve due pending work without promoting an active nonfinal upload."""
    result = await db.execute(text("""
        UPDATE user_ranking_recalc_state
        SET completed_version = requested_version,
            next_retry_at = now() + interval '60 seconds'
        WHERE user_id = :user_id AND requested_version > applied_version AND NOT legacy
          AND (completed_version >= requested_version OR last_change_at <= now() - interval '60 seconds')
          AND (next_retry_at IS NULL OR next_retry_at <= now())
        RETURNING user_id
    """), {"user_id": user_id})
    return result.scalar_one_or_none() is not None


async def request_full(db: AsyncConnection, user_id: UUID) -> None:
    """Make a durable full rebuild request eligible in the current transaction."""
    await mark_dirty(db, user_id, None, None)
    await finalize(db, user_id)


async def request_if_missing(db: AsyncConnection, user_id: UUID) -> bool:
    """Initialize a missing build request once, without advancing existing work."""
    result = await db.execute(text("""
        INSERT INTO user_ranking_recalc_state
            (user_id, requested_version, completed_version, applied_version, force_full, next_retry_at)
        VALUES (:user_id, 1, 1, 0, true, now() + interval '60 seconds')
        ON CONFLICT (user_id) DO NOTHING RETURNING user_id
    """), {"user_id": user_id})
    return result.scalar_one_or_none() is not None


_FULL = "full"
_PARTIAL = "partial"
_CARRY = "carry"
_MAX_PUBLICATION_ROUNDS = 3


async def calculate_and_publish(engine, user_id, config) -> bool:
    """Calculate on a read-only snapshot and publish atomically under the user lock.

    Returns True when the requested generation at snapshot time is published
    (or already was). Returns False when another publisher owns the user or the
    candidate could not be published; durable state keeps the request.
    """
    from app.utils.timing import StepTimer, log_timing

    timer = StepTimer()
    async with ranking_lock(engine, user_id) as conn:
        timer.step("lock")
        if conn is None:
            log_timing("task.ranking.publish", timer, user=user_id, outcome="locked")
            return False
        for round_number in range(_MAX_PUBLICATION_ROUNDS):
            candidate = await _calculate_candidate(conn, user_id, config)
            timer.step("calculate")
            if candidate is None or candidate.current:
                outcome = "missing" if candidate is None else "current"
                log_timing("task.ranking.publish", timer, user=user_id, outcome=outcome)
                return candidate is not None
            outcome = await _publish_candidate(conn, user_id, config, candidate)
            timer.step("publish")
            modes = [entry.mode for entry in candidate.tables]
            log_timing(
                "task.ranking.publish", timer, user=user_id, outcome=outcome, generation=candidate.generation,
                round=round_number + 1, full=modes.count(_FULL), partial=modes.count(_PARTIAL),
                carry=modes.count(_CARRY), checkpoints=sum(len(entry.checkpoints) for entry in candidate.tables),
            )
            if outcome != "content_changed":
                return outcome == "published"
        return False


def _table_plan(state, config, derived, rankings, revisions, fingerprint) -> dict:
    """Choose full, partial or carry-forward per table from durable scope."""
    from app.services.rating_derived_data import (
        RATING_DERIVED_SCHEMA_VERSION,
        _requires_full_rating_derived_rebuild,
    )

    affected = {UUID(str(value)) for value in state.affected_table_ids or []}
    plan = {}
    for cfg in config.tables:
        table_id = cfg.table_id
        stored = derived.get(table_id)
        ranking = rankings.get(table_id)
        reusable = (
            not state.legacy
            and state.applied_version > 0
            and stored is not None
            and ranking is not None
            and not _requires_full_rating_derived_rebuild(
                stored, schema_version=RATING_DERIVED_SCHEMA_VERSION, config_fingerprint=fingerprint,
            )
            and stored.source_version == state.applied_version
            and ranking.source_version == state.applied_version
            and stored.rating_content_revision == revisions.get(table_id, 0)
        )
        if state.force_full or not reusable:
            plan[table_id] = (_FULL, None)
        elif table_id in affected:
            plan[table_id] = (_PARTIAL, state.dirty_from) if state.dirty_from is not None else (_FULL, None)
        else:
            plan[table_id] = (_CARRY, None)
    return plan


async def _calculate_candidate(conn, user_id, config):
    """Read every input and compute the candidate in one read-only RR snapshot."""
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ranking import (
        UserRanking,
        UserRankingRecalcState,
        UserRatingDerivedState,
        UserTableRatingCheckpoint,
    )
    from app.models.user import User
    from app.services.ranking_calculator import (
        bulk_query_best_scores,
        check_dan_clearance,
        compute_ranking,
        load_dan_clearance_inputs,
    )
    from app.services.ranking_dashboard import rating_update_excluded_dates
    from app.services.rating_derived_data import (
        _build_user_table_rating_derived_rows,
        _ranking_config_fingerprint,
    )

    await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
    session = AsyncSession(bind=conn, expire_on_commit=False)
    try:
        state = await session.get(UserRankingRecalcState, user_id)
        if state is None:
            return None
        generation = state.requested_version
        fingerprint = _ranking_config_fingerprint(config)
        ids = [cfg.table_id for cfg in config.tables]
        revisions = await read_content_revisions(session, ids)
        derived = {row.table_id: row for row in (await session.execute(
            select(UserRatingDerivedState).where(UserRatingDerivedState.user_id == user_id)
        )).scalars()}
        rankings = {row.table_id: row for row in (await session.execute(
            select(UserRanking).where(UserRanking.user_id == user_id)
        )).scalars()}
        plan = _table_plan(state, config, derived, rankings, revisions, fingerprint)
        if state.applied_version == generation and all(mode == _CARRY for mode, _ in plan.values()):
            return SimpleNamespace(current=True)

        user = await session.get(User, user_id)
        excluded = rating_update_excluded_dates(user.first_synced_at if user else None)
        # Courses and course rows once per snapshot instead of twice per dan course.
        dan_inputs = await load_dan_clearance_inputs(user_id, session)
        tables = []
        for cfg in config.tables:
            mode, start = plan[cfg.table_id]
            dan_title = await check_dan_clearance(user_id, cfg, config, session, inputs=dan_inputs)
            entry = SimpleNamespace(cfg=cfg, mode=mode, start=start, dan_title=dan_title,
                                    result=None, checkpoints=[], daily=[], keys=[])
            if mode != _CARRY:
                scores = (await bulk_query_best_scores(cfg.table_id, session, user_id=user_id)).get(user_id, [])
                result = compute_ranking(cfg, config.exp_level_step, scores)
                result.user_id = user_id
                result.dan_title = dan_title
                entry.result = result
                previous = None
                if mode == _PARTIAL:
                    checkpoint = await session.scalar(
                        select(UserTableRatingCheckpoint).where(
                            UserTableRatingCheckpoint.user_id == user_id,
                            UserTableRatingCheckpoint.table_id == cfg.table_id,
                            UserTableRatingCheckpoint.effective_date < start,
                        ).order_by(UserTableRatingCheckpoint.effective_date.desc()).limit(1)
                    )
                    if checkpoint is not None:
                        previous = (float(checkpoint.exp), float(checkpoint.rating))
                checkpoints, daily, by_date = await _build_user_table_rating_derived_rows(
                    user_id, cfg, session, excluded, start_date=start, previous_checkpoint=previous,
                )
                entry.checkpoints, entry.daily = checkpoints, daily
                entry.keys = [
                    {"user_id": user_id, "table_id": cfg.table_id, "effective_date": day,
                     "fumen_sha256": sha or "", "fumen_md5": md5 or ""}
                    for day, values in by_date.items() for sha, md5 in values
                ]
            tables.append(entry)
        return SimpleNamespace(current=False, generation=generation, revisions=revisions,
                               fingerprint=fingerprint, tables=tables)
    finally:
        await session.close()
        await conn.rollback()


async def _publish_candidate(conn, user_id, config, candidate) -> str:
    """Write one candidate in a short transaction on the lock-owning connection."""
    from datetime import UTC, datetime

    from sqlalchemy import delete, select
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ranking import (
        UserRankingRecalcState,
        UserRatingDerivedState,
        UserRatingUpdateDaily,
        UserTableRatingCheckpoint,
        UserTableRatingUpdateDaily,
        UserTableRatingUpdateKey,
    )
    from app.services.ranking_calculator import upsert_user_ranking
    from app.services.rating_derived_data import (
        RATING_DERIVED_SCHEMA_VERSION,
        _insert_chunked,
    )

    generation = candidate.generation
    ids = [entry.cfg.table_id for entry in candidate.tables]
    session = AsyncSession(bind=conn, expire_on_commit=False)
    try:
        owner_pid = conn.sync_connection.get_execution_options().get("ojik_ranking_owner_pid")
        if conn.invalidated or owner_pid is None:
            raise RuntimeError("ranking lock connection was lost")
        # This starts the publication transaction. A later disconnection aborts
        # that transaction; it cannot transparently reconnect between writes.
        if await conn.scalar(text("SELECT pg_backend_pid()")) != owner_pid:
            raise RuntimeError("ranking lock connection was replaced")
        state = (await session.execute(
            select(UserRankingRecalcState).where(UserRankingRecalcState.user_id == user_id).with_for_update()
        )).scalar_one_or_none()
        if state is None or state.applied_version > generation or state.requested_version < generation:
            await session.rollback()
            return "stale"
        if await read_content_revisions(session, ids) != candidate.revisions:
            # Shared content changed while calculating; recompute on a new snapshot.
            await session.rollback()
            return "content_changed"

        derived_models = (UserTableRatingCheckpoint, UserTableRatingUpdateDaily, UserTableRatingUpdateKey)
        all_full = all(entry.mode == _FULL for entry in candidate.tables)
        if all_full:
            for model in (*derived_models, UserRatingUpdateDaily):
                await session.execute(delete(model).where(model.user_id == user_id))
        for entry in candidate.tables:
            table_id = entry.cfg.table_id
            if entry.mode == _CARRY:
                await session.execute(text("""
                    UPDATE user_rankings SET dan_title = :dan_title, calculated_at = now(), source_version = :generation
                    WHERE user_id = :uid AND table_id = :tid
                """), {"dan_title": entry.dan_title, "generation": generation, "uid": user_id, "tid": table_id})
                continue
            await upsert_user_ranking(entry.result, table_id, session)
            await session.execute(
                text("UPDATE user_rankings SET source_version = :generation WHERE user_id = :uid AND table_id = :tid"),
                {"generation": generation, "uid": user_id, "tid": table_id},
            )
            if not all_full:
                for model in derived_models:
                    condition = [model.user_id == user_id, model.table_id == table_id]
                    if entry.mode == _PARTIAL:
                        condition.append(model.effective_date >= entry.start)
                    await session.execute(delete(model).where(*condition))
            await _insert_chunked(session, UserTableRatingCheckpoint.__table__, entry.checkpoints)
            await _insert_chunked(session, UserTableRatingUpdateDaily.__table__, entry.daily)
            await _insert_chunked(session, UserTableRatingUpdateKey.__table__, entry.keys)

        rebuilt = [entry for entry in candidate.tables if entry.mode != _CARRY]
        if rebuilt:
            # Cross-table deduplicated daily counts from the stored per-table keys.
            starts = [entry.start for entry in rebuilt if entry.mode == _PARTIAL]
            aggregate_from = None if any(entry.mode == _FULL for entry in rebuilt) else min(starts)
            date_clause = "" if aggregate_from is None else " AND effective_date >= :start"
            await session.execute(
                text("DELETE FROM user_rating_update_daily WHERE user_id = :uid" + date_clause),
                {"uid": user_id, **({"start": aggregate_from} if aggregate_from else {})},
            )
            await session.execute(
                text("""
                    INSERT INTO user_rating_update_daily (user_id, effective_date, update_count)
                    SELECT user_id, effective_date, COUNT(DISTINCT (fumen_sha256, fumen_md5))::smallint
                    FROM user_table_rating_update_keys
                    WHERE user_id = :uid AND table_id = ANY(CAST(:ids AS uuid[]))
                """ + date_clause + " GROUP BY user_id, effective_date"),
                {"uid": user_id, "ids": [str(value) for value in ids],
                 **({"start": aggregate_from} if aggregate_from else {})},
            )

        await session.execute(delete(UserRatingDerivedState).where(UserRatingDerivedState.user_id == user_id))
        now = datetime.now(UTC)
        await _insert_chunked(session, UserRatingDerivedState.__table__, [
            {"user_id": user_id, "table_id": entry.cfg.table_id, "schema_version": RATING_DERIVED_SCHEMA_VERSION,
             "config_fingerprint": candidate.fingerprint, "last_rebuilt_effective_date": date.max,
             "rebuilt_at": now, "source_version": generation,
             "rating_content_revision": candidate.revisions.get(entry.cfg.table_id, 0)}
            for entry in candidate.tables
        ])
        await publish_generation(session, user_id, generation)
        await session.commit()
        await conn.commit()
        return "published"
    except BaseException:
        await session.rollback()
        await conn.rollback()
        raise
    finally:
        await session.close()


async def reserve_due(db: AsyncConnection, limit: int = 100) -> list[UUID]:
    """Reserve a bounded set of pending or abandoned changes for queue retry."""
    result = await db.execute(text("""
        WITH due AS (
            SELECT user_id FROM user_ranking_recalc_state
            WHERE requested_version > applied_version AND NOT legacy
              AND (completed_version >= requested_version OR last_change_at <= now() - interval '60 seconds')
              AND (next_retry_at IS NULL OR next_retry_at <= now())
            ORDER BY last_change_at
            FOR UPDATE SKIP LOCKED LIMIT :limit
        )
        UPDATE user_ranking_recalc_state s
        SET completed_version = s.requested_version,
            next_retry_at = now() + interval '60 seconds'
        FROM due WHERE s.user_id = due.user_id
        RETURNING s.user_id
    """), {"limit": limit})
    return list(result.scalars())

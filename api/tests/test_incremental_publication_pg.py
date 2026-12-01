"""P5 incremental publication parity on an explicitly disposable PostgreSQL database.

Real sync requests record durable scope; the publisher then replays only the
affected tables from the dirty date and carries the rest forward. The published
rows must equal both a forced full publication and the legacy reference
calculation (``recalculate_user`` with a full derived rebuild) on the same data.
"""
import json
import os
import random
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.utils.score_rank import rank_from_exscore, rate_from_exscore

CONFIG_SLUGS = ["5aery", "satellite", "stella", "balgwang", "new_balgwang", "overjoy"]
NOTES = 1000


def _disposable_url() -> str | None:
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not url:
        return None
    parsed = make_url(url)
    if (parsed.drivername == "postgresql+asyncpg" and parsed.host in {"127.0.0.1", "localhost"}
            and parsed.database in {"sync_opt_test", "ojik_bms_test"}):
        return url
    return None


async def _snapshot(engine, user_id) -> dict:
    """Return every published derived/ranking value that users can observe."""
    async with engine.connect() as conn:
        rankings = (await conn.execute(text("""
            SELECT table_id, exp, exp_level, rating, rating_norm, rating_contributions,
                   exp_top_contributions, dan_title
            FROM user_rankings WHERE user_id = :uid ORDER BY table_id
        """), {"uid": user_id})).all()
        checkpoints = (await conn.execute(text("""
            SELECT table_id, effective_date, exp, rating FROM user_table_rating_checkpoints
            WHERE user_id = :uid ORDER BY table_id, effective_date
        """), {"uid": user_id})).all()
        daily = (await conn.execute(text("""
            SELECT table_id, effective_date, update_count FROM user_table_rating_update_daily
            WHERE user_id = :uid ORDER BY table_id, effective_date
        """), {"uid": user_id})).all()
        keys = (await conn.execute(text("""
            SELECT table_id, effective_date, fumen_sha256, fumen_md5 FROM user_table_rating_update_keys
            WHERE user_id = :uid ORDER BY table_id, effective_date, fumen_sha256, fumen_md5
        """), {"uid": user_id})).all()
        aggregated = (await conn.execute(text("""
            SELECT effective_date, update_count FROM user_rating_update_daily
            WHERE user_id = :uid ORDER BY effective_date
        """), {"uid": user_id})).all()
    normalize = [tuple(json.dumps(v, sort_keys=True) if isinstance(v, list | dict) else v for v in row) for row in rankings]
    return {"rankings": normalize, "checkpoints": [tuple(r) for r in checkpoints], "daily": [tuple(r) for r in daily],
            "keys": [tuple(r) for r in keys], "aggregated": [tuple(r) for r in aggregated]}


async def _legacy_reference(engine, user_id, config) -> dict:
    """Run the pre-generation full calculation, read its rows, and roll back."""
    from app.services.ranking_calculator import (
        bulk_query_best_scores,
        check_dan_clearance,
        compute_ranking,
        upsert_user_ranking,
    )
    from app.services.rating_derived_data import rebuild_user_rating_derived_data

    async with engine.connect() as conn:
        transaction = await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False, join_transaction_mode="create_savepoint")
        try:
            for table_cfg in config.tables:
                scores = (await bulk_query_best_scores(table_cfg.table_id, session, user_id=user_id)).get(user_id, [])
                result = compute_ranking(table_cfg, config.exp_level_step, scores)
                result.user_id = user_id
                result.dan_title = await check_dan_clearance(user_id, table_cfg, config, session)
                await upsert_user_ranking(result, table_cfg.table_id, session)
            await rebuild_user_rating_derived_data(user_id, config, session)
            await session.flush()

            class _Bound:
                def connect(self):
                    return _Conn()

            class _Conn:
                async def __aenter__(self):
                    return conn

                async def __aexit__(self, *_exc):
                    return False

            return await _snapshot(_Bound(), user_id)
        finally:
            await session.close()
            await transaction.rollback()


async def _publish(engine, user_id, config) -> None:
    from app.services.recalc_generation import calculate_and_publish

    assert await calculate_and_publish(engine, user_id, config)
    async with engine.connect() as conn:
        requested, applied = (await conn.execute(text(
            "SELECT requested_version, applied_version FROM user_ranking_recalc_state WHERE user_id=:uid"
        ), {"uid": user_id})).one()
    assert requested == applied


def _score(exscore: int) -> dict:
    return {"exscore": exscore, "rate": rate_from_exscore(exscore, NOTES), "rank": rank_from_exscore(exscore, NOTES)}


@pytest.mark.parametrize("seed", [7, 2026])
@pytest.mark.asyncio
async def test_incremental_publication_matches_full_and_legacy(monkeypatch, seed):
    """Sync scope → partial/carry publication equals full and legacy results."""
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.routers.sync import SyncRequest, sync_data
    from app.services import rating_derived_data, recalc_generation
    from app.services.ranking_config import load_ranking_config
    from app.services.recalc_generation import request_full
    from app.services.table_import import upsert_courses, upsert_fumens
    from app.tasks.ranking_calculator import recalculate_user_rankings

    rng = random.Random(seed)
    engine = create_async_engine(url)
    monkeypatch.setattr(recalculate_user_rankings, "delay", lambda _value: None)
    async with engine.connect() as conn:
        if await conn.scalar(text("SELECT COUNT(*) FROM difficulty_tables WHERE slug = ANY(:slugs)"), {"slugs": CONFIG_SLUGS}):
            pytest.skip("Configured ranking slugs already exist in the disposable database")
    uid = uuid.uuid4()
    table_ids = {slug: uuid.uuid4() for slug in CONFIG_SLUGS}
    today = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    sat = [{"md5": uuid.uuid4().hex, "sha256": (uuid.uuid4().hex * 2) if i % 3 else None, "level": str(i % 13)} for i in range(10)]
    aery = [{"md5": uuid.uuid4().hex, "sha256": uuid.uuid4().hex * 2, "level": f"LEVEL {i + 10}"} for i in range(6)]
    shared = {"md5": sat[1]["md5"], "sha256": sat[1]["sha256"], "level": "LEVEL 18"}
    course_md5s = [sat[i]["md5"] for i in range(4)]
    built = []
    real_build = rating_derived_data._build_user_table_rating_derived_rows

    async def spy_build(user_id, table_cfg, db, excluded_dates, **kwargs):
        built.append((table_cfg.slug, kwargs.get("start_date")))
        return await real_build(user_id, table_cfg, db, excluded_dates, **kwargs)

    monkeypatch.setattr(rating_derived_data, "_build_user_table_rating_derived_rows", spy_build)
    try:
        async with engine.begin() as conn:
            for slug, table_id in table_ids.items():
                await conn.execute(text("INSERT INTO difficulty_tables (id, name, slug, is_default) VALUES (:id, :name, :slug, false)"),
                                   {"id": table_id, "name": f"test-{slug}", "slug": slug})
            first = (today - timedelta(days=60)).isoformat()
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin, first_synced_at) VALUES (:id, :name, true, false, CAST(:first AS jsonb))"),
                               {"id": uid, "name": f"test-{uid}", "first": json.dumps({"lr2": first, "beatoraja": first})})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await upsert_fumens(session, table_ids["satellite"], sat)
            await upsert_fumens(session, table_ids["5aery"], [*aery, shared])
            await upsert_courses(session, table_ids["satellite"], [{"name": "Satellite Skill Analyzer 2nd sl0", "md5": course_md5s}])
            await session.commit()
            config = await load_ranking_config(session)

        # Seed a multi-month history directly (prior syncs): LR2 md5-only rows use synced_at.
        charts = [*sat, *aery]
        async with engine.begin() as conn:
            fumen_ids = dict((await conn.execute(text("SELECT md5, fumen_id FROM fumens WHERE md5 = ANY(:md5s)"), {"md5s": [c["md5"] for c in charts]})).all())
            for _ in range(70):
                chart = rng.choice(charts)
                when = today - timedelta(days=rng.randrange(1, 59), hours=rng.randrange(0, 10))
                lr2 = chart["sha256"] is None or rng.random() < 0.3
                exscore = rng.randrange(900, 1900)
                await conn.execute(text("""
                    INSERT INTO user_scores (user_id, client_type, fumen_sha256, fumen_md5, fumen_id, clear_type, exscore, rate, rank,
                                             min_bp, play_count, recorded_at, synced_at, scorehash)
                    VALUES (:uid, :ct, :sha, :md5, :fid, :clear, :exscore, :rate, :rank, :bp, 1, :rec, :synced, :scorehash)
                """), {"uid": uid, "ct": "lr2" if lr2 else "beatoraja", "sha": None if lr2 else chart["sha256"], "md5": chart["md5"],
                       "fid": fumen_ids[chart["md5"]], "clear": rng.randrange(1, 8), "bp": rng.randrange(0, 120),
                       "rec": None if lr2 else when, "synced": when if lr2 else today - timedelta(days=59),
                       "scorehash": None if lr2 else uuid.uuid4().hex, **_score(exscore)})
            await request_full(conn, uid)
        await _publish(engine, uid, config)
        assert await _snapshot(engine, uid) == await _legacy_reference(engine, uid, config)
        built.clear()

        # Sync mutations: back-dated scorelog improvement, LR2 new play, same-day merge, course clear.
        back = today - timedelta(days=17)
        async with engine.connect() as conn:
            merge_day = (await conn.execute(text("""
                SELECT recorded_at, fumen_sha256, fumen_md5 FROM user_scores
                WHERE user_id=:uid AND client_type='beatoraja' AND fumen_sha256 IS NOT NULL ORDER BY recorded_at LIMIT 1
            """), {"uid": uid})).one()
        items = [
            {"client_type": "beatoraja", "fumen_sha256": sat[2]["sha256"] or sat[4]["sha256"], "fumen_md5": (sat[2] if sat[2]["sha256"] else sat[4])["md5"],
             "clear_type": 7, "exscore": 1990, "min_bp": 0, "recorded_at": back.isoformat(), "scorehash": uuid.uuid4().hex, "play_count": 9},
            {"client_type": "lr2", "fumen_md5": aery[0]["md5"], "clear_type": 7, "exscore": 1995, "min_bp": 0, "play_count": 9},
            {"client_type": "beatoraja", "fumen_sha256": merge_day.fumen_sha256, "fumen_md5": merge_day.fumen_md5, "clear_type": 7,
             "exscore": 1999, "min_bp": 0, "recorded_at": (merge_day.recorded_at + timedelta(minutes=5)).isoformat(), "play_count": 9},
            {"client_type": "lr2", "fumen_hash_others": "f" * 32 + "".join(course_md5s), "clear_type": 5, "exscore": 3000, "play_count": 1},
        ]
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await sync_data(SyncRequest(scores=items, player_stats=[], is_final_batch=True), False, SimpleNamespace(id=uid), session)
        async with engine.connect() as conn:
            state = (await conn.execute(text("SELECT dirty_from, affected_table_ids, force_full FROM user_ranking_recalc_state WHERE user_id=:uid"), {"uid": uid})).one()
        expected_from = min(back.date(), merge_day.recorded_at.astimezone(UTC).date())
        assert state.force_full is False
        assert state.dirty_from == expected_from
        assert set(state.affected_table_ids) == {str(table_ids["satellite"]), str(table_ids["5aery"])}

        await _publish(engine, uid, config)
        assert sorted(built) == sorted([("5aery", expected_from), ("satellite", expected_from)])
        incremental = await _snapshot(engine, uid)
        assert incremental == await _legacy_reference(engine, uid, config)
        assert any(row[-1] for row in incremental["rankings"])  # dan title published from the course clear

        # A later sync touching only 5aery carries satellite (and empty tables) forward.
        built.clear()
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await sync_data(SyncRequest(scores=[{"client_type": "lr2", "fumen_md5": aery[3]["md5"], "clear_type": 6,
                                                  "exscore": 1700, "min_bp": 3, "play_count": 4}], player_stats=[], is_final_batch=True),
                            False, SimpleNamespace(id=uid), session)
        await _publish(engine, uid, config)
        assert built == [("5aery", today.date())]
        carried = await _snapshot(engine, uid)
        assert carried == await _legacy_reference(engine, uid, config)

        # Shared content change (level edit) forces a full replay of that table at the next calculation.
        async with AsyncSession(engine, expire_on_commit=False) as session:
            changed = [dict(chart, level="12") if chart is sat[5] else chart for chart in sat]
            await upsert_fumens(session, table_ids["satellite"], changed)
            await session.commit()
        built.clear()
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await sync_data(SyncRequest(scores=[{"client_type": "lr2", "fumen_md5": aery[4]["md5"], "clear_type": 6,
                                                  "exscore": 1750, "min_bp": 2, "play_count": 2}], player_stats=[], is_final_batch=True),
                            False, SimpleNamespace(id=uid), session)
        await _publish(engine, uid, config)
        assert sorted(built) == sorted([("5aery", today.date()), ("satellite", None)])
        assert await _snapshot(engine, uid) == await _legacy_reference(engine, uid, config)

        # Forced full publication from the same inputs is identical to the incremental result.
        final_incremental = await _snapshot(engine, uid)
        async with engine.begin() as conn:
            await request_full(conn, uid)
        await _publish(engine, uid, config)
        assert await _snapshot(engine, uid) == final_incremental
        assert recalc_generation._MAX_PUBLICATION_ROUNDS >= 1
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM courses WHERE source_table_id = ANY(:ids)"), {"ids": list(table_ids.values())})
            await conn.execute(text("DELETE FROM fumens WHERE md5 = ANY(:md5s)"), {"md5s": [c["md5"] for c in [*sat, *aery]]})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id = ANY(:ids)"), {"ids": list(table_ids.values())})
            await conn.execute(text("DELETE FROM ranking_content_revisions WHERE table_id = ANY(:ids)"), {"ids": list(table_ids.values())})
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", [{"order": 1}, {"at": None}])
async def test_stored_bmz_history_without_time_forces_full_scope(entry):
    """A SQL NULL validity result must not silently permit a partial rebuild."""
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.routers.sync import _RankingScope

    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username) VALUES (:uid, :name)"),
                               {"uid": uid, "name": f"missing-time-{uid}"})
            row_id = await conn.scalar(text("""
                INSERT INTO user_scores (user_id, client_type, clear_type, recorded_at, options)
                VALUES (:uid, 'bmz_beatoraja', 5, now(), CAST(:options AS jsonb)) RETURNING id
            """), {"uid": uid, "options": json.dumps({"bmz_state_history": [entry]})})
            scope = _RankingScope()
            scope.touch(row_id, SimpleNamespace(client_type="bmz_beatoraja", fumen_sha256=None, fumen_md5=None))
            await scope.mark(conn, uid)
            assert await conn.scalar(text("SELECT force_full FROM user_ranking_recalc_state WHERE user_id=:uid"), {"uid": uid})
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:uid"), {"uid": uid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_bmz_state_history_times_bound_the_dirty_date():
    """Old and new BMZ state-history times participate in the dirty date."""
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.routers.sync import _RankingScope

    engine = create_async_engine(url)
    uid, tid, fid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    md5, sha = uuid.uuid4().hex, uuid.uuid4().hex * 2
    played = datetime(2026, 3, 20, 12, tzinfo=UTC)
    new_history = datetime(2026, 3, 10, 1, tzinfo=UTC)   # stored on the row after the update
    old_history = datetime(2026, 3, 5, 23, tzinfo=UTC)   # present only before the update
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": tid})
            await conn.execute(text("INSERT INTO fumens (fumen_id, md5, sha256) VALUES (:id, :md5, :sha)"), {"id": fid, "md5": md5, "sha": sha})
            await conn.execute(text("INSERT INTO fumen_table_entries (fumen_id, table_id, level) VALUES (:fid, :tid, '1')"), {"fid": fid, "tid": tid})
            row_id = await conn.scalar(text("""
                INSERT INTO user_scores (user_id, client_type, fumen_sha256, fumen_md5, fumen_id, clear_type, exscore,
                                         recorded_at, synced_at, scorehash, options)
                VALUES (:uid, 'bmz_beatoraja', :sha, :md5, :fid, 5, 1000, :played, :played, :hash, CAST(:options AS jsonb))
                RETURNING id
            """), {"uid": uid, "sha": sha, "md5": md5, "fid": fid, "played": played, "hash": uuid.uuid4().hex,
                   "options": json.dumps({"bmz_event_order": 1, "bmz_state_history": [{"at": new_history.timestamp(), "order": 1}]})})
            scope = _RankingScope()
            old = SimpleNamespace(recorded_at=played, synced_at=played, fumen_id=fid,
                                  options={"bmz_state_history": [{"at": old_history.timestamp(), "order": 1}]})
            scope.touch(row_id, SimpleNamespace(fumen_sha256=sha, fumen_md5=md5, client_type="bmz_beatoraja"), old=old)
            await scope.mark(conn, uid)
            state = (await conn.execute(text("SELECT dirty_from, affected_table_ids, force_full FROM user_ranking_recalc_state WHERE user_id=:uid"), {"uid": uid})).one()
            assert state.dirty_from == date(2026, 3, 5)
            assert state.affected_table_ids == [str(tid)]
            assert state.force_full is False

            # Without the old state, the stored history time (earlier than the play) still bounds it.
            scope = _RankingScope()
            scope.touch(row_id, SimpleNamespace(fumen_sha256=sha, fumen_md5=md5, client_type="bmz_beatoraja"))
            await conn.execute(text("UPDATE user_ranking_recalc_state SET applied_version = requested_version WHERE user_id=:uid"), {"uid": uid})
            await scope.mark(conn, uid)
            assert await conn.scalar(text("SELECT dirty_from FROM user_ranking_recalc_state WHERE user_id=:uid"), {"uid": uid}) == date(2026, 3, 10)
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM fumens WHERE fumen_id=:id"), {"id": fid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": tid})
        await engine.dispose()

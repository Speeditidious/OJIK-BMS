"""P4 failure, connection-loss and timeout behavior of the coordinated publisher.

Runs only against an explicitly disposable PostgreSQL database. A crash or lost
physical connection at any point must leave the previous publication and the
durable request intact, release the advisory lock, return nothing modified to
the pool and allow a later attempt to publish without a new sync.
"""
import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

CONFIG_SLUGS = ["5aery", "satellite", "stella", "balgwang", "new_balgwang", "overjoy"]


def _disposable_url() -> str | None:
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not url:
        return None
    parsed = make_url(url)
    if (parsed.drivername == "postgresql+asyncpg" and parsed.host in {"127.0.0.1", "localhost"}
            and parsed.database in {"sync_opt_test", "ojik_bms_test"}):
        return url
    return None


@pytest_asyncio.fixture
async def seeded():
    """One user with real configured tables, scores and a published generation."""
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.ranking_config import load_ranking_config
    from app.services.recalc_generation import calculate_and_publish, request_full
    from app.services.table_import import upsert_fumens

    engine = create_async_engine(url)
    async with engine.connect() as conn:
        if await conn.scalar(text("SELECT COUNT(*) FROM difficulty_tables WHERE slug = ANY(:slugs)"), {"slugs": CONFIG_SLUGS}):
            await engine.dispose()
            pytest.skip("Configured ranking slugs already exist in the disposable database")
    uid = uuid.uuid4()
    table_ids = {slug: uuid.uuid4() for slug in CONFIG_SLUGS}
    charts = [{"md5": uuid.uuid4().hex, "sha256": uuid.uuid4().hex * 2, "level": str(i)} for i in range(6)]
    now = datetime.now(UTC)
    try:
        async with engine.begin() as conn:
            for slug, table_id in table_ids.items():
                await conn.execute(text("INSERT INTO difficulty_tables (id, name, slug, is_default) VALUES (:id, :name, :slug, false)"),
                                   {"id": table_id, "name": f"test-{slug}", "slug": slug})
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"),
                               {"id": uid, "name": f"test-{uid}"})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await upsert_fumens(session, table_ids["satellite"], charts)
            await session.commit()
            config = await load_ranking_config(session)
        async with engine.begin() as conn:
            for day, chart in enumerate(charts):
                await conn.execute(text("""
                    INSERT INTO user_scores (user_id, client_type, fumen_sha256, fumen_md5, fumen_id, clear_type, exscore, rate, rank,
                                             min_bp, recorded_at, synced_at, scorehash)
                    SELECT :uid, 'beatoraja', f.sha256, f.md5, f.fumen_id, 5, 1500, 75.0, 'A', 20, :rec, :rec, :hash
                    FROM fumens f WHERE f.md5 = :md5
                """), {"uid": uid, "md5": chart["md5"], "rec": now - timedelta(days=10 - day), "hash": uuid.uuid4().hex})
            await request_full(conn, uid)
        assert await calculate_and_publish(engine, uid, config)
        yield {"engine": engine, "uid": uid, "config": config, "charts": charts, "url": url}
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM fumens WHERE md5 = ANY(:md5s)"), {"md5s": [c["md5"] for c in charts]})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id = ANY(:ids)"), {"ids": list(table_ids.values())})
            await conn.execute(text("DELETE FROM ranking_content_revisions WHERE table_id = ANY(:ids)"), {"ids": list(table_ids.values())})
        await engine.dispose()


async def _state(engine, uid):
    async with engine.connect() as conn:
        return (await conn.execute(text("""
            SELECT requested_version, applied_version, published_version, force_full, dirty_from
            FROM user_ranking_recalc_state WHERE user_id=:uid
        """), {"uid": uid})).one()


async def _published_rows(engine, uid):
    async with engine.connect() as conn:
        rankings = (await conn.execute(text("SELECT table_id, exp, rating, source_version FROM user_rankings WHERE user_id=:uid ORDER BY table_id"), {"uid": uid})).all()
        checkpoints = (await conn.execute(text("SELECT table_id, effective_date, exp, rating FROM user_table_rating_checkpoints WHERE user_id=:uid ORDER BY 1, 2"), {"uid": uid})).all()
        derived = (await conn.execute(text("SELECT table_id, source_version FROM user_rating_derived_state WHERE user_id=:uid ORDER BY 1"), {"uid": uid})).all()
    return [tuple(r) for r in rankings], [tuple(r) for r in checkpoints], [tuple(r) for r in derived]


async def _new_play(engine, uid, chart):
    """Commit a newer score with its generation exactly like a sync batch."""
    from app.services.recalc_generation import finalize, mark_dirty

    async with engine.begin() as conn:
        await conn.execute(text("""
            INSERT INTO user_scores (user_id, client_type, fumen_sha256, fumen_md5, fumen_id, clear_type, exscore, rate, rank,
                                     min_bp, recorded_at, synced_at, scorehash)
            SELECT :uid, 'beatoraja', f.sha256, f.md5, f.fumen_id, 7, 1990, 99.5, 'AAA', 0, now(), now(), :hash
            FROM fumens f WHERE f.md5 = :md5
        """), {"uid": uid, "md5": chart["md5"], "hash": uuid.uuid4().hex})
        await mark_dirty(conn, uid, datetime.now(UTC).date(),
                         {uuid.UUID(str(v)) for v in (await conn.execute(text("SELECT table_id FROM fumen_table_entries fte JOIN fumens f USING (fumen_id) WHERE f.md5=:md5"), {"md5": chart["md5"]})).scalars()})
        await finalize(conn, uid)


async def _lock_is_free(engine, uid) -> bool:
    from app.services.recalc_generation import ranking_lock

    async with ranking_lock(engine, uid) as owner:
        return owner is not None


@pytest.mark.asyncio
async def test_crash_during_calculation_keeps_publication_and_releases_lock(seeded, monkeypatch):
    from app.services import ranking_calculator
    from app.services.recalc_generation import calculate_and_publish

    engine, uid, config = seeded["engine"], seeded["uid"], seeded["config"]
    before_rows = await _published_rows(engine, uid)
    await _new_play(engine, uid, seeded["charts"][0])
    pending = await _state(engine, uid)
    assert pending.requested_version > pending.applied_version

    def crash(*_args, **_kwargs):
        raise RuntimeError("worker crashed during calculation")

    with monkeypatch.context() as patch:
        patch.setattr(ranking_calculator, "compute_ranking", crash)
        with pytest.raises(RuntimeError):
            await calculate_and_publish(engine, uid, config)
    assert await _published_rows(engine, uid) == before_rows
    assert tuple(await _state(engine, uid)) == tuple(pending)
    assert await _lock_is_free(engine, uid)
    # Recovery needs no new sync: the durable request is published on retry.
    assert await calculate_and_publish(engine, uid, config)
    recovered = await _state(engine, uid)
    assert recovered.applied_version == pending.requested_version
    assert await _published_rows(engine, uid) != before_rows


@pytest.mark.asyncio
async def test_failure_after_partial_publication_writes_rolls_back_everything(seeded, monkeypatch):
    from app.services import recalc_generation

    engine, uid, config = seeded["engine"], seeded["uid"], seeded["config"]
    before_rows = await _published_rows(engine, uid)
    await _new_play(engine, uid, seeded["charts"][1])
    pending = await _state(engine, uid)

    async def fail(*_args, **_kwargs):
        raise RuntimeError("publication failed after row writes")

    with monkeypatch.context() as patch:
        patch.setattr(recalc_generation, "publish_generation", fail)
        with pytest.raises(RuntimeError):
            await recalc_generation.calculate_and_publish(engine, uid, config)
    assert await _published_rows(engine, uid) == before_rows
    assert tuple(await _state(engine, uid)) == tuple(pending)
    assert await _lock_is_free(engine, uid)
    assert await recalc_generation.calculate_and_publish(engine, uid, config)
    assert (await _state(engine, uid)).applied_version == pending.requested_version


@pytest.mark.asyncio
async def test_lost_physical_connection_cannot_publish_or_leak_lock(seeded, monkeypatch):
    """Terminating the lock-owning backend mid-calculation aborts the candidate."""
    from app.services import ranking_calculator
    from app.services.recalc_generation import calculate_and_publish

    engine, uid, config = seeded["engine"], seeded["uid"], seeded["config"]
    before_rows = await _published_rows(engine, uid)
    await _new_play(engine, uid, seeded["charts"][2])
    pending = await _state(engine, uid)
    real = ranking_calculator.bulk_query_best_scores
    entered, proceed = asyncio.Event(), asyncio.Event()
    pids: list[int] = []
    drivers = []

    async def paused(table_id, db, user_id=None):
        if not entered.is_set():
            pids.append(await db.scalar(text("SELECT pg_backend_pid()")))
            connection = await db.connection()
            drivers.append((await connection.get_raw_connection()).driver_connection)
            entered.set()
            await proceed.wait()
        return await real(table_id, db, user_id=user_id)

    with monkeypatch.context() as patch:
        patch.setattr(ranking_calculator, "bulk_query_best_scores", paused)
        task = asyncio.create_task(calculate_and_publish(engine, uid, config))
        await asyncio.wait_for(entered.wait(), 5)
        async with engine.connect() as admin:
            assert await admin.scalar(text("SELECT pg_terminate_backend(:pid)"), {"pid": pids[0]})
            await admin.commit()
        async def wait_closed():
            while not drivers[0].is_closed():
                await asyncio.sleep(0.001)

        # Termination reaches asyncpg asynchronously; resume only after receipt,
        # avoiding a race with the driver's connection-termination callback.
        await asyncio.wait_for(wait_closed(), 5)
        proceed.set()
        with pytest.raises(Exception) as raised:
            await asyncio.wait_for(task, 10)
        # The calculation itself observed the lost connection (not an unrelated error).
        assert "connection" in repr(raised.value).lower() or "terminat" in repr(raised.value).lower(), repr(raised.value)
    assert await _published_rows(engine, uid) == before_rows
    assert tuple(await _state(engine, uid)) == tuple(pending)
    # The session advisory lock died with its backend; nothing leaked into the pool.
    assert await _lock_is_free(engine, uid)
    async with engine.connect() as conn:
        held = await conn.scalar(text("SELECT COUNT(*) FROM pg_locks WHERE locktype = 'advisory' AND granted"))
    assert held == 0
    assert await calculate_and_publish(engine, uid, config)
    assert (await _state(engine, uid)).applied_version == pending.requested_version


@pytest.mark.asyncio
async def test_reconnected_connection_cannot_publish_without_original_lock(seeded, monkeypatch):
    """Losing the physical connection after calculation must never publish on a replacement."""
    from app.services import recalc_generation

    engine, uid, config = seeded["engine"], seeded["uid"], seeded["config"]
    before_rows = await _published_rows(engine, uid)
    await _new_play(engine, uid, seeded["charts"][0])
    pending = await _state(engine, uid)
    original = recalc_generation._calculate_candidate

    async def disconnected(conn, user_id, ranking_config):
        candidate = await original(conn, user_id, ranking_config)
        # The calculation's transaction has ended. SQLAlchemy would transparently
        # reconnect this logical connection on the next execute, without its lock.
        await conn.invalidate()
        return candidate

    with monkeypatch.context() as patch:
        patch.setattr(recalc_generation, "_calculate_candidate", disconnected)
        with pytest.raises(Exception):
            await recalc_generation.calculate_and_publish(engine, uid, config)
    assert await _published_rows(engine, uid) == before_rows
    assert tuple(await _state(engine, uid)) == tuple(pending)
    assert await _lock_is_free(engine, uid)
    assert await recalc_generation.calculate_and_publish(engine, uid, config)


@pytest.mark.asyncio
async def test_dedicated_connection_disables_session_timeouts_and_is_discarded(seeded):
    """Timeouts are off only on the lock connection, which never returns to the pool."""
    from app.services.recalc_generation import ranking_lock

    engine, uid = seeded["engine"], seeded["uid"]
    async with engine.connect() as conn:
        await conn.execute(text("SET statement_timeout = '7s'"))
        await conn.commit()
    async with ranking_lock(engine, uid) as owner:
        settings = (await owner.execute(text("""
            SELECT current_setting('idle_in_transaction_session_timeout'), current_setting('idle_session_timeout'),
                   current_setting('statement_timeout'), pg_backend_pid()
        """))).one()
        assert settings[:3] == ("0", "0", "0")
        lock_pid = settings[3]
    pool_pids = set()
    for _ in range(3):
        async with engine.connect() as conn:
            pool_pids.add(await conn.scalar(text("SELECT pg_backend_pid()")))
            assert await conn.scalar(text("SELECT current_setting('idle_session_timeout')")) in {"0", "0ms"}
    assert lock_pid not in pool_pids


@pytest.mark.asyncio
async def test_new_sync_during_calculation_is_retained_for_follow_up(seeded, monkeypatch):
    """Publishing G cannot consume G+1 committed while G was being calculated."""
    from app.services import ranking_calculator
    from app.services.recalc_generation import calculate_and_publish

    engine, uid, config = seeded["engine"], seeded["uid"], seeded["config"]
    await _new_play(engine, uid, seeded["charts"][3])
    first = await _state(engine, uid)
    real = ranking_calculator.bulk_query_best_scores
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def paused(table_id, db, user_id=None):
        if not entered.is_set():
            entered.set()
            await proceed.wait()
        return await real(table_id, db, user_id=user_id)

    with monkeypatch.context() as patch:
        patch.setattr(ranking_calculator, "bulk_query_best_scores", paused)
        task = asyncio.create_task(calculate_and_publish(engine, uid, config))
        await asyncio.wait_for(entered.wait(), 5)
        await _new_play(engine, uid, seeded["charts"][4])
        proceed.set()
        assert await asyncio.wait_for(task, 10)
    after = await _state(engine, uid)
    assert after.applied_version == first.requested_version
    assert after.requested_version == first.requested_version + 1
    assert after.dirty_from is not None and after.force_full is False
    assert await calculate_and_publish(engine, uid, config)
    final = await _state(engine, uid)
    assert final.applied_version == final.requested_version and final.dirty_from is None
    # The newest play is visible in the final publication.
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT MAX(effective_date) FROM user_table_rating_checkpoints WHERE user_id=:uid"), {"uid": uid}) == datetime.now(UTC).date()
    assert json.dumps(True)


@pytest.mark.asyncio
async def test_admin_play_data_reset_records_full_rebuild_and_publishes(seeded):
    """An admin score reset must not leave the old ranking looking current."""
    from app.admin.views import _reset_users_and_request_rebuild
    from app.services.recalc_generation import calculate_and_publish

    engine, uid, config = seeded["engine"], seeded["uid"], seeded["config"]
    before = await _state(engine, uid)
    assert before.requested_version == before.applied_version
    async with AsyncSession(engine, expire_on_commit=False) as session:
        await _reset_users_and_request_rebuild(session, [uid], "beatoraja")
        await session.commit()
    after = await _state(engine, uid)
    assert after.requested_version > after.applied_version and after.force_full
    assert await calculate_and_publish(engine, uid, config)
    async with engine.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM user_table_rating_checkpoints WHERE user_id=:uid"), {"uid": uid}) == 0
        assert await conn.scalar(text("SELECT COALESCE(SUM(exp), 0) FROM user_rankings WHERE user_id=:uid"), {"uid": uid}) == 0

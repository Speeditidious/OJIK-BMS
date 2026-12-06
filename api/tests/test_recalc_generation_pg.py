"""Durable ranking-generation behavior against an explicitly disposable database."""
import os
import uuid
from datetime import date

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine


def _is_disposable_database(url: str) -> bool:
    """Only run write tests against explicitly named local test databases."""
    if not url:
        return False
    parsed = make_url(url)
    return (parsed.drivername == "postgresql+asyncpg" and parsed.host in {"127.0.0.1", "localhost"}
            and parsed.database in {"sync_opt_test", "ojik_bms_test"})


@pytest.mark.asyncio
async def test_overlapping_generation_keeps_dirty_scope_until_newer_publication():
    """Publishing an older snapshot cannot consume a later committed change."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.recalc_generation import mark_dirty, publish_generation

    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, date(2025, 1, 2), None)
            await mark_dirty(conn, uid, date(2025, 1, 1), None)
            await publish_generation(conn, uid, 1)
            row = (await conn.execute(text("SELECT requested_version, applied_version, dirty_from FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
            assert tuple(row) == (2, 1, date(2025, 1, 1))
            await publish_generation(conn, uid, 2)
            row = (await conn.execute(text("SELECT requested_version, applied_version, dirty_from FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
            assert tuple(row) == (2, 2, None)
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_finalization_marks_prior_unfinished_changes_dispatchable():
    """An empty final request must make previously committed changes eligible."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.recalc_generation import finalize, mark_dirty

    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, date(2025, 1, 2), set())
            assert await finalize(conn, uid) is True
            row = (await conn.execute(text("SELECT requested_version, completed_version, applied_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
            assert tuple(row) == (1, 1, 0)
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_session_lock_excludes_second_publisher_and_releases():
    """A user's lock belongs to one physical PostgreSQL session at a time."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.recalc_generation import ranking_lock

    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with ranking_lock(engine, uid) as owner:
            assert owner is not None
            async with ranking_lock(engine, uid) as contender:
                assert contender is None
        async with ranking_lock(engine, uid) as next_owner:
            assert next_owner is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_empty_ranking_build_publishes_generation():
    """A valid result with no tables still completes the requested generation."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.ranking_config import RankingConfig
    from app.services.recalc_generation import calculate_and_publish, mark_dirty

    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, None, None)
        config = RankingConfig(tables=[], exp_level_step=1, high_tier_rating_anchor=1)
        assert await calculate_and_publish(engine, uid, config)
        async with engine.begin() as conn:
            row = (await conn.execute(text("SELECT requested_version, applied_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
            assert tuple(row) == (1, 1)
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_empty_final_sync_finalizes_previous_batch(monkeypatch):
    """An empty final sync schedules an already committed unfinished generation."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.routers.sync import SyncRequest, sync_data
    from app.services.recalc_generation import mark_dirty
    from app.tasks.ranking_calculator import recalculate_user_rankings

    engine = create_async_engine(url)
    uid = uuid.uuid4()
    calls = []
    monkeypatch.setattr(recalculate_user_rankings, "delay", lambda value: calls.append(value))
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, None, None)
        async with AsyncSession(engine) as session:
            await sync_data(SyncRequest(scores=[], player_stats=[], is_final_batch=True), False, SimpleNamespace(id=uid), session)
        async with engine.begin() as conn:
            row = (await conn.execute(text("SELECT completed_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
            assert row[0] == 1
            assert calls == [str(uid)]
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_worker_publishes_requested_generation(monkeypatch):
    """A delivered ranking task publishes the durable requested generation."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from sqlalchemy.ext.asyncio import async_sessionmaker

    import app.core.database as database
    import app.services.ranking_config as ranking_config
    from app.services.recalc_generation import mark_dirty
    from app.tasks.ranking_calculator import _async_recalculate_user

    engine = create_async_engine(url)
    uid = uuid.uuid4()
    config = ranking_config.RankingConfig(tables=[], exp_level_step=1, high_tier_rating_anchor=1)
    async def fake_init(_db):
        return config
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "AsyncSessionLocal", async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(ranking_config, "init_ranking_config", fake_init)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, None, None)
        await _async_recalculate_user(uid)
        async with engine.begin() as conn:
            row = (await conn.execute(text("SELECT requested_version, applied_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
            assert tuple(row) == (1, 1)
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reconciler_reserves_abandoned_sync_once():
    """An abandoned batch becomes dispatchable after inactivity without duplicate reservations."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.recalc_generation import mark_dirty, reserve_due
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, None, None)
            await conn.execute(text("UPDATE user_ranking_recalc_state SET last_change_at=now()-interval '10 minutes' WHERE user_id=:id"), {"id": uid})
            assert uid in await reserve_due(conn)
            assert uid not in await reserve_due(conn)
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_full_rebuild_request_survives_active_publisher():
    """Bulk work coalesces as durable full scope while another owner holds the lock."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.recalc_generation import ranking_lock, request_full
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
        async with ranking_lock(engine, uid):
            async with engine.begin() as conn:
                await request_full(conn, uid)
                row = (await conn.execute(text("SELECT requested_version, completed_version, force_full FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
                assert tuple(row) == (1, 1, True)
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_empty_score_build_writes_zero_ranking_and_derived_state():
    """A configured table with no scores gets a complete zero result and state."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.ranking_config import (
        BonusConfig,
        RankingConfig,
        ReferenceCondition,
        TableRankingConfig,
    )
    from app.services.recalc_generation import calculate_and_publish, mark_dirty
    engine = create_async_engine(url)
    uid, table_id = uuid.uuid4(), uuid.uuid4()
    cfg = TableRankingConfig(slug="test", table_id=table_id, display_name="Test", display_order=1,
                             level_order=["LEVEL 1"], level_weights={"LEVEL 1": 1}, base_lamp_mult={"NOPLAY": 0},
                             upper_lamp_bonus={"NOPLAY": 0}, rank_mult={"F": 1},
                             bonus=BonusConfig(0, 0, 1, 1, 0, 1),
                             reference_20=ReferenceCondition("LEVEL 1", "NOPLAY", 0, "F", 0), c_table=1, top_n=20)
    config = RankingConfig(tables=[cfg], exp_level_step=100, high_tier_rating_anchor=20000)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": table_id})
            await mark_dirty(conn, uid, None, None)
        assert await calculate_and_publish(engine, uid, config)
        async with engine.begin() as conn:
            row = (await conn.execute(text("SELECT exp, rating, source_version FROM user_rankings WHERE user_id=:uid AND table_id=:tid"), {"uid": uid, "tid": table_id})).one()
            assert tuple(row) == (0, 0, 1)
            assert await conn.scalar(text("SELECT source_version FROM user_rating_derived_state WHERE user_id=:uid AND table_id=:tid"), {"uid": uid, "tid": table_id}) == 1
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": table_id})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_finalization_coalesces_repeated_queue_wakeups():
    """Repeated finalization preserves work but reserves only one initial wakeup."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.services.recalc_generation import finalize, mark_dirty
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, None, None)
            assert await finalize(conn, uid)
            assert not await finalize(conn, uid)
            row = (await conn.execute(text("SELECT completed_version, applied_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
            assert tuple(row) == (1, 0)
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_status_reports_nonfinal_generation_pending(monkeypatch):
    """A committed nonfinal change is pending even before it becomes dispatchable."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.routers import analysis
    from app.services.recalc_generation import mark_dirty
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    monkeypatch.setattr(analysis, "get_ranking_config", lambda: SimpleNamespace(tables=[SimpleNamespace(table_id=uuid.uuid4())]))
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, None, None)
        async with AsyncSession(engine) as session:
            result = await analysis.get_rating_update_status(date(2025, 1, 1), date(2025, 1, 2), uid, SimpleNamespace(id=uid), session)
            assert result["pending"] is True
            assert result["generation_identity"] == 1
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_history_missing_build_is_reserved_once(monkeypatch):
    """Repeated history reads schedule one durable initial build."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.routers import sync
    from app.routers.rankings import _published_history_status
    from app.services import rating_derived_data

    engine = create_async_engine(url)
    uid, tid = uuid.uuid4(), uuid.uuid4()
    calls = []
    monkeypatch.setattr(sync, "_schedule_ranking_recalculation", lambda user_id: calls.append(user_id))
    monkeypatch.setattr(rating_derived_data, "_ranking_config_fingerprint", lambda _config: "test")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            assert await _published_history_status(uid, tid, object(), session) == (False, True, 0)
            assert await _published_history_status(uid, tid, object(), session) == (False, True, 0)
            assert calls == [uid]
        async with engine.begin() as conn:
            row = (await conn.execute(text("SELECT requested_version, completed_version, applied_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
            assert tuple(row) == (1, 1, 0)
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_history_reads_reserve_one_missing_build(monkeypatch):
    """Concurrent read-side requests deduplicate the initial build in PostgreSQL."""
    import asyncio
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.routers import sync
    from app.routers.rankings import _published_history_status
    from app.services import rating_derived_data

    engine = create_async_engine(url)
    uid, tid = uuid.uuid4(), uuid.uuid4()
    calls = []
    monkeypatch.setattr(sync, "_schedule_ranking_recalculation", lambda user_id: calls.append(user_id))
    monkeypatch.setattr(rating_derived_data, "_ranking_config_fingerprint", lambda _config: "test")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
        async def read():
            async with AsyncSession(engine, expire_on_commit=False) as session:
                return await _published_history_status(uid, tid, object(), session)
        results = await asyncio.gather(read(), read())
        assert results == [(False, True, 0), (False, True, 0)]
        assert calls == [uid]
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_history_broker_outage_keeps_published_result_and_durable_retry(monkeypatch):
    """Slow broker dispatch cannot delay published history or erase its retry."""
    import asyncio
    import threading
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.user import User
    from app.routers import rankings, sync
    from app.services import rating_derived_data
    from app.services.recalc_generation import reserve_due

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid, tid = uuid.uuid4(), uuid.uuid4()
    started, release = threading.Event(), threading.Event()
    table = SimpleNamespace(table_id=tid, slug="test", max_level=10)
    config = SimpleNamespace(exp_level_step=100, get_table_by_slug=lambda _: table)
    monkeypatch.setattr(rankings, "_get_config_or_503", lambda: config)
    monkeypatch.setattr(rating_derived_data, "_ranking_config_fingerprint", lambda _config: "test")

    def blocked_broker(_user_id):
        started.set()
        release.wait(3)

    async def stored(*_args):
        return [SimpleNamespace(date=date(2026, 1, 1), exp=1, exp_level=0, rating=2, rating_norm=0.1)]

    monkeypatch.setattr(sync, "_queue_ranking_recalculation", blocked_broker)
    monkeypatch.setattr(rankings, "fetch_user_table_rating_history_points", stored)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": tid})
            await conn.execute(text("INSERT INTO user_ranking_recalc_state (user_id, requested_version, completed_version, applied_version) VALUES (:id, 2, 2, 1)"), {"id": uid})
            await conn.execute(text("INSERT INTO user_rankings (user_id, table_id, source_version) VALUES (:uid, :tid, 1)"), {"uid": uid, "tid": tid})
            await conn.execute(text("INSERT INTO user_rating_derived_state (user_id, table_id, schema_version, config_fingerprint, source_version) VALUES (:uid, :tid, :version, 'test', 1)"), {"uid": uid, "tid": tid, "version": rating_derived_data.RATING_DERIVED_SCHEMA_VERSION})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            user = await session.get(User, uid)
            response = await asyncio.wait_for(rankings.get_ranking_history("test", date(2026, 1, 1), date(2026, 1, 2), None, user, session), timeout=1)
            assert response["pending"] and response["points"][0]["rating"] == 2
            assert await asyncio.to_thread(started.wait, 1)
        async with engine.begin() as conn:
            row = (await conn.execute(text("SELECT requested_version, applied_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
            assert tuple(row) == (2, 1)
            await conn.execute(text("UPDATE user_ranking_recalc_state SET next_retry_at = now() - interval '1 second' WHERE user_id=:id"), {"id": uid})
            assert uid in await reserve_due(conn)
    finally:
        release.set()
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": tid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_history_publication_interleaving_keeps_identity_and_points_coherent(monkeypatch):
    """A publication between metadata and history reads cannot mix generations."""
    import asyncio
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.user import User
    from app.routers import rankings
    from app.services import rating_derived_data

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid, tid = uuid.uuid4(), uuid.uuid4()
    table = SimpleNamespace(table_id=tid, slug="test", max_level=10)
    config = SimpleNamespace(exp_level_step=100, get_table_by_slug=lambda _: table)
    monkeypatch.setattr(rankings, "_get_config_or_503", lambda: config)
    monkeypatch.setattr(rating_derived_data, "_ranking_config_fingerprint", lambda _config: "test")
    entered, proceed = asyncio.Event(), asyncio.Event()
    original_fetch = rankings.fetch_user_table_rating_history_points

    async def paused_fetch(*args):
        entered.set()
        await proceed.wait()
        return await original_fetch(*args)

    monkeypatch.setattr(rankings, "fetch_user_table_rating_history_points", paused_fetch)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": tid})
            await conn.execute(text("INSERT INTO user_ranking_recalc_state (user_id, requested_version, completed_version, applied_version) VALUES (:id, 1, 1, 1)"), {"id": uid})
            await conn.execute(text("INSERT INTO user_rankings (user_id, table_id, source_version) VALUES (:uid, :tid, 1)"), {"uid": uid, "tid": tid})
            await conn.execute(text("INSERT INTO user_rating_derived_state (user_id, table_id, schema_version, config_fingerprint, source_version) VALUES (:uid, :tid, :version, 'test', 1)"), {"uid": uid, "tid": tid, "version": rating_derived_data.RATING_DERIVED_SCHEMA_VERSION})
            await conn.execute(text("INSERT INTO user_table_rating_checkpoints (user_id, table_id, effective_date, exp, rating) VALUES (:uid, :tid, '2026-01-01', 1, 2)"), {"uid": uid, "tid": tid})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            user = await session.get(User, uid)
            task = asyncio.create_task(rankings.get_ranking_history("test", date(2026, 1, 1), date(2026, 1, 1), None, user, session))
            await asyncio.wait_for(entered.wait(), 2)
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE user_ranking_recalc_state SET requested_version=2, completed_version=2, applied_version=2 WHERE user_id=:id"), {"id": uid})
                await conn.execute(text("UPDATE user_rankings SET source_version=2 WHERE user_id=:id"), {"id": uid})
                await conn.execute(text("UPDATE user_rating_derived_state SET source_version=2 WHERE user_id=:id"), {"id": uid})
                await conn.execute(text("UPDATE user_table_rating_checkpoints SET exp=10, rating=20 WHERE user_id=:id"), {"id": uid})
            proceed.set()
            response = await asyncio.wait_for(task, 2)
            assert response["generation_identity"] == 1
            assert response["points"][0]["rating"] == 2
    finally:
        proceed.set()
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": tid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_history_coverage_rejects_mismatched_versions_but_allows_legacy(monkeypatch):
    """Nonlegacy stored rows must cover the published generation on both tables."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ranking import UserRankingRecalcState
    from app.routers.rankings import _history_build_compatible
    from app.services import rating_derived_data

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid, tid = uuid.uuid4(), uuid.uuid4()
    monkeypatch.setattr(rating_derived_data, "_ranking_config_fingerprint", lambda _config: "test")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": tid})
            await conn.execute(text("INSERT INTO user_ranking_recalc_state (user_id, requested_version, completed_version, applied_version) VALUES (:id, 2, 2, 2)"), {"id": uid})
            await conn.execute(text("INSERT INTO user_rankings (user_id, table_id, source_version) VALUES (:uid, :tid, 2)"), {"uid": uid, "tid": tid})
            await conn.execute(text("INSERT INTO user_rating_derived_state (user_id, table_id, schema_version, config_fingerprint, source_version) VALUES (:uid, :tid, :version, 'test', 1)"), {"uid": uid, "tid": tid, "version": rating_derived_data.RATING_DERIVED_SCHEMA_VERSION})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            state = await session.get(UserRankingRecalcState, uid)
            assert not await _history_build_compatible(uid, tid, object(), state, session)
            state.legacy = True
            assert await _history_build_compatible(uid, tid, object(), state, session)
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": tid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_read_wakeup_does_not_promote_active_nonfinal_upload():
    """A read cannot prematurely finalize a recently changed batch."""
    from app.services.recalc_generation import mark_dirty, reserve_read_wakeup

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, None, None)
            assert not await reserve_read_wakeup(conn, uid)
            completed = await conn.scalar(text("SELECT completed_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})
            assert completed == 0
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_aggregate_publication_interleaving_keeps_identity_and_counts_coherent(monkeypatch):
    """Published aggregate rows and their generation must share one snapshot."""
    import asyncio
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.user import User
    from app.routers import analysis
    from app.services import rating_derived_data

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid, tid = uuid.uuid4(), uuid.uuid4()
    config = SimpleNamespace(tables=[SimpleNamespace(table_id=tid)])
    monkeypatch.setattr(analysis, "get_ranking_config", lambda: config)
    monkeypatch.setattr(rating_derived_data, "_ranking_config_fingerprint", lambda _config: "test")
    analysis._RATING_UPDATES_AGG_CACHE.clear()
    entered, proceed = asyncio.Event(), asyncio.Event()
    original_fetch = analysis.fetch_user_rating_update_daily

    async def paused_fetch(*args):
        entered.set()
        await proceed.wait()
        return await original_fetch(*args)

    monkeypatch.setattr(analysis, "fetch_user_rating_update_daily", paused_fetch)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": tid})
            await conn.execute(text("INSERT INTO user_ranking_recalc_state (user_id, requested_version, completed_version, applied_version) VALUES (:id, 1, 1, 1)"), {"id": uid})
            await conn.execute(text("INSERT INTO user_rankings (user_id, table_id, source_version) VALUES (:uid, :tid, 1)"), {"uid": uid, "tid": tid})
            await conn.execute(text("INSERT INTO user_rating_derived_state (user_id, table_id, schema_version, config_fingerprint, source_version) VALUES (:uid, :tid, :version, 'test', 1)"), {"uid": uid, "tid": tid, "version": rating_derived_data.RATING_DERIVED_SCHEMA_VERSION})
            await conn.execute(text("INSERT INTO user_rating_update_daily (user_id, effective_date, update_count) VALUES (:uid, '2026-01-01', 2)"), {"uid": uid})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            user = await session.get(User, uid)
            task = asyncio.create_task(analysis.get_rating_updates_aggregated(None, None, None, date(2026, 1, 1), date(2026, 1, 1), None, user, session))
            await asyncio.wait_for(entered.wait(), 2)
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE user_ranking_recalc_state SET requested_version=2, completed_version=2, applied_version=2 WHERE user_id=:id"), {"id": uid})
                await conn.execute(text("UPDATE user_rankings SET source_version=2 WHERE user_id=:id"), {"id": uid})
                await conn.execute(text("UPDATE user_rating_derived_state SET source_version=2 WHERE user_id=:id"), {"id": uid})
                await conn.execute(text("UPDATE user_rating_update_daily SET update_count=9 WHERE user_id=:id"), {"id": uid})
            proceed.set()
            response = await asyncio.wait_for(task, 2)
            assert response["generation_identity"] == 1
            assert response["dates"][0]["count"] == 2
    finally:
        proceed.set()
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": tid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_history_snapshot_does_not_exhaust_single_connection_pool(monkeypatch):
    """A request releases its first checkout before opening its read snapshot."""
    import asyncio
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.user import User
    from app.routers import rankings
    from app.services import rating_derived_data

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url, pool_size=1, max_overflow=0, pool_timeout=1)
    uid, tid = uuid.uuid4(), uuid.uuid4()
    table = SimpleNamespace(table_id=tid, slug="test", max_level=10)
    config = SimpleNamespace(exp_level_step=100, get_table_by_slug=lambda _: table)
    monkeypatch.setattr(rankings, "_get_config_or_503", lambda: config)
    monkeypatch.setattr(rating_derived_data, "_ranking_config_fingerprint", lambda _config: "test")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": tid})
            await conn.execute(text("INSERT INTO user_ranking_recalc_state (user_id, requested_version, completed_version, applied_version) VALUES (:id, 1, 1, 1)"), {"id": uid})
            await conn.execute(text("INSERT INTO user_rankings (user_id, table_id, source_version) VALUES (:uid, :tid, 1)"), {"uid": uid, "tid": tid})
            await conn.execute(text("INSERT INTO user_rating_derived_state (user_id, table_id, schema_version, config_fingerprint, source_version) VALUES (:uid, :tid, :version, 'test', 1)"), {"uid": uid, "tid": tid, "version": rating_derived_data.RATING_DERIVED_SCHEMA_VERSION})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            user = await session.get(User, uid)
            response = await asyncio.wait_for(rankings.get_ranking_history("test", date(2026, 1, 1), date(2026, 1, 1), None, user, session), 2)
            assert response["generation_identity"] == 1
            from app.routers import analysis
            monkeypatch.setattr(analysis, "get_ranking_config", lambda: SimpleNamespace(tables=[table]))
            user = await session.get(User, uid)
            aggregate = await asyncio.wait_for(analysis.get_rating_updates_aggregated(
                None, None, None, date(2026, 1, 1), date(2026, 1, 1), None, user, session,
            ), 2)
            assert aggregate["generation_identity"] == 1
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": tid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_aggregate_cache_tracks_publication_even_when_generation_unchanged(monkeypatch):
    """Repeated reads cache; a same-generation rebuild changes the cache identity."""
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.user import User
    from app.routers import analysis
    from app.services import rating_derived_data

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid, tid = uuid.uuid4(), uuid.uuid4()
    config = SimpleNamespace(tables=[SimpleNamespace(table_id=tid)])
    monkeypatch.setattr(analysis, "get_ranking_config", lambda: config)
    monkeypatch.setattr(rating_derived_data, "_ranking_config_fingerprint", lambda _config: "test")
    analysis._RATING_UPDATES_AGG_CACHE.clear()
    original = analysis.fetch_user_rating_update_daily
    calls = 0

    async def counted(*args):
        nonlocal calls
        calls += 1
        return await original(*args)

    monkeypatch.setattr(analysis, "fetch_user_rating_update_daily", counted)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": tid})
            await conn.execute(text("INSERT INTO user_ranking_recalc_state (user_id, requested_version, completed_version, applied_version) VALUES (:id, 1, 1, 1)"), {"id": uid})
            await conn.execute(text("INSERT INTO user_rankings (user_id, table_id, source_version) VALUES (:uid, :tid, 1)"), {"uid": uid, "tid": tid})
            await conn.execute(text("INSERT INTO user_rating_derived_state (user_id, table_id, schema_version, config_fingerprint, source_version) VALUES (:uid, :tid, :version, 'test', 1)"), {"uid": uid, "tid": tid, "version": rating_derived_data.RATING_DERIVED_SCHEMA_VERSION})
            await conn.execute(text("INSERT INTO user_rating_update_daily (user_id, effective_date, update_count) VALUES (:uid, '2026-01-01', 2)"), {"uid": uid})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            user = await session.get(User, uid)
            async def read():
                return await analysis.get_rating_updates_aggregated(None, None, None, date(2026, 1, 1), date(2026, 1, 1), None, user, session)
            assert (await read())["dates"][0]["count"] == 2
            assert (await read())["dates"][0]["count"] == 2
            assert calls == 1
            async with engine.begin() as conn:
                from app.services.recalc_generation import publish_generation
                await publish_generation(conn, uid, 1)
                await conn.execute(text("UPDATE user_rating_update_daily SET update_count=9 WHERE user_id=:id"), {"id": uid})
            assert (await read())["dates"][0]["count"] == 9
            assert calls == 2
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": tid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_live_breakdown_reads_generation_and_inputs_from_same_snapshot(monkeypatch):
    """A concurrent change cannot mix an old live generation with new inputs."""
    import asyncio
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.user import User
    from app.routers import analysis
    from app.services import rating_derived_data

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid, tid = uuid.uuid4(), uuid.uuid4()
    table = SimpleNamespace(table_id=tid, slug="test")
    config = SimpleNamespace(exp_level_step=100, get_table_by_slug=lambda _: table)
    monkeypatch.setattr(analysis, "get_ranking_config", lambda: config)
    monkeypatch.setattr(rating_derived_data, "_ranking_config_fingerprint", lambda _config: "test")
    analysis._RATING_BREAKDOWN_CACHE.clear()
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def compute(**kwargs):
        entered.set()
        await proceed.wait()
        value = await kwargs["db"].scalar(text("SELECT COALESCE((SELECT revision FROM ranking_content_revisions WHERE table_id=:id), 0)"), {"id": tid})
        return {"marker": value}

    monkeypatch.setattr(analysis, "compute_rating_breakdown", compute)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": tid})
            await conn.execute(text("INSERT INTO user_ranking_recalc_state (user_id, requested_version, completed_version, applied_version) VALUES (:id, 1, 1, 1)"), {"id": uid})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            user = await session.get(User, uid)
            task = asyncio.create_task(analysis.get_rating_breakdown("test", "2026-01-01", None, user, session))
            await asyncio.wait_for(entered.wait(), 2)
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE user_ranking_recalc_state SET requested_version=2 WHERE user_id=:id"), {"id": uid})
                await conn.execute(text("INSERT INTO ranking_content_revisions (table_id, revision) VALUES (:id, 1) ON CONFLICT (table_id) DO UPDATE SET revision = 1"), {"id": tid})
            proceed.set()
            response = await asyncio.wait_for(task, 2)
            assert response["generation_identity"] == 1
            assert response["marker"] == 0
    finally:
        proceed.set()
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": tid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_publication_counter_increments_per_success_and_rolls_back():
    """Same-generation publications have distinct identities, and rollback consumes none."""
    from app.services.recalc_generation import mark_dirty, publish_generation

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, None, None)
            await publish_generation(conn, uid, 1)
            assert await conn.scalar(text("SELECT published_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid}) == 1
        async with engine.connect() as conn:
            await publish_generation(conn, uid, 1)
            await conn.rollback()
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT published_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid}) == 1
            await publish_generation(conn, uid, 1)
            assert await conn.scalar(text("SELECT published_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid}) == 2
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_first_sync_exclusion_metadata_advances_input_generation(monkeypatch):
    """A stats-only first sync changes history exclusions and invalidates ranking data."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.user import User
    from app.routers import sync

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    monkeypatch.setattr(sync, "_queue_ranking_recalculation", lambda _uid: None)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO user_ranking_recalc_state (user_id, requested_version, completed_version, applied_version) VALUES (:id, 1, 1, 1)"), {"id": uid})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            user = await session.get(User, uid)
            request = sync.SyncRequest(scores=[], player_stats=[sync.PlayerStats(client_type="lr2", playcount=0)], is_final_batch=True)
            await sync.sync_data(request, False, user, session)
        async with engine.begin() as conn:
            row = (await conn.execute(text("SELECT requested_version, completed_version, applied_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
            assert tuple(row) == (2, 2, 1)
            # Keep synthetic player stats intact while preventing fixture retry work.
            await conn.execute(text("UPDATE user_ranking_recalc_state SET applied_version=requested_version, next_retry_at=NULL WHERE user_id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_many_legacy_finals_share_one_dispatch_reservation():
    """Old clients marking every batch final do not enqueue every batch."""
    from app.services.recalc_generation import finalize, mark_dirty

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            decisions = []
            for _ in range(140):
                await mark_dirty(conn, uid, None, None)
                decisions.append(await finalize(conn, uid))
            assert decisions.count(True) == 1
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_duplicate_delivery_does_not_recalculate_applied_generation():
    """Duplicate jobs do not produce a second full publication."""
    from app.services.ranking_config import RankingConfig
    from app.services.recalc_generation import calculate_and_publish, mark_dirty

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, None, None)
        config = RankingConfig(tables=[], exp_level_step=1, high_tier_rating_anchor=1)
        assert await calculate_and_publish(engine, uid, config)
        assert await calculate_and_publish(engine, uid, config)
        async with engine.begin() as conn:
            assert await conn.scalar(text("SELECT published_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid}) == 1
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_newer_finalized_generation_reserves_immediate_followup_after_publication():
    """A change arriving during calculation does not wait for the old reservation."""
    from app.services.recalc_generation import finalize, mark_dirty, publish_generation, reserve_read_wakeup

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, None, None)
            assert await finalize(conn, uid)
            await mark_dirty(conn, uid, None, None)
            assert not await finalize(conn, uid)
            await publish_generation(conn, uid, 1)
            assert await reserve_read_wakeup(conn, uid)
            assert not await reserve_read_wakeup(conn, uid)
            row = (await conn.execute(text("SELECT requested_version, applied_version FROM user_ranking_recalc_state WHERE user_id=:id"), {"id": uid})).one()
            assert tuple(row) == (2, 1)
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_live_date_detail_reads_count_entries_and_identity_in_one_snapshot(monkeypatch):
    """Date detail generation and both count and entries share the score snapshot."""
    import asyncio
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.user import User
    from app.routers import analysis
    from app.services import rating_derived_data

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid, tid = uuid.uuid4(), uuid.uuid4()
    table = SimpleNamespace(table_id=tid, slug="test", top_n=5)
    config = SimpleNamespace(get_table_by_slug=lambda _: table)
    monkeypatch.setattr(analysis, "get_ranking_config", lambda: config)
    monkeypatch.setattr(rating_derived_data, "_ranking_config_fingerprint", lambda _config: "test")
    analysis._RATING_UPDATES_CACHE.clear()
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def compute(**kwargs):
        entered.set()
        await proceed.wait()
        revision = await kwargs["db"].scalar(text("SELECT COALESCE((SELECT revision FROM ranking_content_revisions WHERE table_id=:id), 0)"), {"id": tid})
        return {"date": "2026-01-01", "dates": [], "count": revision + 1, "entries": [{}] * (revision + 1), "top_n": 5}

    monkeypatch.setattr(analysis, "compute_rating_updates", compute)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": tid})
            await conn.execute(text("INSERT INTO user_ranking_recalc_state (user_id, requested_version, completed_version, applied_version) VALUES (:id, 1, 1, 1)"), {"id": uid})
            await conn.execute(text("INSERT INTO user_rankings (user_id, table_id, source_version) VALUES (:uid, :tid, 1)"), {"uid": uid, "tid": tid})
            await conn.execute(text("INSERT INTO user_rating_derived_state (user_id, table_id, schema_version, config_fingerprint, source_version) VALUES (:uid, :tid, :version, 'test', 1)"), {"uid": uid, "tid": tid, "version": rating_derived_data.RATING_DERIVED_SCHEMA_VERSION})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            user = await session.get(User, uid)
            task = asyncio.create_task(analysis.get_rating_updates("test", None, None, date(2026, 1, 1), None, None, None, user, session))
            await asyncio.wait_for(entered.wait(), 2)
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE user_ranking_recalc_state SET requested_version=2 WHERE user_id=:id"), {"id": uid})
                await conn.execute(text("INSERT INTO ranking_content_revisions (table_id, revision) VALUES (:id, 1) ON CONFLICT (table_id) DO UPDATE SET revision = 1"), {"id": tid})
            proceed.set()
            response = await asyncio.wait_for(task, 2)
            assert response["generation_identity"] == 1
            assert response["count"] == len(response["entries"]) == 1
    finally:
        proceed.set()
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": tid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_content_revisions_cover_membership_and_canonical_identity_atomically():
    """Writer transactions advance changed tables once; no-ops and rollback do not."""
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.fumen import Fumen
    from app.services.ranking_content import record_fumen_tables
    from app.services.table_import import remove_stale_entries, upsert_fumens

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    tid, other_tid = uuid.uuid4(), uuid.uuid4()
    md5, sha = uuid.uuid4().hex, uuid.uuid4().hex * 2
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false), (:other, 'test-other', false)"), {"id": tid, "other": other_tid})

        async def revision(table_id):
            async with engine.connect() as conn:
                return await conn.scalar(text("SELECT COALESCE((SELECT revision FROM ranking_content_revisions WHERE table_id=:id), 0)"), {"id": table_id})

        async def import_table(level, *, commit=True):
            async with AsyncSession(engine, expire_on_commit=False) as session:
                seen = await upsert_fumens(session, tid, [{"md5": md5, "level": level, "title": "t"}])
                await remove_stale_entries(session, tid, seen)
                if commit:
                    await session.commit()
                else:
                    await session.rollback()
                return seen

        (fid,) = await import_table("1")
        assert await revision(tid) == 1
        await import_table("1")  # identical reimport: digest unchanged
        assert await revision(tid) == 1
        await import_table("2")
        assert await revision(tid) == 2
        await import_table("3", commit=False)
        assert await revision(tid) == 2

        # Explicit Core writer: canonical identity change scoped to the fumen's tables.
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await session.execute(text("UPDATE fumens SET sha256=:sha WHERE fumen_id=:fid"), {"fid": fid, "sha": sha})
            await record_fumen_tables(session, [fid])
            await session.commit()
        assert await revision(tid) == 3
        assert await revision(other_tid) == 0

        # A nested savepoint rollback inside a rolled back writer leaves no trace.
        async with AsyncSession(engine, expire_on_commit=False) as session:
            async with session.begin_nested():
                await session.execute(text("DELETE FROM fumen_table_entries WHERE fumen_id=:fid AND table_id=:tid"), {"fid": fid, "tid": tid})
                await record_fumen_tables(session, [fid])
            await session.rollback()
        assert await revision(tid) == 3

        # ORM delete (admin path): the FK cascade removes membership; registered automatically.
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await session.delete(await session.get(Fumen, fid))
            await session.commit()
        assert await revision(tid) == 4
        assert await revision(other_tid) == 0
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM fumens WHERE md5=:md5"), {"md5": md5})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id IN (:id, :other)"), {"id": tid, "other": other_tid})
            await conn.execute(text("DELETE FROM ranking_content_revisions WHERE table_id IN (:id, :other)"), {"id": tid, "other": other_tid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_identity_merge_forces_revision_and_concurrent_writers_do_not_deadlock():
    """Merges force revisions; overlapping writer transactions finish without deadlock."""
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.services.table_import import remove_stale_entries, upsert_fumens

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    table_a, table_b = sorted([uuid.uuid4(), uuid.uuid4()], key=str)
    md5s = [uuid.uuid4().hex for _ in range(4)]
    sha = uuid.uuid4().hex * 2
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:a, 'a', false), (:b, 'b', false)"), {"a": table_a, "b": table_b})

        async def revision(table_id):
            async with engine.connect() as conn:
                return await conn.scalar(text("SELECT COALESCE((SELECT revision FROM ranking_content_revisions WHERE table_id=:id), 0)"), {"id": table_id})

        async def import_into(table_id, songs, pause=0.0):
            async with AsyncSession(engine, expire_on_commit=False) as session:
                seen = await upsert_fumens(session, table_id, songs)
                await remove_stale_entries(session, table_id, seen)
                await asyncio.sleep(pause)
                await session.commit()

        # Shared md5 member in both tables, imported concurrently in opposite orders.
        shared = {"md5": md5s[0], "level": "1"}
        await asyncio.wait_for(asyncio.gather(
            import_into(table_a, [shared, {"md5": md5s[1], "level": "1"}], 0.2),
            import_into(table_b, [{"md5": md5s[2], "level": "2"}, shared], 0.2),
        ), timeout=10)
        assert await revision(table_a) == 1
        assert await revision(table_b) == 1

        # A sha256 row for the shared md5 now arrives: md5-only row is promoted in place.
        await import_into(table_a, [{"md5": md5s[0], "sha256": sha, "level": "1"}, {"md5": md5s[1], "level": "1"}])
        assert await revision(table_a) == 2
        assert await revision(table_b) == 2  # identity of its member changed too

        # Two writers touching both tables concurrently still serialize on sorted revision rows.
        await asyncio.wait_for(asyncio.gather(
            import_into(table_a, [{"md5": md5s[0], "sha256": sha, "level": "5"}, {"md5": md5s[1], "level": "1"}], 0.2),
            import_into(table_b, [{"md5": md5s[2], "level": "6"}, {"md5": md5s[0], "sha256": sha, "level": "1"}], 0.2),
        ), timeout=10)
        assert await revision(table_a) == 3
        assert await revision(table_b) == 3  # only its own level changed; table A levels are not its content
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM fumens WHERE md5 = ANY(:md5s)"), {"md5s": md5s})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id IN (:a, :b)"), {"a": table_a, "b": table_b})
            await conn.execute(text("DELETE FROM ranking_content_revisions WHERE table_id IN (:a, :b)"), {"a": table_a, "b": table_b})
        await engine.dispose()


@pytest.mark.asyncio
async def test_content_revision_does_not_deadlock_import_against_fumen_update():
    """Existing table-header locks and fumen identity writes can overlap safely."""
    import asyncio

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    tid, fid = uuid.uuid4(), uuid.uuid4()
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": tid})
            await conn.execute(text("INSERT INTO fumens (fumen_id, md5) VALUES (:id, :md5)"), {"id": fid, "md5": uuid.uuid4().hex})
            await conn.execute(text("INSERT INTO fumen_table_entries (fumen_id, table_id, level) VALUES (:fid, :tid, '1')"), {"fid": fid, "tid": tid})
        async with engine.connect() as importer, engine.connect() as fumen_writer:
            await importer.execute(text("UPDATE difficulty_tables SET name='importing' WHERE id=:id"), {"id": tid})
            async def write_fumen():
                try:
                    await fumen_writer.execute(text("UPDATE fumens SET sha256=:sha WHERE fumen_id=:id"), {"id": fid, "sha": uuid.uuid4().hex * 2})
                    await fumen_writer.commit()
                except BaseException:
                    await fumen_writer.rollback()
                    raise

            async def write_import():
                try:
                    await importer.execute(text("UPDATE fumens SET title='imported' WHERE fumen_id=:id"), {"id": fid})
                    await importer.commit()
                except BaseException:
                    await importer.rollback()
                    raise

            update_fumen = asyncio.create_task(write_fumen())
            await asyncio.sleep(0.15)
            update_import = asyncio.create_task(write_import())
            results = await asyncio.wait_for(asyncio.gather(update_fumen, update_import, return_exceptions=True), timeout=5)
            assert all(not isinstance(result, BaseException) for result in results), results
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM fumens WHERE fumen_id=:id"), {"id": fid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": tid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_live_contributions_use_one_snapshot_and_user_generation(monkeypatch):
    """Contribution inputs and user-wide generation cannot straddle a commit."""
    import asyncio
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.user import User
    from app.routers import rankings
    from app.services import rating_derived_data

    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid, tid = uuid.uuid4(), uuid.uuid4()
    table = SimpleNamespace(table_id=tid, slug="test", cross_dan_peer=None)
    config = SimpleNamespace(exp_level_step=100, get_table_by_slug=lambda _: table)
    monkeypatch.setattr(rankings, "_get_config_or_503", lambda: config)
    monkeypatch.setattr(rating_derived_data, "_ranking_config_fingerprint", lambda _config: "test")
    rankings._CONTRIBUTION_CACHE.clear()
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def compute(**kwargs):
        entered.set()
        await proceed.wait()
        revision = await kwargs["db"].scalar(text("SELECT COALESCE((SELECT revision FROM ranking_content_revisions WHERE table_id=:id), 0)"), {"id": tid})
        return {"marker": revision, "entries": []}

    monkeypatch.setattr(rankings, "build_user_contribution_rows", compute)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'test', false)"), {"id": tid})
            await conn.execute(text("INSERT INTO user_ranking_recalc_state (user_id, requested_version, completed_version, applied_version) VALUES (:id, 1, 1, 1)"), {"id": uid})
            await conn.execute(text("INSERT INTO user_rankings (user_id, table_id, source_version) VALUES (:uid, :tid, 1)"), {"uid": uid, "tid": tid})
            await conn.execute(text("INSERT INTO user_rating_derived_state (user_id, table_id, schema_version, config_fingerprint, source_version) VALUES (:uid, :tid, :version, 'test', 1)"), {"uid": uid, "tid": tid, "version": rating_derived_data.RATING_DERIVED_SCHEMA_VERSION})
        async with AsyncSession(engine, expire_on_commit=False) as session:
            user = await session.get(User, uid)
            task = asyncio.create_task(rankings.get_my_contributions("test", "rating", "top", "value", "desc", 1, 100, None, None, None, user, session))
            await asyncio.wait_for(entered.wait(), 2)
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE user_ranking_recalc_state SET requested_version=2 WHERE user_id=:id"), {"id": uid})
                await conn.execute(text("INSERT INTO ranking_content_revisions (table_id, revision) VALUES (:id, 1) ON CONFLICT (table_id) DO UPDATE SET revision = 1"), {"id": tid})
            proceed.set()
            response = await asyncio.wait_for(task, 2)
            assert response["generation_identity"] == 1
            assert response["marker"] == 0
    finally:
        proceed.set()
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": tid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_status_identity_and_rows_come_from_one_snapshot(monkeypatch):
    """A publication committed while status is read cannot pair old identity with new rows."""
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not _is_disposable_database(url):
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.models.ranking import UserRankingRecalcState
    from app.routers import analysis
    from app.services.recalc_generation import mark_dirty

    engine = create_async_engine(url)
    uid, day = uuid.uuid4(), date(2026, 11, 20)
    monkeypatch.setattr(analysis, "get_ranking_config", lambda: SimpleNamespace(tables=[SimpleNamespace(table_id=uuid.uuid4())]))
    published = []

    async def publish_concurrently():
        if published:
            return
        published.append(True)
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE user_rating_update_daily SET update_count = 2 WHERE user_id=:id"), {"id": uid})
            await conn.execute(text("UPDATE user_ranking_recalc_state SET published_version = 2 WHERE user_id=:id"), {"id": uid})

    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await mark_dirty(conn, uid, None, None)
            await conn.execute(text("""
                UPDATE user_ranking_recalc_state
                SET completed_version = requested_version, applied_version = requested_version, published_version = 1
                WHERE user_id = :id"""), {"id": uid})
            await conn.execute(text("INSERT INTO user_rating_update_daily (user_id, effective_date, update_count) VALUES (:id, :day, 1)"),
                               {"id": uid, "day": day})
        async with AsyncSession(engine) as session:
            original_get, original_execute = session.get, session.execute

            async def get(model, *args, **kwargs):
                result = await original_get(model, *args, **kwargs)
                if model is UserRankingRecalcState:
                    await publish_concurrently()
                return result

            async def execute(statement, *args, **kwargs):
                result = await original_execute(statement, *args, **kwargs)
                if "user_ranking_recalc_state" in str(statement):
                    await publish_concurrently()
                return result

            session.get, session.execute = get, execute
            result = await analysis.get_rating_update_status(day, day, uid, SimpleNamespace(id=uid), session)
        assert published
        assert (result["published_version"], tuple(row["count"] for row in result["data"])) in {(1, (1,)), (2, (2,))}
        assert result["pending"] is False and result["generation_identity"] == 1
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
        await engine.dispose()

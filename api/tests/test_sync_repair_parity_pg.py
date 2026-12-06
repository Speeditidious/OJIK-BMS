"""Previously acknowledged charts must keep automatic metadata repair parity."""
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from .test_sync_idempotency import _disposable_url, _rows, _sync


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["empty", "skipped", "changed"])
async def test_sync_broker_dispatch_does_not_block_event_loop(monkeypatch, kind):
    """Finalization commits and returns even when the broker is unresponsive."""
    import asyncio
    import threading
    from time import monotonic

    from app.routers import sync
    from app.services.recalc_generation import mark_dirty

    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    started, release = threading.Event(), threading.Event()

    def blocked(_user_id):
        started.set()
        release.wait(2)

    monkeypatch.setattr(sync, "_queue_ranking_recalculation", blocked)
    item = {"client_type": "lr2", "fumen_md5": uuid.uuid4().hex,
            "clear_type": 0 if kind == "skipped" else 5,
            "play_count": 0 if kind == "skipped" else 1}
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username) VALUES (:uid, :name)"),
                               {"uid": uid, "name": f"broker-{uid}"})
            await mark_dirty(conn, uid, None, None)
        async with AsyncSession(engine, expire_on_commit=False) as db:
            began = monotonic()
            response = await sync.sync_data(
                sync.SyncRequest(scores=[] if kind == "empty" else [item]),
                False, SimpleNamespace(id=uid), db,
            )
            assert monotonic() - began < 1
            assert response.errors == []
            assert await asyncio.to_thread(started.wait, 1)
        async with engine.connect() as conn:
            row = (await conn.execute(text("SELECT requested_version, completed_version, applied_version FROM user_ranking_recalc_state WHERE user_id=:uid"), {"uid": uid})).one()
            assert row.requested_version == row.completed_version > row.applied_version
    finally:
        release.set()
        if sync._READ_WAKEUP_TASKS:
            await asyncio.gather(*list(sync._READ_WAKEUP_TASKS))
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:uid"), {"uid": uid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_popularity_dispatch_for_resolved_chart_does_not_block_event_loop(monkeypatch):
    """A resolved chart also queues popularity work; a stalled broker must not hold the response."""
    import asyncio
    import threading
    from time import monotonic

    from app.routers import sync
    from app.tasks.fumen_popularity import refresh_fumen_popularity_windows_for_fumens_task

    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    engine = create_async_engine(url)
    uid, md5 = uuid.uuid4(), uuid.uuid4().hex
    started, release = threading.Event(), threading.Event()
    dispatched: list[list[str]] = []

    def blocked_popularity(fumen_ids):
        started.set()
        release.wait(2)
        dispatched.append(fumen_ids)

    monkeypatch.setattr(refresh_fumen_popularity_windows_for_fumens_task, "delay", blocked_popularity)
    monkeypatch.setattr(sync, "_queue_ranking_recalculation", lambda _user_id: None)
    item = {"client_type": "lr2", "fumen_md5": md5, "clear_type": 5, "exscore": 100, "notes": 100, "play_count": 1}
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username) VALUES (:uid, :name)"),
                               {"uid": uid, "name": f"popularity-{uid}"})
            fumen_id = await conn.scalar(text("INSERT INTO fumens (md5) VALUES (:md5) RETURNING fumen_id"), {"md5": md5})
        async with AsyncSession(engine, expire_on_commit=False) as db:
            began = monotonic()
            response = await sync.sync_data(
                sync.SyncRequest(scores=[item]), False, SimpleNamespace(id=uid), db,
            )
            assert monotonic() - began < 1
            assert response.errors == [] and response.inserted_scores == 1
            assert await asyncio.to_thread(started.wait, 1)
        async with engine.connect() as conn:
            # Dirty popularity rows are durable before the wakeup is attempted.
            assert await conn.scalar(text("SELECT count(*) FROM fumen_popularity_dirty WHERE fumen_id=:fid"),
                                     {"fid": fumen_id}) == 1
    finally:
        release.set()
        if sync._READ_WAKEUP_TASKS:
            await asyncio.gather(*list(sync._READ_WAKEUP_TASKS))
        assert dispatched == [[str(fumen_id)]]
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:uid"), {"uid": uid})
            await conn.execute(text("DELETE FROM fumens WHERE md5=:md5"), {"md5": md5})
        await engine.dispose()


@pytest.mark.asyncio
async def test_non_bmz_options_named_like_bmz_history_remain_opaque(monkeypatch):
    """Ordinary client options must not acquire BMZ timestamp validation."""
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.tasks.ranking_calculator import recalculate_user_rankings

    monkeypatch.setattr(recalculate_user_rankings, "delay", lambda _value: None)
    uid, md5 = uuid.uuid4(), uuid.uuid4().hex
    engine = create_async_engine(url)
    item = {"client_type": "lr2", "fumen_md5": md5, "clear_type": 5,
            "exscore": 100, "notes": 100, "play_count": 1,
            "options": {"bmz_state_history": [{"at": "opaque-client-value"}]}}
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username) VALUES (:uid, :name)"),
                               {"uid": uid, "name": f"options-{uid}"})
        result = await _sync(engine, uid, [item])
        assert result["errors"] == [] and result["inserted"] == 1
        item["exscore"] = 101
        result = await _sync(engine, uid, [item])
        assert result["errors"] == []
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:uid"), {"uid": uid})
        await engine.dispose()


@pytest.mark.asyncio
async def test_acknowledged_chart_recreated_by_detail_sync_converges_on_quick_sync(monkeypatch):
    """A deleted/recreated fumen must repair the cached score without a full resend."""
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.models.fumen import Fumen
    from app.routers.fumens import FumenDetailSyncRequest, sync_fumen_details
    from app.tasks.ranking_calculator import recalculate_user_rankings

    monkeypatch.setattr(recalculate_user_rankings, "delay", lambda _value: None)
    uid, md5 = uuid.uuid4(), uuid.uuid4().hex
    engine = create_async_engine(url)
    item = {"client_type": "lr2", "fumen_md5": md5, "clear_type": 5,
            "exscore": 100, "notes": 100, "min_bp": 3, "play_count": 1,
            "judgments": {"perfect": 40, "great": 20, "good": 0, "bad": 0, "poor": 3}}
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username) VALUES (:uid, :name)"),
                               {"uid": uid, "name": f"repair-{uid}"})
            await conn.execute(text("INSERT INTO fumens (md5) VALUES (:md5)"), {"md5": md5})
        first = await _sync(engine, uid, [item])
        assert first["errors"] == [] and first["acked"] == {0}
        async with AsyncSession(engine) as db:
            fumen = await db.scalar(select(Fumen).where(Fumen.md5 == md5))
            await db.delete(fumen)
            await db.commit()
        async with AsyncSession(engine, expire_on_commit=False) as db:
            response = await sync_fumen_details(
                FumenDetailSyncRequest(items=[{"client_type": "lr2", "md5": md5, "title": "Recreated"}]),
                SimpleNamespace(id=uid), db,
            )
            assert response.inserted == 1 and not response.errors
        # The prior cache acknowledgment means quick sync omits the unchanged chart.
        assert (await _sync(engine, uid, []))["errors"] == []
        quick = await _rows(engine, uid)
        full = await _sync(engine, uid, [item])
        assert full["errors"] == [] and full["inserted"] == 0
        assert quick == await _rows(engine, uid)
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:uid"), {"uid": uid})
            await conn.execute(text("DELETE FROM fumens WHERE md5=:md5"), {"md5": md5})
        await engine.dispose()

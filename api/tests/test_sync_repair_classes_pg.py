"""P7-0 repair parity for previously acknowledged (cached) charts.

Each scenario syncs charts, lets the server acknowledge what it may cache,
changes shared fumen metadata through a real server path, then compares:

- quick: only unacknowledged items are resent (what a fingerprinting client sends)
- full: every item is resent afterwards

The quick result must already equal the full result (rows *and* the shared fumen
identity the resend would have repaired), and the full resend must add nothing.
"""
import secrets
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from .test_sync_idempotency import _disposable_url, _rows, _sync


def _hex(nbytes: int) -> str:
    return secrets.token_hex(nbytes)


async def _fumens(engine, md5s, sha256s):
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""
            SELECT md5, sha256 FROM fumens
            WHERE md5 = ANY(:md5s) OR sha256 = ANY(:shas) ORDER BY md5 NULLS LAST, sha256 NULLS LAST
        """), {"md5s": list(md5s), "shas": list(sha256s)})).all()
    return [tuple(row) for row in rows]


async def _unresolved(engine, uid) -> int:
    async with engine.connect() as conn:
        return await conn.scalar(text("""
            SELECT count(*) FROM user_scores
            WHERE user_id=:uid AND fumen_hash_others IS NULL AND fumen_id IS NULL
        """), {"uid": uid})


def _beatoraja_items(sha: str, md5: str):
    """An older scorelog improvement then the current best: two stored rows per chart."""
    return [
        {"client_type": "beatoraja", "fumen_sha256": sha, "fumen_md5": md5, "clear_type": 4, "exscore": 1300,
         "min_bp": 15, "notes": 1000, "recorded_at": datetime(2026, 11, 3, 18, tzinfo=UTC).isoformat()},
        {"client_type": "beatoraja", "fumen_sha256": sha, "fumen_md5": md5, "scorehash": f"best-{md5[:8]}",
         "clear_type": 6, "exscore": 1500, "min_bp": 4, "notes": 1000, "play_count": 7,
         "recorded_at": datetime(2026, 11, 10, 20, tzinfo=UTC).isoformat()},
    ]


async def _delete_fumen(engine, md5: str):
    from sqlalchemy import select

    from app.models.fumen import Fumen

    # ORM delete like an admin removal; user_scores.fumen_id becomes NULL (FK SET NULL).
    async with AsyncSession(engine) as db:
        for fumen in (await db.scalars(select(Fumen).where(Fumen.md5 == md5))).all():
            await db.delete(fumen)
        await db.commit()


async def _import(engine, table_id, songs):
    from app.services.table_import import upsert_fumens

    async with AsyncSession(engine) as db:
        await upsert_fumens(db, table_id, songs)
        await db.commit()


async def _detail(engine, uid, items):
    from app.routers.fumens import FumenDetailSyncRequest, sync_fumen_details

    async with AsyncSession(engine, expire_on_commit=False) as db:
        response = await sync_fumen_details(FumenDetailSyncRequest(items=items), SimpleNamespace(id=uid), db)
    assert not response.errors


async def _supplement(engine, uid, pairs):
    from app.routers.fumens import SupplementRequest, supplement_fumen_hashes

    async with AsyncSession(engine, expire_on_commit=False) as db:
        await supplement_fumen_hashes(
            SupplementRequest(client_type="beatoraja", items=[{"md5": m, "sha256": s} for m, s in pairs]),
            SimpleNamespace(id=uid), db,
        )


async def _quick_then_full(engine, uid, items, acked, md5s, shas):
    quick_items = [item for index, item in enumerate(items) if index not in acked]
    quick = await _sync(engine, uid, quick_items)
    assert quick["errors"] == []
    after_quick = (await _rows(engine, uid), await _fumens(engine, md5s, shas))
    full = await _sync(engine, uid, items)
    assert full["errors"] == [] and full["inserted"] == 0
    assert (await _rows(engine, uid), await _fumens(engine, md5s, shas)) == after_quick
    return after_quick


@pytest_asyncio.fixture
async def env(monkeypatch):
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.routers import sync

    monkeypatch.setattr(sync, "_queue_ranking_recalculation", lambda _user_id: None)
    monkeypatch.setattr(sync, "_queue_popularity_refresh", lambda _ids: None)
    engine = create_async_engine(url)
    uid, table_id = uuid.uuid4(), uuid.uuid4()
    created = {"md5": set(), "sha": set()}
    async with engine.begin() as conn:
        await conn.execute(text("INSERT INTO users (id, username) VALUES (:uid, :name)"),
                           {"uid": uid, "name": f"repair-class-{uid}"})
        await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'repair', false)"),
                           {"id": table_id})
    try:
        yield SimpleNamespace(engine=engine, uid=uid, table=table_id, created=created)
    finally:
        if sync._READ_WAKEUP_TASKS:
            import asyncio

            await asyncio.gather(*list(sync._READ_WAKEUP_TASKS))
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:uid"), {"uid": uid})
            await conn.execute(text("DELETE FROM fumens WHERE md5 = ANY(:m) OR sha256 = ANY(:s)"),
                               {"m": list(created["md5"]), "s": list(created["sha"])})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": table_id})
            await conn.execute(text("DELETE FROM ranking_content_revisions WHERE table_id=:id"), {"id": table_id})
        await engine.dispose()


async def _paired_chart_acked(env):
    sha, md5 = _hex(32), _hex(16)
    env.created["md5"].add(md5)
    env.created["sha"].add(sha)
    await _import(env.engine, env.table, [{"sha256": sha, "md5": md5, "level": "1"}])
    items = _beatoraja_items(sha, md5)
    first = await _sync(env.engine, env.uid, items)
    assert first["errors"] == [] and first["acked"] == {0, 1}
    assert await _unresolved(env.engine, env.uid) == 0
    return sha, md5, items, first["acked"]


@pytest.mark.asyncio
@pytest.mark.parametrize("recreate", ["table_md5_only", "detail_md5_only", "table_paired", "detail_paired"])
async def test_deleted_paired_chart_recreated_converges_on_quick_sync(env, recreate):
    """Chart deletion then reimport/recreation, including md5-only recreation needing sha256 pairing."""
    sha, md5, items, acked = await _paired_chart_acked(env)
    await _delete_fumen(env.engine, md5)
    assert await _unresolved(env.engine, env.uid) == 2
    if recreate == "table_md5_only":
        await _import(env.engine, env.table, [{"md5": md5, "level": "2"}])
    elif recreate == "table_paired":
        await _import(env.engine, env.table, [{"sha256": sha, "md5": md5, "level": "2"}])
    elif recreate == "detail_md5_only":
        await _detail(env.engine, env.uid, [{"client_type": "beatoraja", "md5": md5, "title": "Recreated"}])
    else:
        await _detail(env.engine, env.uid, [{"client_type": "beatoraja", "md5": md5, "sha256": sha, "title": "Recreated"}])
    rows, fumens = await _quick_then_full(env.engine, env.uid, items, acked, {md5}, {sha})
    # The resend-only repairs (fumen_id fill and sha256 pairing) already happened.
    assert await _unresolved(env.engine, env.uid) == 0
    assert fumens == [(md5, sha)]


@pytest.mark.asyncio
@pytest.mark.parametrize("merge", ["table_import", "supplement"])
async def test_canonical_merge_of_cached_chart_converges_on_quick_sync(env, merge):
    """An md5-only fumen holding cached LR2 rows is merged into a separate sha256 fumen."""
    sha, md5 = _hex(32), _hex(16)
    env.created["md5"].add(md5)
    env.created["sha"].add(sha)
    await _import(env.engine, env.table, [{"md5": md5, "level": "1"}])
    items = [{"client_type": "lr2", "fumen_md5": md5, "clear_type": 5, "exscore": 100, "notes": 100,
              "min_bp": 3, "play_count": 1, "judgments": {"perfect": 40, "great": 20, "good": 0, "bad": 0, "poor": 3}}]
    first = await _sync(env.engine, env.uid, items)
    assert first["errors"] == [] and first["acked"] == {0}
    async with env.engine.begin() as conn:
        canonical = await conn.scalar(text("INSERT INTO fumens (sha256) VALUES (:sha) RETURNING fumen_id"), {"sha": sha})
    if merge == "table_import":
        await _import(env.engine, env.table, [{"sha256": sha, "md5": md5, "level": "1"}])
    else:
        await _supplement(env.engine, env.uid, [(md5, sha)])
    rows, fumens = await _quick_then_full(env.engine, env.uid, items, first["acked"], {md5}, {sha})
    assert fumens == [(md5, sha)]
    async with env.engine.connect() as conn:
        assert await conn.scalar(text("SELECT DISTINCT fumen_id FROM user_scores WHERE user_id=:uid"),
                                 {"uid": env.uid}) == canonical


@pytest.mark.asyncio
async def test_unresolved_chart_is_resent_and_resolves_identically(env):
    """A chart without a fumen is never acknowledged; a later import resolves it on quick and full."""
    sha, md5 = _hex(32), _hex(16)
    env.created["md5"].add(md5)
    env.created["sha"].add(sha)
    items = _beatoraja_items(sha, md5)
    first = await _sync(env.engine, env.uid, items)
    assert first["errors"] == [] and first["acked"] == set()
    await _import(env.engine, env.table, [{"md5": md5, "level": "3"}])
    rows, fumens = await _quick_then_full(env.engine, env.uid, items, first["acked"], {md5}, {sha})
    assert await _unresolved(env.engine, env.uid) == 0
    assert fumens == [(md5, sha)]


@pytest.mark.asyncio
async def test_bounded_catch_up_repairs_work_missed_by_writers(env):
    """Fumens created outside the repairing writers are caught up in bounded batches."""
    from app.services.table_import import catch_up_unresolved_score_fumens

    charts = [(_hex(32), _hex(16)) for _ in range(3)]
    items = [item for sha, md5 in charts for item in _beatoraja_items(sha, md5)]
    for sha, md5 in charts:
        env.created["md5"].add(md5)
        env.created["sha"].add(sha)
    assert (await _sync(env.engine, env.uid, items))["errors"] == []
    async with env.engine.begin() as conn:
        # A writer that does not repair: raw md5-only inserts (e.g. manual SQL).
        for _sha, md5 in charts:
            await conn.execute(text("INSERT INTO fumens (md5) VALUES (:md5)"), {"md5": md5})
    assert await _unresolved(env.engine, env.uid) == 6
    processed = []
    cursor = None
    async with env.engine.connect() as conn:
        total_rows = await conn.scalar(text("SELECT count(*) FROM user_scores"))
    for _ in range(total_rows // 1000 + 1):
        async with AsyncSession(env.engine) as db:
            batch = await catch_up_unresolved_score_fumens(db, limit=1000, after_id=cursor)
            await db.commit()
        processed.append(batch.scanned)
        cursor = batch.next_after
        if batch.wrapped:
            break
    assert all(count <= 1000 for count in processed) and batch.wrapped
    assert await _unresolved(env.engine, env.uid) == 0
    assert await _fumens(env.engine, {md5 for _, md5 in charts}, set()) == sorted(
        (md5, sha) for sha, md5 in charts)
    rows = await _rows(env.engine, env.uid)
    full = await _sync(env.engine, env.uid, items)
    assert full["errors"] == [] and full["inserted"] == 0
    assert await _rows(env.engine, env.uid) == rows


def test_catch_up_is_scheduled_and_batches_are_bounded(monkeypatch):
    """The periodic task is registered in beat and stops after a short batch or the batch cap."""
    import asyncio

    from app.tasks import REPAIR_UNRESOLVED_SCORE_FUMENS_TASK, build_beat_schedule, celery_app
    from app.tasks import table_updater
    from app.services.table_import import ScoreFumenRepairBatch

    schedule = build_beat_schedule({}, [])
    assert schedule["repair-unresolved-score-fumens"] == {
        "task": REPAIR_UNRESOLVED_SCORE_FUMENS_TASK, "schedule": 300}
    assert REPAIR_UNRESOLVED_SCORE_FUMENS_TASK in celery_app.tasks

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def commit(self):
            commits.append(True)

        async def execute(self, *_args):
            return None

    class _CursorStore:
        async def get(self, _key):
            return None

        async def set(self, _key, _value):
            return None

        async def delete(self, _key):
            return None

    for batches, expected in (([2000, 2000, 7], 4007), ([2000] * 20, 20000)):
        commits: list[bool] = []
        sizes = iter(batches)

        async def fake(_db, *, limit, after_id, sizes=sizes):
            assert limit == table_updater.REPAIR_BATCH_SIZE
            count = next(sizes)
            return ScoreFumenRepairBatch(count, 0, uuid.UUID(int=len(commits) + 1) if count == 2000 else None, count < 2000)

        monkeypatch.setattr("app.core.database.AsyncSessionLocal", _Session)
        monkeypatch.setattr("app.services.table_import.catch_up_unresolved_score_fumens", fake)
        result = asyncio.run(table_updater._async_repair_unresolved_score_fumens(cursor_store=_CursorStore()))
        cap = min(len(batches), table_updater.REPAIR_MAX_BATCHES)
        assert len(commits) == cap
        assert result["scanned_scores"] == min(expected, cap * 2000)
        assert result["resolved_scores"] == 0

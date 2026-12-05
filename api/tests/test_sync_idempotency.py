"""P7-X: quick / full / forced uploads converge without accumulating rows.

Runs the real sync endpoint against an explicitly disposable PostgreSQL
database. A fingerprinting client sends only unacknowledged items on quick
syncs, everything on full/forced syncs (different batch splits and order) and
an empty final request when nothing changed. After a converged baseline every
later step must insert nothing and leave every stored row byte-identical.
"""
import json
import os
import random
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine


def _disposable_url() -> str | None:
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not url:
        return None
    parsed = make_url(url)
    if (parsed.drivername == "postgresql+asyncpg" and parsed.host in {"127.0.0.1", "localhost"}
            and parsed.database in {"sync_opt_test", "ojik_bms_test"}):
        return url
    return None


def _hex(bits):
    """Fresh hashes per run so leftovers of an aborted run cannot collide."""
    import secrets

    return secrets.token_hex(bits // 8)


class _Fixture:
    def __init__(self):
        self.uid = uuid.uuid4()
        self.table = uuid.uuid4()
        self.f1 = {"md5": _hex(128), "sha": _hex(256)}             # paired chart in a table
        self.f2 = {"md5": _hex(128), "sha": None}                  # LR2 md5-only fumen
        self.f3 = {"md5": _hex(128), "sha": _hex(256)}             # fumen stored md5-only; client knows the pair
        self.f4 = {"md5": _hex(128), "sha": _hex(256)}             # unknown chart (no fumen row)
        self.course_md5s = [self.f1["md5"], self.f2["md5"]]

    def payload(self):
        f1, f2, f3, f4 = self.f1, self.f2, self.f3, self.f4
        def bmz(count, day):
            return {"client_type": "bmz_beatoraja", "fumen_sha256": f1["sha"],
                    "clear_type": 1, "exscore": 50, "notes": 100, "min_bp": 40, "max_combo": 10,
                    "play_count": count, "clear_count": 0,
                    "recorded_at": datetime(2026, 11, day, 9, tzinfo=UTC).isoformat()}

        course_hash = "f" * 32 + "".join(self.course_md5s)
        return [
            {"client_type": "lr2", "fumen_md5": f2["md5"], "clear_type": 5, "exscore": 900, "min_bp": 12, "notes": 500,
             "judgments": {"perfect": 400, "great": 100, "good": 0, "bad": 0, "poor": 12}, "play_count": 3},
            {"client_type": "lr2", "fumen_md5": f1["md5"], "clear_type": 4, "exscore": 700, "min_bp": 30, "notes": 500, "play_count": 2},
            {"client_type": "lr2", "fumen_md5": _hex(128), "clear_type": 0, "play_count": 0},  # unplayed row
            {"client_type": "beatoraja", "fumen_sha256": f1["sha"], "fumen_md5": f1["md5"], "scorehash": "bea-best",
             "clear_type": 6, "exscore": 1500, "min_bp": 4, "notes": 1000, "play_count": 7,
             "recorded_at": datetime(2026, 11, 10, 20, tzinfo=UTC).isoformat()},
            {"client_type": "beatoraja", "fumen_sha256": f1["sha"], "fumen_md5": f1["md5"], "clear_type": 5, "exscore": 1400,
             "min_bp": 9, "notes": 1000, "recorded_at": datetime(2026, 11, 10, 18, tzinfo=UTC).isoformat()},  # scorelog, same day
            {"client_type": "beatoraja", "fumen_sha256": f1["sha"], "fumen_md5": f1["md5"], "clear_type": 4, "exscore": 1300,
             "min_bp": 15, "notes": None, "recorded_at": datetime(2026, 11, 3, 18, tzinfo=UTC).isoformat()},  # notes unknown
            {"client_type": "beatoraja", "fumen_sha256": f3["sha"], "fumen_md5": f3["md5"], "scorehash": "bea-f3",
             "clear_type": 5, "exscore": 800, "min_bp": 20, "notes": 600, "recorded_at": datetime(2026, 11, 12, tzinfo=UTC).isoformat()},
            {"client_type": "beatoraja", "fumen_sha256": f4["sha"], "fumen_md5": f4["md5"], "scorehash": "bea-f4",
             "clear_type": 5, "exscore": 300, "min_bp": 2, "notes": 200, "recorded_at": datetime(2026, 11, 13, tzinfo=UTC).isoformat()},
            {"client_type": "lr2", "fumen_hash_others": course_hash, "clear_type": 5, "exscore": 2000, "min_bp": 30,
             "judgments": {"perfect": 900, "great": 200, "good": 0, "bad": 0, "poor": 30}, "play_count": 1},
            {"client_type": "beatoraja", "fumen_hash_others": f1["sha"] * 2, "scorehash": "course-a", "clear_type": 5,
             "exscore": 1800, "min_bp": 40, "options": {"mode": 0}, "recorded_at": datetime(2026, 11, 14, tzinfo=UTC).isoformat()},
            {"client_type": "beatoraja", "fumen_hash_others": f1["sha"] * 2, "scorehash": "course-b", "clear_type": 4,
             "exscore": 1700, "min_bp": 50, "options": {"mode": 1}, "recorded_at": datetime(2026, 11, 15, tzinfo=UTC).isoformat()},
            bmz(1, 16),
            bmz(2, 17),
        ]


async def _rows(engine, uid):
    async with engine.connect() as conn:
        rows = (await conn.execute(text("""
            SELECT id, client_type, scorehash, fumen_sha256, fumen_md5, fumen_hash_others, fumen_id, clear_type, exscore,
                   rate, rank, max_combo, min_bp, play_count, clear_count, judgments, options, recorded_at, synced_at
            FROM user_scores WHERE user_id=:uid ORDER BY id
        """), {"uid": uid})).all()
    return [tuple(json.dumps(value, sort_keys=True) if isinstance(value, dict | list) else value for value in row) for row in rows]


async def _sync(engine, uid, items, *, batch=4, order=None, stats=False):
    """Upload like the client: batches, last one final, empty final if nothing to send."""
    from app.routers.sync import SyncRequest, sync_data

    order = order or list(range(len(items)))
    chunks = [order[i:i + batch] for i in range(0, len(order), batch)] or [[]]
    totals = {"inserted": 0, "synced": 0, "acked": set(), "errors": []}
    for number, chunk in enumerate(chunks):
        request = SyncRequest(
            scores=[items[i] for i in chunk],
            player_stats=[{"client_type": "lr2", "playcount": 10, "clearcount": 5, "playtime": 100}] if stats else [],
            is_final_batch=number == len(chunks) - 1, fingerprint_ack=True,
        )
        async with AsyncSession(engine, expire_on_commit=False) as session:
            response = await sync_data(request, False, SimpleNamespace(id=uid), session)
        totals["inserted"] += response.inserted_scores
        totals["synced"] += response.synced_scores
        totals["errors"] += response.errors
        totals["acked"].update(chunk[i] for i in response.cacheable_indices or [])
    return totals


@pytest.mark.asyncio
async def test_quick_full_forced_alternation_adds_no_rows(monkeypatch):
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.tasks.ranking_calculator import recalculate_user_rankings

    monkeypatch.setattr(recalculate_user_rankings, "delay", lambda _value: None)
    fx = _Fixture()
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": fx.uid, "name": f"test-{fx.uid}"})
            await conn.execute(text("INSERT INTO difficulty_tables (id, name, is_default) VALUES (:id, 'idem', false)"), {"id": fx.table})
            for fumen, notes in ((fx.f1, 1000), (fx.f2, None)):
                fid = await conn.scalar(text("INSERT INTO fumens (md5, sha256, notes_total) VALUES (:md5, :sha, :notes) RETURNING fumen_id"),
                                        {"md5": fumen["md5"], "sha": fumen["sha"], "notes": notes})
                await conn.execute(text("INSERT INTO fumen_table_entries (fumen_id, table_id, level) VALUES (:fid, :tid, '1')"), {"fid": fid, "tid": fx.table})
            await conn.execute(text("INSERT INTO fumens (md5) VALUES (:md5)"), {"md5": fx.f3["md5"]})
        items = fx.payload()
        forced_order = list(range(len(items)))
        random.Random(9).shuffle(forced_order)

        first = await _sync(engine, fx.uid, items, batch=4)
        assert first["errors"] == []
        # Trust the FIRST upload's acks, exactly like the real fingerprinting client.
        immediate_quick = await _sync(engine, fx.uid, [item for i, item in enumerate(items) if i not in first["acked"]], batch=3)
        assert immediate_quick["errors"] == []
        after_first_quick = await _rows(engine, fx.uid)
        await _sync(engine, fx.uid, items, batch=5)
        baseline = await _rows(engine, fx.uid)
        assert after_first_quick == baseline
        acked = (await _sync(engine, fx.uid, items, batch=4))["acked"]

        courses = {i for i, item in enumerate(items) if item.get("fumen_hash_others")}
        unknown_chart = next(i for i, item in enumerate(items) if item.get("fumen_sha256") == fx.f4["sha"])
        assert {i for i, item in enumerate(items) if item["client_type"] == "bmz_beatoraja"} <= acked
        assert not acked & courses            # always resent
        assert unknown_chart not in acked             # unresolved: a later fumen import must still repair it
        assert {0, 1, 2, 3, 4, 5, 6} <= acked         # resolved+paired charts (f3 paired by this sync's backfill), unplayed row

        quick_subset = [i for i in range(len(items)) if i not in acked]
        steps = [
            ("quick", lambda: _sync(engine, fx.uid, [items[i] for i in quick_subset], batch=3)),
            ("full", lambda: _sync(engine, fx.uid, items, batch=4)),
            ("forced", lambda: _sync(engine, fx.uid, items, batch=2, order=forced_order)),
            ("quick-empty+stats", lambda: _sync(engine, fx.uid, [], stats=True)),
            ("full", lambda: _sync(engine, fx.uid, items, batch=6)),
        ]
        for name, step in steps:
            result = await step()
            assert result["errors"] == [], name
            assert result["inserted"] == 0, name
            assert await _rows(engine, fx.uid) == baseline, name

        # Later server metadata arrival: course notes become known. Courses are never
        # cached, so the existing intended one-time repair still happens, then converges.
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE fumens SET notes_total = 600 WHERE md5 = :md5"), {"md5": fx.f2["md5"]})
        before = len(baseline)
        repaired = await _sync(engine, fx.uid, [items[i] for i in quick_subset], batch=3)
        assert repaired["errors"] == []
        after_repair = await _rows(engine, fx.uid)
        assert len(after_repair) - before == repaired["inserted"] <= 1
        for name, order in (("full", None), ("forced", forced_order)):
            converged = await _sync(engine, fx.uid, items, batch=4, order=order)
            assert converged["inserted"] == 0, name
            assert await _rows(engine, fx.uid) == after_repair, name
    finally:
        async with engine.begin() as conn:
            # Synthetic player stats are retained (never deleted); settle orchestration
            # state so no due work from this user leaks into other tests.
            await conn.execute(text("""
                UPDATE user_ranking_recalc_state
                SET applied_version = requested_version, completed_version = requested_version,
                    next_retry_at = NULL, force_full = false, dirty_from = NULL, affected_table_ids = '[]'::jsonb
                WHERE user_id = :id
            """), {"id": fx.uid})
            await conn.execute(text("DELETE FROM fumens WHERE md5 = ANY(:md5s)"), {"md5s": [fx.f1["md5"], fx.f2["md5"], fx.f3["md5"], fx.f4["md5"]]})
            await conn.execute(text("DELETE FROM difficulty_tables WHERE id=:id"), {"id": fx.table})
            await conn.execute(text("DELETE FROM ranking_content_revisions WHERE table_id=:id"), {"id": fx.table})
        await engine.dispose()


@pytest.mark.asyncio
async def test_acknowledgments_follow_switch_request_and_errors(monkeypatch):
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from app.core.config import settings
    from app.routers.sync import SyncRequest, sync_data
    from app.tasks.ranking_calculator import recalculate_user_rankings

    monkeypatch.setattr(recalculate_user_rankings, "delay", lambda _value: None)
    engine = create_async_engine(url)
    uid, md5, sha = uuid.uuid4(), _hex(128), _hex(256)
    item = {"client_type": "beatoraja", "fumen_sha256": sha, "fumen_md5": md5, "scorehash": "ack", "clear_type": 5,
            "exscore": 100, "notes": 100, "recorded_at": datetime(2026, 11, 1, tzinfo=UTC).isoformat()}
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"), {"id": uid, "name": f"test-{uid}"})
            await conn.execute(text("INSERT INTO fumens (md5, sha256) VALUES (:md5, :sha)"), {"md5": md5, "sha": sha})

        async def send(**flags):
            async with AsyncSession(engine, expire_on_commit=False) as session:
                return await sync_data(SyncRequest(scores=[item], **flags), False, SimpleNamespace(id=uid), session)

        assert (await send()).cacheable_indices is None                      # legacy clients: unchanged response
        assert (await send(fingerprint_ack=True)).cacheable_indices == [0]
        monkeypatch.setattr(settings, "SYNC_FINGERPRINT_ENABLED", False)
        assert (await send(fingerprint_ack=True)).cacheable_indices is None  # server switch off
        monkeypatch.setattr(settings, "SYNC_FINGERPRINT_ENABLED", True)

        from app.routers import sync as sync_module

        def broken(*_args, **_kwargs):
            raise RuntimeError("item failed")

        monkeypatch.setattr(sync_module, "_is_improvement", broken)
        failed = await send(fingerprint_ack=True)
        assert failed.errors and failed.cacheable_indices == []
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM users WHERE id=:id"), {"id": uid})
            await conn.execute(text("DELETE FROM fumens WHERE md5=:md5"), {"md5": md5})
        await engine.dispose()


@pytest.mark.asyncio
async def test_bmz_daily_and_course_snapshots_use_normal_score_paths(monkeypatch):
    url = _disposable_url()
    if url is None:
        pytest.skip("Requires the explicitly isolated sync optimization database")
    from datetime import date
    from app.routers import sync
    from app.routers.analysis import _get_daily_plays

    monkeypatch.setattr(sync, "_dispatch_off_loop", lambda *_args: None)
    monkeypatch.setattr(sync, "_schedule_ranking_recalculation", lambda *_args: None)
    uid = uuid.uuid4()
    sha = _hex(256)
    course_hash = sha + _hex(256)
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("INSERT INTO users (id, username) VALUES (:uid, :name)"),
                               {"uid": uid, "name": f"bmz-snapshot-{uid}"})
            await conn.execute(text("INSERT INTO fumens (sha256, notes_total) VALUES (:sha, 100)"), {"sha": sha})
        base = {"client_type": "bmz_beatoraja", "fumen_sha256": sha, "notes": 100,
                "clear_type": 1, "exscore": 100, "judgments": {"epg": 50},
                "play_count": 1, "clear_count": 0, "recorded_at": "2026-11-20T10:00:00Z"}
        same_day = {**base, "play_count": 2, "clear_type": 5, "clear_count": 1,
                    "recorded_at": "2026-11-20T11:00:00Z"}
        next_day = {**same_day, "play_count": 4, "recorded_at": "2026-11-21T12:00:00Z"}
        course = {"client_type": "bmz_beatoraja", "fumen_hash_others": course_hash,
                  "scorehash": "bmz:course:" + _hex(256), "clear_type": 1,
                  "play_count": 1, "clear_count": 0, "recorded_at": "2026-11-20T10:00:00Z"}
        course_update = {**course, "play_count": 2, "clear_count": 1, "clear_type": 5}
        course_next = {**course_update, "play_count": 3, "scorehash": "bmz:course:" + _hex(256),
                       "recorded_at": "2026-11-21T10:00:00Z"}
        for item, expected_inserts in [(base, 1), (same_day, 0), (next_day, 1),
                                       (course, 1), (course_update, 0), (course_next, 1)]:
            response = await _sync(engine, uid, [item])
            assert response["errors"] == []
            assert response["inserted"] == expected_inserts
            assert response["acked"] == (set() if item.get("fumen_hash_others") else {0})
        baseline = await _rows(engine, uid)
        replay = await _sync(engine, uid, [same_day, next_day, course_update, course_next])
        assert replay["errors"] == []
        assert replay["inserted"] == replay["synced"] == 0
        assert await _rows(engine, uid) == baseline
        async with AsyncSession(engine) as session:
            days = await _get_daily_plays(
                SimpleNamespace(id=uid), "bmz", date(2026, 11, 20), date(2026, 11, 22), session,
            )
            assert days == {"2026-11-20": 2, "2026-11-21": 2}
            courses = (await session.execute(text("""
                SELECT play_count, clear_type FROM user_scores
                WHERE user_id = :uid AND fumen_hash_others IS NOT NULL
                ORDER BY recorded_at
            """), {"uid": uid})).all()
            assert courses == [(2, 5), (3, 5)]
    finally:
        await engine.dispose()

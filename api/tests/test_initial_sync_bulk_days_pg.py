"""First-sync rows are hidden only on bulk days (>= 200 chart rows per client and UTC day).

Runs against an explicitly disposable PostgreSQL database because the
activity queries rely on PostgreSQL date/timezone functions.
"""
import os
import secrets
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models.score import UserScore
from app.routers.analysis import _initial_sync_exclusion_filters, get_score_updates
from app.services.initial_sync import BULK_INITIAL_SYNC_MIN_ROWS, fetch_bulk_initial_sync_days, score_day_expr

FIRST_LR2 = datetime(2026, 3, 27, 20, 0, tzinfo=UTC)
FIRST_BEA = datetime(2026, 3, 27, 20, 0, tzinfo=UTC)
FIRST_BMZ = datetime(2026, 12, 12, 8, 44, tzinfo=UTC)


def _disposable_url() -> str | None:
    url = os.getenv("OJIK_DISPOSABLE_TEST_DATABASE_URL", "")
    if not url:
        return None
    parsed = make_url(url)
    if (parsed.drivername == "postgresql+asyncpg" and parsed.host in {"127.0.0.1", "localhost"}
            and parsed.database in {"sync_opt_test", "ojik_bms_test"}):
        return url
    return None


def _row(uid, client_type, *, synced_at, recorded_at=None, clear_type=5, course=False):
    return {
        "id": uuid.uuid4(), "user_id": uid, "client_type": client_type,
        "fumen_sha256": None if course or client_type == "lr2" else secrets.token_hex(32),
        "fumen_md5": None if course else secrets.token_hex(16),
        "fumen_hash_others": secrets.token_hex(32) if course else None,
        "clear_type": clear_type, "exscore": 100, "min_bp": 10, "max_combo": 50, "play_count": 1,
        "recorded_at": recorded_at, "synced_at": synced_at,
    }


def _fixture_rows(uid):
    rows = []
    # LR2: 200 undated first-sync rows lumped on the sync day -> bulk, hidden.
    rows += [_row(uid, "lr2", synced_at=FIRST_LR2 + timedelta(minutes=1)) for _ in range(BULK_INITIAL_SYNC_MIN_ROWS)]
    # Beatoraja day A: 199 chart rows + NO PLAY rows + a course row -> below threshold, shown.
    day_a = datetime(2025, 1, 6, 12, tzinfo=UTC)
    rows += [_row(uid, "beatoraja", synced_at=FIRST_BEA + timedelta(minutes=2), recorded_at=day_a)
             for _ in range(BULK_INITIAL_SYNC_MIN_ROWS - 1)]
    rows += [_row(uid, "beatoraja", synced_at=FIRST_BEA + timedelta(minutes=2), recorded_at=day_a, clear_type=0)
             for _ in range(5)]
    rows.append(_row(uid, "beatoraja", synced_at=FIRST_BEA + timedelta(minutes=2), recorded_at=day_a, course=True))
    # Beatoraja day B: 200 first-sync rows (bulk, hidden incl. its course) + 1 later row (always shown).
    day_b = datetime(2025, 2, 1, 12, tzinfo=UTC)
    rows += [_row(uid, "beatoraja", synced_at=FIRST_BEA + timedelta(minutes=3), recorded_at=day_b)
             for _ in range(BULK_INITIAL_SYNC_MIN_ROWS)]
    rows.append(_row(uid, "beatoraja", synced_at=FIRST_BEA + timedelta(minutes=3), recorded_at=day_b, course=True))
    rows.append(_row(uid, "beatoraja", synced_at=FIRST_BEA + timedelta(days=30), recorded_at=day_b))
    # BMZ: 44 first-sync snapshots over two days -> shown (counted across BMZ rules).
    for index in range(44):
        client = "bmz_lr2oraja" if index % 2 else "bmz_beatoraja"
        day = datetime(2026, 11, 20 + index % 2, 9, tzinfo=UTC)
        rows.append(_row(uid, client, synced_at=FIRST_BMZ + timedelta(seconds=4), recorded_at=day))
    return rows


async def _visible_count(session, user, bulk_days, day: date) -> int:
    day_col = score_day_expr(UserScore.recorded_at, UserScore.synced_at)
    return (await session.execute(
        select(func.count()).select_from(UserScore).where(
            UserScore.user_id == user.id,
            UserScore.clear_type != 0,
            day_col == day,
            *_initial_sync_exclusion_filters(user, bulk_days),
        )
    )).scalar_one()


@pytest.mark.asyncio
async def test_first_sync_rows_hidden_only_on_bulk_days():
    url = _disposable_url()
    if not url:
        pytest.skip("Requires the explicitly isolated test database")
    engine = create_async_engine(url)
    uid = uuid.uuid4()
    first_synced_at = {
        "lr2": FIRST_LR2.isoformat(),
        "beatoraja": FIRST_BEA.isoformat(),
        "bmz": FIRST_BMZ.isoformat(),
    }
    user = SimpleNamespace(id=uid, first_synced_at=first_synced_at, is_active=True)
    try:
        async with engine.begin() as conn:
            await conn.execute(
                text("INSERT INTO users (id, username, is_active, is_admin) VALUES (:id, :name, true, false)"),
                {"id": uid, "name": f"test-{uid}"},
            )
            await conn.execute(UserScore.__table__.insert(), _fixture_rows(uid))

        async with AsyncSession(engine, expire_on_commit=False) as session:
            bulk_days = await fetch_bulk_initial_sync_days(session, user)
            assert bulk_days == {
                "lr2": frozenset({date(2026, 3, 27)}),
                "beatoraja": frozenset({date(2025, 2, 1)}),
                "bmz": frozenset(),
            }

            assert await _visible_count(session, user, bulk_days, date(2026, 3, 27)) == 0
            assert await _visible_count(session, user, bulk_days, date(2025, 1, 6)) == BULK_INITIAL_SYNC_MIN_ROWS
            assert await _visible_count(session, user, bulk_days, date(2025, 2, 1)) == 1
            assert await _visible_count(session, user, bulk_days, date(2026, 11, 20)) == 22

            async def resolve_target(_user_id, _current_user, _db):
                return user

            import app.routers.analysis as analysis
            original = analysis._resolve_target_user
            analysis._resolve_target_user = resolve_target
            try:
                bmz_day = await get_score_updates(client_type=None, date="2026-11-21", limit=50, user_id=uid, current_user=None, db=session)
                lr2_day = await get_score_updates(client_type=None, date="2026-03-27", limit=50, user_id=uid, current_user=None, db=session)
            finally:
                analysis._resolve_target_user = original

        bmz_entries = [entry for entries in bmz_day.values() if isinstance(entries, list) for entry in entries]
        assert bmz_entries, "BMZ first-sync day below the threshold must show its records"
        assert all(entry.get("is_initial_sync") for entry in bmz_entries if "is_initial_sync" in entry)
        assert not any(entries for entries in lr2_day.values() if isinstance(entries, list))
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM user_scores WHERE user_id=:uid"), {"uid": uid})
            await conn.execute(text("DELETE FROM users WHERE id=:uid"), {"uid": uid})
        await engine.dispose()

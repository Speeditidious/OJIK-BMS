"""Tests for derived fumen play popularity maintenance."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

from app.models.fumen import (
    Fumen,
    FumenPlayPopularity,
    FumenPopularityDirty,
    FumenPopularityWindow,
)
from app.models.score import UserPlayerStats, UserScore
from app.services.fumen_popularity import (
    mark_fumens_dirty,
    rebuild_popularity_window,
    refresh_dirty_fumen_popularity,
    refresh_popularity_window_for_fumens,
    rerank_popularity_window,
)


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kw):
    return "JSON"


class _PostgresDialect:
    name = "postgresql"


class _PostgresBind:
    dialect = _PostgresDialect()


class _CapturingPostgresSession:
    def __init__(self):
        self.statement = None
        self.parameters = None

    def get_bind(self):
        return _PostgresBind()

    async def execute(self, statement, parameters=None):
        self.statement = statement
        self.parameters = parameters


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        for ddl in (
            """
            CREATE TABLE fumens (
                fumen_id CHAR(32) PRIMARY KEY,
                sha256 VARCHAR(64),
                md5 VARCHAR(32),
                title TEXT,
                artist TEXT,
                bpm_min FLOAT,
                bpm_max FLOAT,
                bpm_main FLOAT,
                notes_total INTEGER,
                notes_n INTEGER,
                notes_ln INTEGER,
                notes_s INTEGER,
                notes_ls INTEGER,
                total INTEGER,
                length INTEGER,
                keymode INTEGER,
                youtube_url TEXT,
                file_url TEXT,
                file_url_diff TEXT,
                added_by_user_id CHAR(32),
                created_at DATETIME,
                updated_at DATETIME
            )
            """,
            """
            CREATE TABLE user_scores (
                id CHAR(32) PRIMARY KEY,
                user_id CHAR(32) NOT NULL,
                client_type VARCHAR(32) NOT NULL,
                scorehash TEXT,
                fumen_sha256 VARCHAR(64),
                fumen_md5 VARCHAR(32),
                fumen_hash_others TEXT,
                fumen_id CHAR(32),
                clear_type INTEGER,
                exscore INTEGER,
                rate FLOAT,
                rank VARCHAR(4),
                max_combo INTEGER,
                min_bp INTEGER,
                play_count INTEGER,
                clear_count INTEGER,
                judgments JSON,
                options JSON,
                recorded_at DATETIME,
                synced_at DATETIME
            )
            """,
            """
            CREATE TABLE user_player_stats (
                id CHAR(32) PRIMARY KEY,
                user_id CHAR(32) NOT NULL,
                client_type VARCHAR(32) NOT NULL,
                synced_at DATETIME NOT NULL,
                playcount INTEGER,
                clearcount INTEGER,
                playtime BIGINT,
                judgments JSON
            )
            """,
            """
            CREATE TABLE fumen_play_popularity (
                fumen_id CHAR(32) PRIMARY KEY,
                played_user_count INTEGER NOT NULL DEFAULT 0,
                total_play_count INTEGER NOT NULL DEFAULT 0,
                updated_at DATETIME
            )
            """,
            """
            CREATE TABLE fumen_popularity_dirty (
                fumen_id CHAR(32) PRIMARY KEY,
                queued_at DATETIME
            )
            """,
            """
            CREATE TABLE fumen_popularity_window (
                window VARCHAR(16) NOT NULL,
                fumen_id CHAR(32) NOT NULL,
                rank INTEGER NOT NULL,
                played_user_count INTEGER NOT NULL DEFAULT 0,
                play_count INTEGER NOT NULL DEFAULT 0,
                computed_at DATETIME,
                PRIMARY KEY (window, fumen_id)
            )
            """,
        ):
            await conn.execute(sa.text(ddl))

    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False, autoflush=False)
    async with Session() as session:
        yield session
        await session.rollback()
    await engine.dispose()


@pytest.mark.asyncio
async def test_postgres_rerank_quotes_window_keyword():
    session = _CapturingPostgresSession()

    await rerank_popularity_window(session, "weekly")

    sql = str(session.statement)
    assert 'SELECT "window", fumen_id' in sql
    assert 'WHERE "window" = :window' in sql
    assert 'fpw."window" = ranked."window"' in sql
    assert "SELECT window, fumen_id" not in sql
    assert session.parameters == {"window": "weekly"}


def _fid() -> uuid.UUID:
    return uuid.uuid4()


async def _add_score(
    db: AsyncSession,
    *,
    fumen_id: uuid.UUID | None,
    user_id: uuid.UUID,
    play_count: int | None,
    client_type: str = "beatoraja",
    synced_at: datetime | None = None,
    sha256: str | None = None,
    md5: str | None = None,
    other_hash: str | None = None,
) -> None:
    db.add(
        UserScore(
            id=uuid.uuid4(),
            user_id=user_id,
            client_type=client_type,
            fumen_id=fumen_id,
            fumen_sha256=sha256,
            fumen_md5=md5,
            fumen_hash_others=other_hash,
            play_count=play_count,
            synced_at=synced_at or datetime.now(UTC),
        )
    )


async def _add_player_stats(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    client_type: str,
    synced_at: datetime,
    playcount: int | None,
    playtime: int | None,
) -> None:
    db.add(
        UserPlayerStats(
            id=uuid.uuid4(),
            user_id=user_id,
            client_type=client_type,
            synced_at=synced_at,
            playcount=playcount,
            playtime=playtime,
        )
    )


@pytest.mark.asyncio
async def test_mark_fumens_dirty_is_idempotent(db_session: AsyncSession):
    fumen_id = _fid()
    db_session.add(Fumen(fumen_id=fumen_id, sha256="a" * 64, title="Air"))
    await db_session.flush()

    await mark_fumens_dirty(db_session, [fumen_id, fumen_id, None])
    await mark_fumens_dirty(db_session, [])
    await mark_fumens_dirty(db_session, [fumen_id])
    await db_session.flush()

    count = (
        await db_session.execute(sa.select(sa.func.count()).select_from(FumenPopularityDirty))
    ).scalar_one()
    assert count == 1


@pytest.mark.asyncio
async def test_refresh_dirty_popularity_counts_distinct_users_and_current_plays(db_session: AsyncSession):
    fumen_id = _fid()
    user_a = _fid()
    user_b = _fid()
    db_session.add(Fumen(fumen_id=fumen_id, sha256="b" * 64, title="Air"))
    await db_session.flush()
    await _add_score(db_session, fumen_id=fumen_id, user_id=user_a, play_count=3)
    await _add_score(db_session, fumen_id=fumen_id, user_id=user_a, play_count=5)
    await _add_score(db_session, fumen_id=fumen_id, user_id=user_b, play_count=2)
    await _add_score(db_session, fumen_id=fumen_id, user_id=_fid(), play_count=99, other_hash="course")
    await mark_fumens_dirty(db_session, [fumen_id])
    await db_session.flush()

    processed = await refresh_dirty_fumen_popularity(db_session)

    row = (
        await db_session.execute(
            sa.select(FumenPlayPopularity).where(FumenPlayPopularity.fumen_id == fumen_id)
        )
    ).scalar_one()
    assert processed == 1
    assert row.played_user_count == 2
    assert row.total_play_count == 7
    dirty_count = (
        await db_session.execute(sa.select(sa.func.count()).select_from(FumenPopularityDirty))
    ).scalar_one()
    assert dirty_count == 0
    assert await refresh_dirty_fumen_popularity(db_session) == 0


@pytest.mark.asyncio
async def test_refresh_dirty_popularity_resolves_hash_only_scores(db_session: AsyncSession):
    sha_fumen_id = _fid()
    md5_fumen_id = _fid()
    db_session.add_all(
        [
            Fumen(fumen_id=sha_fumen_id, sha256="c" * 64, title="Sha"),
            Fumen(fumen_id=md5_fumen_id, md5="d" * 32, title="Md5"),
        ]
    )
    await db_session.flush()
    await _add_score(db_session, fumen_id=None, user_id=_fid(), play_count=4, sha256="c" * 64)
    await _add_score(db_session, fumen_id=None, user_id=_fid(), play_count=None, md5="d" * 32)
    await mark_fumens_dirty(db_session, [sha_fumen_id, md5_fumen_id])
    await db_session.flush()

    assert await refresh_dirty_fumen_popularity(db_session) == 2

    rows = {
        row.fumen_id: row
        for row in (
            await db_session.execute(sa.select(FumenPlayPopularity))
        ).scalars()
    }
    assert rows[sha_fumen_id].played_user_count == 1
    assert rows[sha_fumen_id].total_play_count == 4
    assert rows[md5_fumen_id].played_user_count == 1
    assert rows[md5_fumen_id].total_play_count == 0


@pytest.mark.asyncio
async def test_window_refresh_uses_play_count_delta_from_before_window_and_reranks(db_session: AsyncSession):
    first_id = _fid()
    second_id = _fid()
    user = _fid()
    now = datetime.now(UTC)
    db_session.add_all(
        [
            Fumen(fumen_id=first_id, sha256="e" * 64, title="First"),
            Fumen(fumen_id=second_id, sha256="f" * 64, title="Second"),
        ]
    )
    await db_session.flush()
    await _add_score(db_session, fumen_id=first_id, user_id=user, play_count=4, synced_at=now - timedelta(days=8))
    await _add_score(db_session, fumen_id=first_id, user_id=user, play_count=6, synced_at=now)
    await _add_score(db_session, fumen_id=second_id, user_id=_fid(), play_count=1, synced_at=now - timedelta(days=8))
    await db_session.flush()

    refreshed = await refresh_popularity_window_for_fumens(db_session, "weekly", [first_id, second_id])

    rows = (
        await db_session.execute(
            sa.select(FumenPopularityWindow).order_by(FumenPopularityWindow.rank)
        )
    ).scalars().all()
    assert refreshed == 2
    assert [(r.fumen_id, r.rank, r.played_user_count, r.play_count) for r in rows] == [
        (first_id, 1, 1, 2)
    ]


@pytest.mark.asyncio
async def test_window_refresh_counts_new_weekly_fumen_from_zero_for_existing_user(db_session: AsyncSession):
    old_id = _fid()
    new_id = _fid()
    user = _fid()
    now = datetime.now(UTC)
    db_session.add_all(
        [
            Fumen(fumen_id=old_id, sha256="1" * 64, title="Old"),
            Fumen(fumen_id=new_id, sha256="2" * 64, title="New"),
        ]
    )
    await db_session.flush()
    await _add_score(db_session, fumen_id=old_id, user_id=user, play_count=10, synced_at=now - timedelta(days=8))
    await _add_score(db_session, fumen_id=new_id, user_id=user, play_count=3, synced_at=now)
    await db_session.flush()

    refreshed = await refresh_popularity_window_for_fumens(db_session, "weekly", [new_id])

    rows = (
        await db_session.execute(
            sa.select(FumenPopularityWindow).order_by(FumenPopularityWindow.rank)
        )
    ).scalars().all()
    assert refreshed == 1
    assert [(r.fumen_id, r.rank, r.played_user_count, r.play_count) for r in rows] == [
        (new_id, 1, 1, 3)
    ]


@pytest.mark.asyncio
async def test_window_refresh_ignores_first_sync_baseline_but_counts_later_increase(db_session: AsyncSession):
    fumen_id = _fid()
    other_id = _fid()
    user = _fid()
    now = datetime.now(UTC)
    first_sync_at = now - timedelta(days=2)
    db_session.add_all(
        [
            Fumen(fumen_id=fumen_id, sha256="3" * 64, title="First Sync"),
            Fumen(fumen_id=other_id, sha256="4" * 64, title="Other"),
        ]
    )
    await db_session.flush()
    await _add_score(db_session, fumen_id=other_id, user_id=user, play_count=99, synced_at=first_sync_at)
    await _add_score(db_session, fumen_id=fumen_id, user_id=user, play_count=20, synced_at=first_sync_at)
    await _add_score(db_session, fumen_id=fumen_id, user_id=user, play_count=23, synced_at=now)
    await db_session.flush()

    refreshed = await refresh_popularity_window_for_fumens(db_session, "weekly", [fumen_id, other_id])

    rows = (
        await db_session.execute(
            sa.select(FumenPopularityWindow).order_by(FumenPopularityWindow.rank)
        )
    ).scalars().all()
    assert refreshed == 2
    assert [(r.fumen_id, r.rank, r.played_user_count, r.play_count) for r in rows] == [
        (fumen_id, 1, 1, 3)
    ]


@pytest.mark.asyncio
async def test_window_refresh_treats_initial_sync_window_as_baseline(db_session: AsyncSession):
    fumen_id = _fid()
    first_seen_id = _fid()
    user = _fid()
    now = datetime.now(UTC)
    first_sync_at = now - timedelta(days=20)
    initial_chunk_at = first_sync_at + timedelta(hours=2)
    db_session.add_all(
        [
            Fumen(fumen_id=fumen_id, sha256="5" * 64, title="Chunked Initial Sync"),
            Fumen(fumen_id=first_seen_id, sha256="6" * 64, title="First Seen"),
        ]
    )
    await db_session.flush()
    await _add_score(db_session, fumen_id=first_seen_id, user_id=user, play_count=99, synced_at=first_sync_at)
    await _add_score(db_session, fumen_id=fumen_id, user_id=user, play_count=20, synced_at=initial_chunk_at)
    await _add_score(db_session, fumen_id=fumen_id, user_id=user, play_count=23, synced_at=now)
    await db_session.flush()

    refreshed = await refresh_popularity_window_for_fumens(db_session, "monthly", [fumen_id, first_seen_id])

    rows = (
        await db_session.execute(
            sa.select(FumenPopularityWindow).order_by(FumenPopularityWindow.rank)
        )
    ).scalars().all()
    assert refreshed == 2
    assert [(r.fumen_id, r.rank, r.played_user_count, r.play_count) for r in rows] == [
        (fumen_id, 1, 1, 3)
    ]


@pytest.mark.asyncio
async def test_window_refresh_keeps_client_play_count_timelines_separate(db_session: AsyncSession):
    fumen_id = _fid()
    user = _fid()
    now = datetime.now(UTC)
    db_session.add(Fumen(fumen_id=fumen_id, sha256="7" * 64, title="Mixed Client"))
    await db_session.flush()
    await _add_score(
        db_session,
        fumen_id=fumen_id,
        user_id=user,
        client_type="lr2",
        play_count=11,
        synced_at=now - timedelta(days=28),
    )
    await _add_score(
        db_session,
        fumen_id=fumen_id,
        user_id=user,
        client_type="beatoraja",
        play_count=2,
        synced_at=now - timedelta(days=26),
    )
    await _add_score(
        db_session,
        fumen_id=fumen_id,
        user_id=user,
        client_type="lr2",
        play_count=12,
        synced_at=now - timedelta(days=6),
    )
    await _add_score(
        db_session,
        fumen_id=fumen_id,
        user_id=user,
        client_type="lr2",
        play_count=18,
        synced_at=now,
    )
    await db_session.flush()

    await refresh_popularity_window_for_fumens(db_session, "weekly", [fumen_id])
    weekly = (
        await db_session.execute(
            sa.select(FumenPopularityWindow).where(FumenPopularityWindow.window == "weekly")
        )
    ).scalar_one()
    await refresh_popularity_window_for_fumens(db_session, "monthly", [fumen_id])
    monthly = (
        await db_session.execute(
            sa.select(FumenPopularityWindow).where(FumenPopularityWindow.window == "monthly")
        )
    ).scalar_one()

    assert (weekly.played_user_count, weekly.play_count) == (1, 7)
    assert (monthly.played_user_count, monthly.play_count) == (1, 7)


@pytest.mark.asyncio
async def test_window_refresh_excludes_lr2_scores_from_unreliable_player_stats_day(db_session: AsyncSession):
    fumen_id = _fid()
    user = _fid()
    now = datetime.now(UTC)
    db_session.add(Fumen(fumen_id=fumen_id, sha256="8" * 64, title="Unreliable LR2"))
    await db_session.flush()
    await _add_score(
        db_session,
        fumen_id=fumen_id,
        user_id=user,
        client_type="lr2",
        play_count=10,
        synced_at=now - timedelta(days=8),
    )
    await _add_score(
        db_session,
        fumen_id=fumen_id,
        user_id=user,
        client_type="lr2",
        play_count=15,
        synced_at=now,
    )
    await _add_player_stats(
        db_session,
        user_id=user,
        client_type="lr2",
        synced_at=now,
        playcount=15,
        playtime=0,
    )
    await db_session.flush()

    refreshed = await refresh_popularity_window_for_fumens(db_session, "weekly", [fumen_id])

    rows = (
        await db_session.execute(
            sa.select(FumenPopularityWindow).where(FumenPopularityWindow.window == "weekly")
        )
    ).scalars().all()
    assert refreshed == 1
    assert rows == []


@pytest.mark.asyncio
async def test_rebuild_popularity_window_replaces_cache_with_window_deltas(db_session: AsyncSession):
    old_id = _fid()
    new_id = _fid()
    db_session.add_all(
        [
            Fumen(fumen_id=old_id, sha256="1" * 64, title="Old"),
            Fumen(fumen_id=new_id, sha256="2" * 64, title="New"),
            FumenPopularityWindow(window="monthly", fumen_id=old_id, rank=1, played_user_count=99, play_count=99),
        ]
    )
    await db_session.flush()
    user = _fid()
    now = datetime.now(UTC)
    await _add_score(db_session, fumen_id=old_id, user_id=user, play_count=4, synced_at=now - timedelta(days=31))
    await _add_score(db_session, fumen_id=new_id, user_id=user, play_count=1, synced_at=now - timedelta(days=31))
    await _add_score(db_session, fumen_id=new_id, user_id=user, play_count=7, synced_at=now)
    await db_session.flush()

    rebuilt = await rebuild_popularity_window(db_session, "monthly")

    rows = (
        await db_session.execute(sa.select(FumenPopularityWindow))
    ).scalars().all()
    assert rebuilt == 1
    assert [(r.window, r.fumen_id, r.rank, r.played_user_count, r.play_count) for r in rows] == [
        ("monthly", new_id, 1, 1, 6)
    ]


@pytest.mark.asyncio
async def test_rebuild_popularity_window_keeps_play_count_leaders_outside_player_top_50(
    db_session: AsyncSession,
):
    high_play_id = _fid()
    baseline_id = _fid()
    now = datetime.now(UTC)
    db_session.add_all(
        [
            Fumen(fumen_id=high_play_id, sha256="9" * 64, title="High Plays"),
            Fumen(fumen_id=baseline_id, sha256="a" * 64, title="Baseline"),
        ]
    )
    filler_ids = []
    for index in range(51):
        fumen_id = _fid()
        filler_ids.append(fumen_id)
        db_session.add(
            Fumen(
                fumen_id=fumen_id,
                sha256=f"{index:064x}",
                title=f"Many Players {index}",
            )
        )
    await db_session.flush()

    for fumen_id in filler_ids:
        for _ in range(3):
            user_id = _fid()
            await _add_score(
                db_session,
                fumen_id=baseline_id,
                user_id=user_id,
                play_count=1,
                synced_at=now - timedelta(days=31),
            )
            await _add_score(db_session, fumen_id=fumen_id, user_id=user_id, play_count=1, synced_at=now)
    high_play_user_id = _fid()
    await _add_score(
        db_session,
        fumen_id=baseline_id,
        user_id=high_play_user_id,
        play_count=1,
        synced_at=now - timedelta(days=31),
    )
    await _add_score(db_session, fumen_id=high_play_id, user_id=high_play_user_id, play_count=99, synced_at=now)
    await db_session.flush()

    rebuilt = await rebuild_popularity_window(db_session, "monthly")

    top_by_plays = (
        await db_session.execute(
            sa.select(FumenPopularityWindow)
            .where(FumenPopularityWindow.window == "monthly")
            .order_by(FumenPopularityWindow.play_count.desc())
            .limit(1)
        )
    ).scalar_one()
    assert rebuilt == 52
    assert top_by_plays.fumen_id == high_play_id
    assert top_by_plays.played_user_count == 1
    assert top_by_plays.play_count == 99


@pytest.mark.asyncio
async def test_bmz_popularity_ignores_rows_declaring_imported_plays(db_session: AsyncSession):
    """Native rows count as stored; rows with accumulated imports are never read."""
    fumen_id = _fid()
    user_id = _fid()
    now = datetime.now(UTC)
    db_session.add(Fumen(fumen_id=fumen_id, sha256='d'*64, title='BMZ'))
    await db_session.flush()
    for days, count, options in [(8, 5, {}), (2, 105, {'imported_play_count': 100}), (0, 6, {})]:
        db_session.add(UserScore(id=_fid(), user_id=user_id, client_type='bmz_lr2oraja', fumen_id=fumen_id, play_count=count, options={'source_kinds': ['Local'], **options}, synced_at=now-timedelta(days=days)))
    db_session.add(UserScore(id=_fid(), user_id=user_id, client_type='bmz_lr2oraja', fumen_id=fumen_id, play_count=5000, options={'history_only':True}, synced_at=now))
    await db_session.flush()
    await refresh_popularity_window_for_fumens(db_session, 'weekly', [fumen_id])
    result = (await db_session.execute(sa.select(FumenPopularityWindow))).scalar_one()
    assert result.play_count == 1
    await mark_fumens_dirty(db_session, [fumen_id])
    await refresh_dirty_fumen_popularity(db_session)
    result = (await db_session.execute(sa.select(FumenPlayPopularity))).scalar_one()
    assert result.total_play_count == 6


@pytest.mark.asyncio
async def test_bmz_import_only_does_not_count_as_a_popularity_player(db_session: AsyncSession):
    """Import-only BMZ records add neither plays nor players to popularity."""
    fumen_id = _fid()
    db_session.add(Fumen(fumen_id=fumen_id, sha256='e' * 64, title='Imported only'))
    db_session.add(UserScore(
        id=_fid(), user_id=_fid(), client_type='bmz_lr2oraja', fumen_id=fumen_id,
        play_count=100, options={'imported_play_count': 100}, synced_at=datetime.now(UTC),
    ))
    await db_session.flush()
    await mark_fumens_dirty(db_session, [fumen_id])
    await refresh_dirty_fumen_popularity(db_session)
    result = (await db_session.execute(sa.select(FumenPlayPopularity))).scalar_one()
    assert (result.played_user_count, result.total_play_count) == (0, 0)


@pytest.mark.asyncio
async def test_history_only_course_does_not_move_first_clear(db_session, monkeypatch):
    """Archived course imports must not replace the visible first-native-clear event."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from app.routers import analysis
    from app.models.course import Course
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    monkeypatch.setattr(analysis, '_resolve_target_user', AsyncMock(return_value=user))
    course_hash = 'a'*64
    db_session.add_all([
        UserScore(id=uuid.uuid4(), user_id=user.id, client_type='bmz_lr2oraja', fumen_hash_others=course_hash, clear_type=5, options={'source_kinds':['Local']}, recorded_at=datetime(2026,11,10,tzinfo=UTC), synced_at=datetime.now(UTC)),
        UserScore(id=uuid.uuid4(), user_id=user.id, client_type='bmz_lr2oraja', fumen_hash_others=course_hash, clear_type=3, options={'history_only':True,'source_kinds':['Lr2']}, recorded_at=datetime(2026,11,5,tzinfo=UTC), synced_at=datetime.now(UTC)),
    ])
    await db_session.flush()
    real_execute = db_session.execute
    async def execute(statement, *args, **kwargs):
        # Only course metadata lookup is mocked; the actual score+EXISTS query runs.
        if statement.column_descriptions[0]['entity'] is Course:
            result = MagicMock()
            result.scalars.return_value.all.return_value = [SimpleNamespace(sha256_list=[course_hash], md5_list=['b'*32], name='Test course', dan_title='Test')]
            return result
        return await real_execute(statement, *args, **kwargs)
    db_session.execute = execute
    result = await analysis.get_course_activity(year=None, days=None, client_type=None, date=None, user_id=None, current_user=user, db=db_session)
    assert [row['date'] for row in result] == ['2026-11-10']

"""Cumulative chart counters must agree across list display and personal search."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.ext.compiler import compiles

from app.models.fumen import Fumen
from app.models.score import UserScore
from app.routers.fumens import _build_field_condition, _build_score_agg_subquery
from app.services.fumen_user_scores import fetch_user_score_map


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kw):
    return "JSON"


@pytest_asyncio.fixture
async def count_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Fumen.__table__.create)
        await conn.run_sync(UserScore.__table__.create)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session
    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("include_bmz,expected", [(False, 20), (True, 50)])
async def test_chart_count_uses_max_cumulative_history_across_drivers(count_session, include_bmz, expected):
    """Adding historical snapshots or another driver must not inflate a chart count."""
    user_id = uuid.uuid4()
    fumen = Fumen(fumen_id=uuid.uuid4(), sha256="a" * 64, md5="b" * 32, notes_total=100,
                  created_at=datetime.now(UTC), updated_at=datetime.now(UTC))
    count_session.add(fumen)
    lanes = [("lr2", [3, 10]), ("beatoraja", [7, 20])]
    if include_bmz:
        lanes += [("bmz_beatoraja", [11, 30]), ("bmz_lr2oraja", [13, 40]), ("bmz_lr2oraja_dx", [17, 50])]
    for client_type, counts in lanes:
        for day, count in enumerate(counts, start=20):
            count_session.add(UserScore(
                id=uuid.uuid4(), user_id=user_id, fumen_id=fumen.fumen_id,
                client_type=client_type, fumen_sha256=None if client_type == "lr2" else fumen.sha256,
                fumen_md5=fumen.md5, play_count=count,
                recorded_at=datetime(2026, 11, day, tzinfo=UTC),
                synced_at=datetime(2026, 11, 23, tzinfo=UTC),
            ))
    await count_session.flush()

    scores = await fetch_user_score_map(count_session, user_id, [fumen])
    assert scores[fumen.fumen_id].play_count == expected


@pytest.mark.asyncio
async def test_chart_plays_filter_uses_cumulative_max(count_session):
    """Personal play search must use displayed counts rather than sums of snapshots."""
    user_id = uuid.uuid4()
    historical = Fumen(fumen_id=uuid.uuid4(), md5="a" * 32,
                       created_at=datetime.now(UTC), updated_at=datetime.now(UTC))
    higher = Fumen(fumen_id=uuid.uuid4(), md5="b" * 32,
                   created_at=datetime.now(UTC), updated_at=datetime.now(UTC))
    count_session.add_all([historical, higher])
    for fumen, counts in [(historical, [10, 20]), (higher, [25])]:
        for count in counts:
            count_session.add(UserScore(
                id=uuid.uuid4(), user_id=user_id, fumen_id=fumen.fumen_id,
                client_type="lr2", fumen_md5=fumen.md5, play_count=count,
                synced_at=datetime(2026, 11, 23, tzinfo=UTC),
            ))
    await count_session.flush()
    aggregate = _build_score_agg_subquery(user_id)
    query = sa.select(Fumen.fumen_id).join(aggregate, aggregate.c.fumen_id == Fumen.fumen_id)
    matching = await count_session.scalars(query.where(
        _build_field_condition("plays", ">=25", SimpleNamespace(id=user_id), aggregate)
    ))
    assert matching.all() == [higher.fumen_id]


@pytest.mark.asyncio
async def test_unlinked_lr2_snapshots_and_personal_sort_share_integrated_count(count_session):
    """The counter includes unlinked MD5-only history and excludes course rows."""
    from app.routers.fumens import _build_sort_cols
    from app.routers.scores import get_fumen_row_detail

    user = SimpleNamespace(id=uuid.uuid4())
    now = datetime.now(UTC)
    chart = Fumen(fumen_id=uuid.uuid4(), md5="c" * 32, sha256="c" * 64, created_at=now, updated_at=now)
    lower = Fumen(fumen_id=uuid.uuid4(), md5="d" * 32, created_at=now, updated_at=now)
    count_session.add_all([chart, lower])
    for day, plays in enumerate([47, 50, 51, 51], start=1):
        count_session.add(UserScore(
            id=uuid.uuid4(), user_id=user.id, client_type="lr2", fumen_md5=chart.md5, play_count=plays,
            clear_type=5, exscore=201-day, synced_at=datetime(2026, 11, day, tzinfo=UTC),
        ))
    count_session.add_all([
        UserScore(id=uuid.uuid4(), synced_at=now, user_id=user.id, client_type="beatoraja", fumen_id=chart.fumen_id, play_count=42, clear_type=5),
        UserScore(id=uuid.uuid4(), synced_at=now, user_id=user.id, client_type="bmz_lr2oraja", fumen_id=chart.fumen_id, play_count=3, clear_type=5),
        UserScore(id=uuid.uuid4(), synced_at=now, user_id=user.id, client_type="lr2", fumen_id=lower.fumen_id, play_count=50),
        UserScore(id=uuid.uuid4(), synced_at=now, user_id=user.id, client_type="lr2", fumen_id=chart.fumen_id, play_count=1000, fumen_hash_others="course"),
    ])
    await count_session.flush()
    scores = await fetch_user_score_map(count_session, user.id, [chart, lower])
    assert scores[chart.fumen_id].play_count == 51
    detail = await get_fumen_row_detail(chart.fumen_id, None, None, user, count_session)
    assert detail.play_count == 51
    assert {r.client_type: r.play_count for r in detail.records} == {
        "lr2": 51, "beatoraja": 42, "bmz_lr2oraja": 3,
    }
    aggregate = _build_score_agg_subquery(user.id)
    query = sa.select(Fumen.fumen_id).join(aggregate, aggregate.c.fumen_id == Fumen.fumen_id)
    ordered = (await count_session.scalars(query.order_by(*_build_sort_cols("personal_plays", "desc", aggregate)))).all()
    assert ordered == [chart.fumen_id, lower.fumen_id]

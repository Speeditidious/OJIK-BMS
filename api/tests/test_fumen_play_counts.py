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
                options={"source_kinds": ["Local"]} if client_type.startswith("bmz_") else {},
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

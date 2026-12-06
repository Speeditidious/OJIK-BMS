"""Regression coverage for course recognition and first-clear activity."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from app.models.score import UserScore
from app.routers import analysis, goals
from app.services.ranking_calculator import (
    batch_check_dan_clearance,
    check_dan_clearance,
)
from tests.test_sync_goal_achievement import _add_course
from tests.test_sync_goal_achievement import db_session as db_session


def _config(course):
    dan = SimpleNamespace(source_table=None, course_name=course.name, dan_title="Dan", priority=1)
    table = SimpleNamespace(slug="test", table_id=course.source_table_id, dans=[dan])
    return table, SimpleNamespace(get_table_by_slug=lambda _: table)


@pytest.mark.asyncio
async def test_dan_rejects_unknown_stage_then_matches_complete_order(db_session):
    md5s = ["a" * 32, "b" * 32]
    a, b, c = (letter * 64 for letter in "abc")
    course = await _add_course(db_session, md5_list=md5s, sha256_list=[a, None])
    user_id = uuid.uuid4()
    db_session.add(UserScore(
        id=uuid.uuid4(), user_id=user_id, client_type="beatoraja",
        fumen_hash_others=a + c, clear_type=5,
    ))
    await db_session.flush()
    table, config = _config(course)
    for hashes, expected in [([a, None], None), ([a, b], None), ([a, c], "Dan")]:
        course.sha256_list = hashes
        await db_session.flush()
        assert await batch_check_dan_clearance({user_id}, table, config, db_session) == {user_id: expected}
        assert await check_dan_clearance(user_id, table, config, db_session) == expected


@pytest.mark.asyncio
async def test_sha_only_course_is_recognized_and_reports_four_stages(db_session, monkeypatch):
    from app.models.difficulty_table import DifficultyTable

    sha = [letter * 64 for letter in "abcd"]
    course = await _add_course(db_session, sha256_list=sha)
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    db_session.add(UserScore(
        id=uuid.uuid4(), user_id=user.id, client_type="beatoraja",
        fumen_hash_others="".join(sha), clear_type=5,
        recorded_at=datetime(2026, 12, 1, tzinfo=UTC),
    ))
    await db_session.flush()
    activity = await _activity(db_session, user)
    assert [(row["course_name"], row["song_count"]) for row in activity] == [(course.name, 4)]

    table, config = _config(course)
    assert await check_dan_clearance(user.id, table, config, db_session) == "Dan"
    assert await batch_check_dan_clearance({user.id}, table, config, db_session) == {user.id: "Dan"}

    await _untyped_table(db_session, DifficultyTable)

    async def default_client(*_):
        return "beatoraja"

    monkeypatch.setattr(goals, "_resolve_default_client_type", default_client)
    response = await goals.list_target_courses(current_user=user, db=db_session)
    assert [(row["chart_count"], row["clear_type"]) for row in response["courses"]] == [(4, 5)]


async def _untyped_table(db, model):
    """Create a SQLite stand-in for a model whose DDL is PostgreSQL-only."""
    columns = ", ".join(f'"{column.name}"' for column in model.__table__.columns)
    await db.execute(sa.text(f"CREATE TABLE {model.__tablename__} ({columns})"))


async def _activity(db, user):
    return await analysis.get_course_activity(
        year=None, days=None, date=None, client_type=None, user_id=None, current_user=user, db=db,
    )


@pytest.mark.parametrize(
    ("client", "same_day", "expected"), [("beatoraja", True, 5), ("lr2", True, 5), ("lr2", False, 3)],
)
@pytest.mark.asyncio
async def test_first_course_clear_uses_best_lamp_in_earliest_tie(db_session, client, same_day, expected):
    md5, sha = "a" * 32, "b" * 64
    await _add_course(db_session, md5_list=[md5], sha256_list=[sha])
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    for index, (day, lamp) in enumerate([(1, 3), (1 if same_day else 2, 5)], start=1):
        ts = datetime(2026, 12, day, tzinfo=UTC)
        db_session.add(UserScore(
            id=uuid.UUID(int=index), user_id=user.id, client_type=client,
            fumen_hash_others=md5 if client == "lr2" else sha, clear_type=lamp,
            recorded_at=None if client == "lr2" else ts, synced_at=ts,
        ))
    await db_session.flush()
    rows = await _activity(db_session, user)
    assert [(row["date"], row["clear_type"]) for row in rows] == [("2026-12-01", expected)]

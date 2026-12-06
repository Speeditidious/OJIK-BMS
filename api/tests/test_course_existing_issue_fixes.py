"""Regression coverage for course recognition and first-clear activity."""

import uuid
from types import SimpleNamespace

import pytest

from app.models.score import UserScore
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

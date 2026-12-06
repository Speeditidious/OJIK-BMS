"""Weekly records use cumulative bests across score sources."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.models.score import UserScore
from app.services.weekly_records import (
    evaluate_user_records,
    fetch_fumen_candidate_user_ids,
)
from tests.test_sync_goal_achievement import db_session as db_session


@pytest.mark.parametrize(
    ("prior_scores", "expected_baseline", "expected_delta", "expected_improved"),
    [([1000], 1000, 300, True), ([1400, 1200], 1400, 0, True), ([1400, 1200], 1400, 0, False)],
)
@pytest.mark.parametrize("score_client", ["beatoraja", "bmz_beatoraja"])
def test_weekly_display_and_improvement_use_field_bests(
    prior_scores, expected_baseline, expected_delta, expected_improved, score_client,
):
    def score(day, client, clear, exscore):
        ts = datetime(2026, 12, day, tzinfo=UTC)
        return SimpleNamespace(
            id=day, recorded_at=None if client == "lr2" else ts, synced_at=ts,
            client_type=client,
            options={"bmz_native_best": {"clear_type": 1, "exscore": 700}} if client.startswith("bmz_") else None,
            clear_type=clear, exscore=exscore,
            rate=None, rank=None, min_bp=None, play_count=1,
        )

    prior_clear = 3 if expected_improved else 5
    rows = [
        score(day, "lr2", prior_clear, exscore)
        for day, exscore in enumerate(prior_scores, start=1)
    ] + [score(3, "lr2", 5, 1100), score(4, score_client, 3, 1300)]
    record = evaluate_user_records(
        {"u": rows}, datetime(2026, 12, 3, tzinfo=UTC), datetime(2026, 12, 6, tzinfo=UTC),
    )["u"]

    assert (record.best_clear_type, record.best_exscore) == (5, max(1300, expected_baseline))
    assert record.baseline.exscore == expected_baseline
    assert (record.improvement.exscore_delta or 0) == expected_delta
    assert record.improved is expected_improved


def test_weekly_option_follows_the_highest_exscore_record():
    """Merged rows show the arrangement of the record holding the best EX score."""
    def score(day, client, clear, exscore, options):
        ts = datetime(2026, 12, day, tzinfo=UTC)
        return SimpleNamespace(
            id=day, recorded_at=None if client == "lr2" else ts, synced_at=ts,
            client_type=client, options=options, clear_type=clear, exscore=exscore,
            rate=None, rank=None, min_bp=None, play_count=1,
        )

    rows = [
        score(3, "lr2", 5, 1100, {"op_best": 10}),
        score(4, "beatoraja", 3, 1300, {"option": 2}),
        score(5, "beatoraja", 3, None, {"option": 4}),
    ]
    record = evaluate_user_records(
        {"u": rows}, datetime(2026, 12, 3, tzinfo=UTC), datetime(2026, 12, 6, tzinfo=UTC),
    )["u"]

    assert record.best_clear_type == 5
    assert (record.best_client_type, record.best_options) == ("beatoraja", {"option": 2})


@pytest.mark.asyncio
async def test_score_sort_paginates_by_independent_best_exscore(db_session):
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    sha, md5 = "a" * 64, "b" * 32
    start, end = (datetime(2026, 12, day, tzinfo=UTC) for day in (3, 6))
    for user, client, clear, exscore in [
        (user_a, "lr2", 5, 1100),
        (user_a, "beatoraja", 3, 1300),
        (user_b, "lr2", 5, 1200),
    ]:
        db_session.add(UserScore(
            id=uuid.uuid4(), user_id=user, client_type=client, clear_type=clear, exscore=exscore,
            fumen_sha256=None if client == "lr2" else sha, fumen_md5=md5,
            recorded_at=None if client == "lr2" else start, synced_at=start,
        ))
    await db_session.flush()

    first = await fetch_fumen_candidate_user_ids(db_session, sha, md5, None, start, end, limit=1, offset=0)
    second = await fetch_fumen_candidate_user_ids(db_session, sha, md5, None, start, end, limit=1, offset=1)
    assert first == [user_a]
    assert second == [user_b]

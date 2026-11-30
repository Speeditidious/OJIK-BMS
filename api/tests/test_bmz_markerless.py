"""BMZ rows need no format marker: eligibility and comparisons use actual metadata.

``options.bmz_evidence`` is obsolete. It must never reach the database, whatever
value an older or malformed client sends.
"""
from datetime import UTC, date, datetime
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from app.models.score import UserScore
from app.routers.sync import ScoreSyncItem, SyncRequest
from app.utils import client_types
from tests.test_bmz_import_events import _analysis_tables, _sync_bmz
from tests.test_bmz_parity import _play_item, _score_updates, _sqlite_dates
from tests.test_sync_goal_achievement import db_session  # noqa: F401

OBSOLETE = "bmz_evidence"
SHA = "a" * 64


async def _stored_options(db):
    """Return the options of every score row exactly as persisted."""
    return (await db.execute(sa.select(UserScore.options).order_by(UserScore.recorded_at))).scalars().all()


def _legacy_item(client, **values):
    """Build an LR2 or Beatoraja payload item."""
    base = dict(
        client_type=client, fumen_sha256=SHA, scorehash="legacy", clear_type=4, exscore=100, play_count=1,
        recorded_at=datetime(2026, 11, 20, 9, tzinfo=UTC),
    )
    return ScoreSyncItem(**{**base, **values})


@pytest.mark.parametrize("value", [3, 2, 0, False, "", "3", None])
@pytest.mark.asyncio
async def test_inserted_options_never_keep_the_obsolete_key(db_session, value):
    """Any incoming value is discarded and the play itself is still accepted."""
    user = SimpleNamespace(id=uuid.uuid4())
    item = _play_item()
    sent = {**item.options, OBSOLETE: value}
    result = await _sync_bmz(SyncRequest(scores=[ScoreSyncItem(**{**item.model_dump(), "options": sent})]), user, db_session)
    assert (result.inserted_scores, result.errors) == (1, [])
    assert await _stored_options(db_session) == [item.options]


@pytest.mark.asyncio
async def test_markerless_payload_is_stored_unchanged_and_readable(db_session):
    user = SimpleNamespace(id=uuid.uuid4())
    item = _play_item()
    assert OBSOLETE not in item.options
    result = await _sync_bmz(SyncRequest(scores=[item]), user, db_session)
    assert (result.inserted_scores, result.errors) == (1, [])
    assert await _stored_options(db_session) == [item.options]
    visible = sa.select(sa.func.count()).select_from(UserScore).where(client_types.eligible_score(UserScore))
    assert await db_session.scalar(visible) == 1


@pytest.mark.parametrize("incoming_ex", [100, 40])
@pytest.mark.asyncio
async def test_refresh_drops_the_obsolete_key_from_both_sides(db_session, incoming_ex):
    """Refreshed options keep neither the stored nor the incoming marker."""
    user = SimpleNamespace(id=uuid.uuid4())
    item = _play_item()
    db_session.add(UserScore(
        id=uuid.uuid4(), user_id=user.id, client_type=item.client_type, fumen_sha256=SHA, scorehash=item.scorehash,
        clear_type=1, exscore=60, play_count=1, options={**item.options, OBSOLETE: 3},
        recorded_at=item.recorded_at, synced_at=datetime(2026, 11, 24, tzinfo=UTC),
    ))
    await db_session.flush()
    refreshed = ScoreSyncItem(**{**item.model_dump(), "exscore": incoming_ex, "options": {**item.options, "bmz_revision": [5, 1], OBSOLETE: "x"}})
    result = await _sync_bmz(SyncRequest(scores=[refreshed]), user, db_session)
    assert (result.metadata_updated, result.errors) == (1, [])
    [options] = await _stored_options(db_session)
    assert OBSOLETE not in options
    assert options["bmz_revision"] == [5, 1]


@pytest.mark.parametrize("client", ["lr2", "beatoraja"])
@pytest.mark.asyncio
async def test_legacy_insert_metadata_repair_and_merge_drop_only_that_key(db_session, client):
    """LR2/Beatoraja options are otherwise stored as sent."""
    user = SimpleNamespace(id=uuid.uuid4())
    steps = [
        (_legacy_item(client, options={"seed": 1, OBSOLETE: 3}), {"seed": 1}),
        # Non-improving metadata repair.
        (_legacy_item(client, options={"seed": 2, OBSOLETE: False}), {"seed": 2}),
    ]
    for item, expected in steps:
        result = await _sync_bmz(SyncRequest(scores=[item]), user, db_session)
        assert result.errors == []
        assert await _stored_options(db_session) == [expected]
    # An improving same-day merge within one payload.
    day = [
        _legacy_item(client, scorehash=name, exscore=score, options={"seed": seed, OBSOLETE: ""}, recorded_at=datetime(2026, 11, 21, hour, tzinfo=UTC))
        for name, score, seed, hour in [("first", 110, 3, 9), ("better", 120, 4, 10)]
    ]
    result = await _sync_bmz(SyncRequest(scores=day), user, db_session)
    assert (result.inserted_scores, result.metadata_updated, result.errors) == (1, 1, [])
    assert await _stored_options(db_session) == [{"seed": 2}, {"seed": 4}]


MIXED = [
    {"bmz_import_only": False, "source_kinds": ["Local", "Lr2"]},
    {"bmz_import_only": False, "source_kinds": ["Beatoraja", "Local"]},
    {"bmz_import_only": False, "source_kinds": ["Lr2"]},
    {"bmz_import_only": False, "source_kinds": ["Local"], "imported_lr2": True},
    {"bmz_import_only": False, "source_kinds": ["Local"], "imported_play_count": 2},
]
NATIVE_FIELDS = {"bmz_event_order": 2, "bmz_baseline": None, "bmz_native_best": {"clear_type": 5, "exscore": 150, "notes": 100}}


@pytest.mark.parametrize("options", [*MIXED, {"bmz_import_only": True}, {"history_only": True}])
@pytest.mark.asyncio
async def test_imports_are_not_reintroduced_by_valid_native_fields_or_marker(db_session, options):
    """Neither play-state metadata nor the obsolete marker makes imports native."""
    user = SimpleNamespace(id=uuid.uuid4())
    item = _play_item()
    item = ScoreSyncItem(**{**item.model_dump(), "options": {**NATIVE_FIELDS, **options, OBSOLETE: 3}})
    result = await _sync_bmz(SyncRequest(scores=[item]), user, db_session)
    if options.get("history_only"):
        # Archived rows are never read back, even if one is ever stored.
        assert await db_session.scalar(sa.select(sa.func.count()).select_from(UserScore).where(client_types.eligible_score(UserScore))) == 0
    else:
        assert (result.inserted_scores, result.skipped_scores, result.errors) == (0, 1, [])
        assert await _stored_options(db_session) == []


@pytest.mark.parametrize("client,options,expected", [
    ("bmz_beatoraja", None, True),
    ("bmz_beatoraja", {}, True),
    ("bmz_lr2oraja", {"source_kinds": ["Local"], "imported_play_count": 0, "imported_lr2": False}, True),
    ("bmz_beatoraja", {"source_kinds": ["Local"]}, True),
    *[("bmz_lr2oraja_dx", options, False) for options in MIXED],
    ("bmz_beatoraja", {"source_kinds": ["Lr2"]}, False),
    ("bmz_beatoraja", {"history_only": True}, False),
    ("lr2", None, True),
    ("beatoraja", {"source_kinds": ["Local", "Lr2"], "imported_play_count": 2}, True),
])
@pytest.mark.asyncio
async def test_eligibility_python_and_sql_agree_without_a_marker(client, options, expected):
    assert client_types.is_eligible_score(client, options) is expected
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.connect() as connection:
        row = sa.select(
            sa.literal(client).label("client_type"), sa.literal(options, type_=sa.JSON).label("options"),
        ).subquery()
        found = await connection.scalar(sa.select(sa.func.count()).select_from(row).where(client_types.eligible_score(row.c)))
    await engine.dispose()
    assert bool(found) is expected


@pytest.mark.asyncio
async def test_rows_without_play_state_compare_with_the_earlier_stored_row(db_session, monkeypatch):
    """With no embedded baseline, SQL and Python fall back to the same rule's history."""
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    await _analysis_tables(db_session)
    for day, score in [(20, 100), (21, 110)]:
        db_session.add(UserScore(
            id=uuid.uuid4(), user_id=user.id, client_type="bmz_beatoraja", fumen_sha256=SHA, clear_type=5,
            exscore=score, play_count=day - 19, options=None,
            recorded_at=datetime(2026, 11, day, tzinfo=UTC), synced_at=datetime(2026, 11, 24, tzinfo=UTC),
        ))
    await db_session.flush()
    await _sqlite_dates(db_session, monkeypatch)
    from app.routers import analysis
    subq = analysis._build_activity_subquery(user, "bmz")
    row = (await db_session.execute(sa.select(subq).where(subq.c.day == date(2026, 11, 21)))).one()
    assert row.prev_ex == 100
    updates = await _score_updates(user, db_session)
    assert [(u["prev_exscore"], u["new_exscore"]) for u in updates["exscore_updates"]] == [(100, 110)]


@pytest.mark.parametrize("client,options,expected", [
    ("bmz_beatoraja", None, False),
    ("bmz_beatoraja", {"source_kinds": ["Local"]}, False),
    ("bmz_beatoraja", {"bmz_baseline": None}, False),
    ("bmz_beatoraja", {"bmz_event_order": 0, "bmz_baseline": None}, True),
    ("bmz_lr2oraja", {"bmz_baseline": {"clear_type": 0}}, True),
    ("lr2", {"bmz_event_order": 2}, False),
])
@pytest.mark.asyncio
async def test_play_state_detection_python_and_sql_agree(client, options, expected):
    """Only recorded play-state metadata makes an embedded baseline authoritative."""
    from app.utils.bmz_events import bmz_play_state_sql, has_bmz_play_state
    assert has_bmz_play_state(client, options) is expected
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.connect() as connection:
        row = sa.select(
            sa.literal(client).label("client_type"), sa.literal(options, type_=sa.JSON).label("options"),
        ).subquery()
        found = await connection.scalar(sa.select(sa.func.count()).select_from(row).where(bmz_play_state_sql(row.c.client_type, row.c.options)))
    await engine.dispose()
    assert bool(found) is expected


@pytest.mark.parametrize("row_options", [{"options": None}, {"options": {}}, {}])
def test_rating_history_expansion_accepts_absent_metadata(row_options):
    from app.utils.bmz_events import expand_bmz_history_rows
    row = {"client_type": "bmz_beatoraja", "exscore": 100, "effective_ts": datetime(2026, 11, 20, tzinfo=UTC), **row_options}
    assert expand_bmz_history_rows([row]) == [row]


def _bare_item(options, **values):
    """Build a BMZ play carrying no play-state metadata."""
    base = dict(
        client_type="bmz_beatoraja", fumen_sha256=SHA, scorehash="bare", clear_type=5, exscore=100, play_count=1,
        options=options, recorded_at=datetime(2026, 11, 20, tzinfo=UTC),
    )
    return ScoreSyncItem(**{**base, **values})


@pytest.mark.parametrize("options", [None, {}])
@pytest.mark.asyncio
async def test_replaying_a_play_without_metadata_is_idempotent(db_session, options):
    user = SimpleNamespace(id=uuid.uuid4())
    for inserted in (1, 0, 0):
        result = await _sync_bmz(SyncRequest(scores=[_bare_item(options)]), user, db_session)
        assert result.errors == []
        assert (result.inserted_scores, result.metadata_updated, result.skipped_scores, result.has_event_metadata_changes) == (inserted, 0, 1 - inserted, False)
        assert await _stored_options(db_session) == [options]


@pytest.mark.asyncio
async def test_play_without_metadata_refreshes_and_credits_no_goal(db_session):
    """A later better value is stored; goals still need actual play evidence."""
    from tests.test_sync_goal_achievement import _add_goal, _goal_status
    user = SimpleNamespace(id=uuid.uuid4())
    goal = await _add_goal(db_session, user_id=user.id, client_type="bmz_beatoraja", fumen_sha256=SHA, target_clear_type=6)
    await _sync_bmz(SyncRequest(scores=[_bare_item(None)]), user, db_session)
    better = _bare_item(None, clear_type=6, exscore=120, recorded_at=datetime(2026, 11, 20, 1, tzinfo=UTC))
    result = await _sync_bmz(SyncRequest(scores=[better]), user, db_session)
    assert (result.metadata_updated, result.errors) == (1, [])
    row = (await db_session.execute(sa.select(UserScore))).scalar_one()
    await db_session.refresh(row)
    assert (row.clear_type, row.exscore, row.options) == (6, 120, None)
    assert await _goal_status(db_session, goal) == "active"
    replay = await _sync_bmz(SyncRequest(scores=[better]), user, db_session)
    assert (replay.metadata_updated, replay.skipped_scores, replay.errors) == (0, 1, [])


@pytest.mark.parametrize("options", [None, {}])
def test_weekly_record_accepts_absent_metadata(options):
    from app.services.weekly_records import evaluate_user_records
    from tests.test_bmz_parity import _weekly_row
    rows = [_weekly_row(day, options, clear=5, exscore=score, rate=score / 2) for day, score in [(10, 100), (21, 120)]]
    record = evaluate_user_records({"u": rows}, datetime(2026, 11, 16, tzinfo=UTC), datetime(2026, 11, 23, tzinfo=UTC))["u"]
    assert (record.baseline.exscore, record.improvement.exscore_delta) == (100, 20)

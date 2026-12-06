"""BMZ lanes need real native play; accepted bests stay separate from native events.

The client excludes imported records before accumulation. In these scenarios,
baselines and states that no stored row explains stand for earlier local state or
a source-proven native aggregate. They exercise generic server separation of state
from events. Only rows whose provenance declares imports model them.
"""
import uuid
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from app.models.fumen import Fumen
from app.models.score import UserScore
from app.routers.sync import ScoreSyncItem, SyncRequest
from app.services import ranking_dashboard, rating_derived_data
from app.services.weekly_records import evaluate_user_records
from app.utils.client_types import eligible_score
from tests.test_bmz_import_events import _analysis_tables, _sync_bmz
from tests.test_sync_goal_achievement import (  # noqa: F401
    _add_goal,
    _goal_status,
)
from tests.test_sync_goal_achievement import (
    db_session as db_session,
)

SHA = "a" * 64
ACCEPTED_BEST = {"clear_type": 5, "exscore": 150, "notes": 100, "min_bp": 5, "max_combo": 90, "play_count": 1, "clear_count": 1}
FAILED_PLAY = {"clear_type": 1, "exscore": 50, "notes": 100, "min_bp": 40, "max_combo": 10}


def _options(baseline, native, event_state=None, order=4):
    """Build play-state options as emitted by the BMZ client."""
    options = {
        "bmz_import_only": False, "bmz_event_order": order,
        "bmz_baseline": baseline, "bmz_native_best": native, "source_kinds": ["Local"], "source_kind": "Lr2",
    }
    if event_state is not None:
        options["bmz_event_state"] = event_state
    return options


def _stored(user_id, day, options, *, clear=5, exscore=150, client="bmz_beatoraja", **extra):
    """Build one stored score row; columns hold the accepted cumulative best."""
    values = dict(
        id=uuid.uuid4(), user_id=user_id, client_type=client, fumen_sha256=SHA, clear_type=clear,
        exscore=exscore, rate=exscore / 2, rank="A", min_bp=5, max_combo=90, play_count=2, clear_count=1,
        options=options, recorded_at=datetime(2026, 11, day, tzinfo=UTC), synced_at=datetime(2026, 11, 24, tzinfo=UTC),
    )
    values.update(extra)
    return UserScore(**values)


async def _sqlite_dates(db, monkeypatch):
    """Adapt PostgreSQL UTC date projection to SQLite."""
    from app.routers import analysis
    await db.run_sync(lambda session: session.connection().connection.dbapi_connection.create_function("timezone", 2, lambda _tz, value: value))
    monkeypatch.setattr(analysis, "cast", lambda expression, _type: sa.func.date(expression, type_=sa.Date()))


def _at(day, hour=0):
    return int(datetime(2026, 11, day, hour, tzinfo=UTC).timestamp())


HARD_STATE = {"clear_type": 5, "exscore": 150, "notes": 100, "min_bp": 5, "max_combo": 90, "play_count": 2, "clear_count": 1}
EX_STATE = {**HARD_STATE, "clear_type": 6, "exscore": 170, "play_count": 3}


def _play_item(transitions=(), *, native=FAILED_PLAY, baseline=None, scorehash="play", recorded_day=21):
    """Build the client payload for one failed play and the native states learned after it."""
    played = {**native, "play_count": 1, "clear_count": 0}
    final = {key: value for key, value in (transitions[-1] if transitions else played).items() if key != "at"}
    return ScoreSyncItem(
        client_type="bmz_beatoraja", fumen_sha256=SHA, scorehash=scorehash, clear_type=final["clear_type"],
        exscore=final["exscore"], notes=100, min_bp=final["min_bp"], max_combo=final["max_combo"],
        play_count=final["play_count"], clear_count=final.get("clear_count", 0),
        options={**_options(baseline, native, played if transitions else None), "bmz_revision": [1 + len(transitions), 1 + len(transitions)], **({"bmz_state_history": list(transitions)} if transitions else {})},
        recorded_at=datetime(2026, 11, recorded_day, tzinfo=UTC),
    )


async def _day_counts(user, day):
    """Return (updates, new plays) exactly as the activity endpoints count them."""
    from app.routers import analysis
    subq = analysis._build_activity_subquery(user, "bmz")
    return (
        sa.select(sa.func.count()).where(subq.c.day == day, analysis._improvement_filter(subq), subq.c.rn_in_day == 1),
        sa.select(sa.func.count()).where(subq.c.day == day, subq.c.rn == 1),
    )


async def _score_updates(user, db):
    from app.routers.analysis import get_score_updates
    return await get_score_updates(client_type="bmz", date=None, limit=50, user_id=None, current_user=user, db=db)


@pytest.mark.parametrize("options", [
    {"bmz_import_only": True, "bmz_event_order": 2},
    {"source_kinds": ["Lr2"]},
    {"imported_lr2": True},
])
@pytest.mark.asyncio
async def test_incoming_import_only_rows_are_never_stored(db_session, options):
    """A lane known only through imports contributes no row, lamp or goal."""
    user = SimpleNamespace(id=uuid.uuid4())
    goal = await _add_goal(db_session, user_id=user.id, client_type="bmz_beatoraja", fumen_sha256=SHA, target_clear_type=5)
    item = ScoreSyncItem(client_type="bmz_beatoraja", fumen_sha256=SHA, scorehash="pure", clear_type=5, exscore=150, options=options, recorded_at=datetime(2026, 11, 20, tzinfo=UTC))
    result = await _sync_bmz(SyncRequest(scores=[item]), user, db_session)
    assert result.errors == []
    assert (result.inserted_scores, result.skipped_scores) == (0, 1)
    assert await db_session.scalar(sa.select(sa.func.count()).select_from(UserScore)) == 0
    assert await _goal_status(db_session, goal) == "active"


@pytest.mark.asyncio
async def test_stored_pure_import_cannot_block_or_absorb_a_native_row(db_session):
    """Excluded rows are neither improvement baselines nor same-day merge targets."""
    user = SimpleNamespace(id=uuid.uuid4())
    old = _stored(user.id, 20, {"bmz_import_only": True})
    db_session.add(old)
    await db_session.flush()
    item = ScoreSyncItem(client_type="bmz_beatoraja", fumen_sha256=SHA, scorehash="native", clear_type=1, exscore=50, play_count=1, options=_options(None, FAILED_PLAY), recorded_at=datetime(2026, 11, 20, 5, tzinfo=UTC))
    result = await _sync_bmz(SyncRequest(scores=[item]), user, db_session)
    assert result.errors == []
    assert result.inserted_scores == 1
    await db_session.refresh(old)
    assert (old.exscore, old.clear_type, old.options) == (150, 5, {"bmz_import_only": True})
    native = await db_session.scalar(sa.select(UserScore).where(UserScore.scorehash == "native"))
    assert (native.exscore, native.clear_type) == (50, 1)


@pytest.mark.asyncio
async def test_same_day_prefetch_never_offers_a_pure_import_as_merge_target(db_session, monkeypatch):
    """The production same-day lookup applies eligibility, not only its test double."""
    from app.routers import sync
    await db_session.run_sync(lambda session: session.connection().connection.dbapi_connection.create_function("timezone", 2, lambda _tz, value: value))
    monkeypatch.setattr(sync, "cast", lambda expression, _type: sa.func.date(expression))
    monkeypatch.setattr(sync, "literal", lambda value, _type: sa.literal(value.isoformat()))
    user_id = uuid.uuid4()
    db_session.add(_stored(user_id, 20, {"bmz_import_only": True}))
    await db_session.flush()
    assert await sync._fetch_same_day_rows(user_id, {SHA}, set(), {date(2026, 11, 20)}, db_session) == {}


@pytest.mark.parametrize("options", [
    {"bmz_import_only": True},
    {"source_kinds": ["Lr2"]},
    {"source_kinds": ["Lr2"], "history_only": True},
])
@pytest.mark.asyncio
async def test_stored_pure_import_is_absent_from_every_state_read(db_session, options):
    """Existing rows stay stored but contribute no best, lamp or baseline."""
    from fastapi import HTTPException

    from app.routers.analysis import get_grade_distribution
    from app.routers.scores import get_fumen_row_detail
    from app.routers.sync import _fetch_current_bests
    from app.services.fumen_user_scores import fetch_user_score_map
    from app.services.goal_evaluator import compute_chart_baseline
    from app.services.weekly_records import fetch_fumen_score_rows

    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    fumen_id = uuid.uuid4()
    await db_session.execute(sa.text("CREATE TABLE users (id CHAR(32) PRIMARY KEY, first_synced_at JSON)"))
    fumen = Fumen(fumen_id=fumen_id, sha256=SHA, md5="b" * 32, keymode=7, notes_total=100)
    db_session.add(fumen)
    db_session.add(_stored(user.id, 20, options, fumen_id=fumen_id))
    await db_session.flush()

    baseline = await compute_chart_baseline(db_session, user.id, "bmz_beatoraja", SHA, None)
    assert (baseline.clear_type, baseline.min_bp, baseline.rate) == (None, None, None)
    assert (await get_grade_distribution(client_type="bmz", user_id=None, current_user=user, db=db_session))["distribution"] == []
    assert await fetch_fumen_score_rows(db_session, SHA, None, None) == {}
    assert await fetch_user_score_map(db_session, user.id, [fumen]) == {}
    bests = await _fetch_current_bests(user.id, {SHA}, set(), set(), {"bmz_beatoraja"}, db_session)
    assert all(entry["clear_type"] is None and entry["exscore"] is None for entry in bests.values())
    try:
        details = await get_fumen_row_detail(fumen_id, user_id=None, as_of=None, current_user=user, db=db_session)
    except HTTPException as error:
        assert error.status_code == 404
    else:
        assert details.records == []
    assert await db_session.scalar(sa.select(sa.func.count()).select_from(UserScore)) == 1


@pytest.mark.parametrize("trailing", [False, True])
@pytest.mark.asyncio
async def test_inherited_accepted_best_is_state_but_not_a_native_event(db_session, monkeypatch, trailing):
    """Accepted Hard150 plus a Failed50 play, with that state known before or after it."""
    await _analysis_tables(db_session)
    await _sqlite_dates(db_session, monkeypatch)
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    if trailing:
        # The play came first; the stronger proven state reached its columns afterwards.
        options = _options(None, FAILED_PLAY, {**FAILED_PLAY, "play_count": 1, "clear_count": 0})
    else:
        options = _options(ACCEPTED_BEST, FAILED_PLAY)
    db_session.add(_stored(user.id, 21, options))
    await db_session.flush()

    result = await _score_updates(user, db_session)
    if trailing:
        assert [(row["new_clear_type"], row["is_new_play"]) for row in result["clear_type_updates"]] == [(1, True)]
        assert [row["new_exscore"] for row in result["exscore_updates"]] == [50]
    else:
        assert result["clear_type_updates"] == []
        assert result["exscore_updates"] == []
        assert result["min_bp_updates"] == []
        assert result["max_combo_updates"] == []
        assert [(row["prev_play_count"], row["is_new_play"]) for row in result["play_count_updates"]] == [(1, True)]
    state = result["play_count_updates"][0]["current_state"]
    assert (state["clear_type"], state["exscore"]) == (5, 150)

    updates, new_plays = await _day_counts(user, date(2026, 11, 21))
    assert (await db_session.scalar(updates), await db_session.scalar(new_plays)) == (0, 1)


@pytest.mark.asyncio
async def test_native_play_beating_the_accepted_best_is_a_real_update(db_session, monkeypatch):
    """The baseline carries an accepted best that no stored row holds."""
    await _analysis_tables(db_session)
    await _sqlite_dates(db_session, monkeypatch)
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    native = {"clear_type": 6, "exscore": 160, "notes": 100, "min_bp": 2, "max_combo": 95}
    db_session.add(_stored(user.id, 21, _options(ACCEPTED_BEST, native), clear=6, exscore=160, min_bp=2, max_combo=95))
    await db_session.flush()
    result = await _score_updates(user, db_session)
    assert [(row["prev_clear_type"], row["new_clear_type"], row["is_new_play"]) for row in result["clear_type_updates"]] == [(5, 6, True)]
    assert [(row["prev_exscore"], row["new_exscore"], row["prev_rate"]) for row in result["exscore_updates"]] == [(150, 160, 75.0)]
    assert [(row["prev_min_bp"], row["new_min_bp"]) for row in result["min_bp_updates"]] == [(5, 2)]
    updates, new_plays = await _day_counts(user, date(2026, 11, 21))
    assert (await db_session.scalar(updates), await db_session.scalar(new_plays)) == (0, 1)


@pytest.mark.asyncio
async def test_played_history_shows_the_state_at_play_time(db_session):
    """A state learned later never appears as the result of an earlier play."""
    from app.routers.scores import get_my_scores
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    db_session.add(_stored(user.id, 21, _options(None, FAILED_PLAY, {**FAILED_PLAY, "play_count": 1})))
    await db_session.flush()
    listed = await get_my_scores(client_type="bmz", limit=50, offset=0, current_user=user, db=db_session)
    assert [(row.clear_type, row.exscore, row.rate, row.play_count) for row in listed] == [(1, 50, 25.0, 1)]


@pytest.mark.parametrize("native_score,expected", [(50, 0), (160, 1)])
@pytest.mark.asyncio
async def test_rating_sweeps_use_embedded_baseline(monkeypatch, native_score, expected):
    """Only the part earned by the play counts, while rating includes the accepted best."""
    targets = [{"sha256": SHA, "md5": None, "title": "A", "artist": "B", "level": "1"}]
    native = {"clear_type": 5, "exscore": native_score, "notes": 100, "min_bp": 40, "max_combo": 10}
    rows = [{
        "fumen_sha256": SHA, "fumen_md5": None, "clear_type": 5, "exscore": max(150, native_score), "rate": 75.0,
        "rank": "A", "min_bp": 5, "client_type": "bmz_beatoraja", "options": _options(ACCEPTED_BEST, native),
        "effective_ts": datetime(2026, 11, 21, tzinfo=UTC),
    }]

    async def query(*args, **kwargs):
        return targets, rows

    monkeypatch.setattr(ranking_dashboard, "_fetch_table_score_rows", query)
    monkeypatch.setattr(ranking_dashboard, "_contribution_value", lambda score, level, *args: (float(score.exscore), level))
    cfg = SimpleNamespace(table_id=uuid.uuid4(), top_n=1)
    result = await ranking_dashboard._compute_rating_update_sweep(uuid.uuid4(), cfg, object(), "T", date(2026, 11, 21), date(2026, 11, 21))
    assert result["counts_by_date"] == {"2026-11-21": expected}
    checkpoints, daily, _ = await rating_derived_data._build_user_table_rating_derived_rows(uuid.uuid4(), cfg, object(), set())
    assert checkpoints[-1]["rating"] == max(150, native_score)
    assert sum(row["update_count"] for row in daily) == expected


def _weekly_row(day, options, clear=5, exscore=150, rate=75.0):
    return SimpleNamespace(
        id=uuid.uuid4(), client_type="bmz_beatoraja", clear_type=clear, exscore=exscore, rate=rate, rank="A",
        min_bp=5, max_combo=90, play_count=2, clear_count=1, judgments=None, options=options,
        recorded_at=datetime(2026, 11, day, tzinfo=UTC), synced_at=datetime(2026, 11, 24, tzinfo=UTC),
    )


@pytest.mark.parametrize("trailing", [False, True])
def test_weekly_record_compares_cumulative_state_at_week_boundaries(trailing):
    """The leaderboard shows all-time bests and the weekly comparison stops at the cutoff."""
    earlier = _weekly_row(10, _options(None, FAILED_PLAY, order=2), clear=1, exscore=50, rate=25.0)
    play = _options({**FAILED_PLAY, "play_count": 1} if trailing else ACCEPTED_BEST, FAILED_PLAY,
                    {**FAILED_PLAY, "play_count": 2} if trailing else None)
    records = evaluate_user_records({"u": [earlier, _weekly_row(21, play)]}, datetime(2026, 11, 16, tzinfo=UTC), datetime(2026, 11, 23, tzinfo=UTC))
    assert (records["u"].best_clear_type, records["u"].best_exscore) == (5, 150)
    assert records["u"].improved is (not trailing)
    assert (records["u"].weekly_best.clear_type, records["u"].weekly_best.exscore) == ((1, 50) if trailing else (5, 150))


def test_weekly_record_reports_a_real_native_gain_against_the_baseline():
    native = {"clear_type": 6, "exscore": 160, "notes": 100, "min_bp": 2}
    row = _weekly_row(21, _options(ACCEPTED_BEST, native), clear=6, exscore=160, rate=80.0)
    earlier = _weekly_row(10, None)
    record = evaluate_user_records({"u": [earlier, row]}, datetime(2026, 11, 16, tzinfo=UTC), datetime(2026, 11, 23, tzinfo=UTC))["u"]
    assert record.improved is True
    assert record.improvement.is_first_record is False
    assert record.improvement.clear_type_changed is True
    assert record.improvement.exscore_delta == 10
    assert (record.baseline.clear_type, record.baseline.exscore) == (5, 150)


@pytest.mark.asyncio
async def test_later_state_refreshes_the_same_play_without_new_events(db_session):
    """Successive later states raise one row; replays and stale payloads are inert."""
    user = SimpleNamespace(id=uuid.uuid4())
    hard = {**HARD_STATE, "at": _at(22)}
    ex = {**EX_STATE, "at": _at(23)}
    payloads = [_play_item(), _play_item([hard]), _play_item([hard, ex])]
    for index, item in enumerate(payloads):
        result = await _sync_bmz(SyncRequest(scores=[item]), user, db_session)
        assert result.errors == []
        assert result.inserted_scores == int(index == 0)
        assert result.has_event_metadata_changes is (index > 0)
    row = (await db_session.execute(sa.select(UserScore))).scalar_one()
    await db_session.refresh(row)
    assert (row.clear_type, row.exscore, row.play_count) == (6, 170, 3)
    assert row.recorded_at.replace(tzinfo=UTC) == datetime(2026, 11, 21, tzinfo=UTC)
    assert row.options["bmz_state_history"] == [hard, ex]
    synced_at = row.synced_at
    for stale in (payloads[2], payloads[0], payloads[1]):
        result = await _sync_bmz(SyncRequest(scores=[stale]), user, db_session)
        assert (result.inserted_scores, result.metadata_updated, result.has_event_metadata_changes) == (0, 0, False)
    await db_session.refresh(row)
    assert (row.exscore, row.synced_at, row.options["bmz_state_history"]) == (170, synced_at, [hard, ex])
    assert await db_session.scalar(sa.select(sa.func.count()).select_from(UserScore)) == 1


@pytest.mark.asyncio
async def test_refresh_never_weakens_stored_performance(db_session):
    """A rewritten source segment replaces evidence while stored bests only improve."""
    from app.utils.bmz_events import event_score
    user = SimpleNamespace(id=uuid.uuid4())
    await _sync_bmz(SyncRequest(scores=[_play_item([{**HARD_STATE, "at": _at(22)}])]), user, db_session)
    rewritten = _play_item()
    weaker = rewritten.model_copy(update={"options": {**rewritten.options, "bmz_revision": [3, 3]}})
    result = await _sync_bmz(SyncRequest(scores=[weaker]), user, db_session)
    assert result.errors == []
    row = (await db_session.execute(sa.select(UserScore))).scalar_one()
    await db_session.refresh(row)
    assert (row.clear_type, row.exscore) == (5, 150)
    assert (event_score(row).clear_type, event_score(row).exscore) == (1, 50)


@pytest.mark.asyncio
async def test_goal_waits_for_a_new_bmz_score_row(db_session):
    """Existing-row refreshes are not new saved attempts for goal evaluation."""
    user = SimpleNamespace(id=uuid.uuid4())
    await _sync_bmz(SyncRequest(scores=[_play_item()]), user, db_session)
    goal = await _add_goal(db_session, user_id=user.id, client_type="bmz_beatoraja", fumen_sha256=SHA, target_clear_type=5)
    await _sync_bmz(SyncRequest(scores=[_play_item([{**HARD_STATE, "at": _at(22)}])]), user, db_session)
    assert await _goal_status(db_session, goal) == "active"
    cleared = {"clear_type": 5, "exscore": 160, "notes": 100, "min_bp": 4, "max_combo": 95}
    extended = _play_item(native=cleared)
    extended = extended.model_copy(update={"play_count": 3, "options": {**extended.options, "bmz_revision": [3, 3]}, "recorded_at": datetime(2026, 11, 21, 5, tzinfo=UTC)})
    result = await _sync_bmz(SyncRequest(scores=[extended]), user, db_session)
    assert result.errors == []
    assert await _goal_status(db_session, goal) == "active"
    new_play = extended.model_copy(update={"scorehash": "next-play"})
    result = await _sync_bmz(SyncRequest(scores=[new_play]), user, db_session)
    assert result.errors == []
    assert await _goal_status(db_session, goal) == "achieved"


def _transition_row(user_id, fumen_id):
    """A play on day 21 whose lane learned Hard on day 23."""
    options = {
        **_options(None, FAILED_PLAY, {**FAILED_PLAY, "play_count": 1}),
        "bmz_state_history": [{**HARD_STATE, "at": _at(23)}],
    }
    return _stored(user_id, 21, options, fumen_id=fumen_id)


@pytest.mark.parametrize("as_of,clear_type", [(None, 5), (date(2026, 11, 22), 1), (date(2026, 11, 23), 5)])
@pytest.mark.asyncio
async def test_historical_views_use_the_state_known_on_that_date(db_session, as_of, clear_type):
    """Table lamps and expanded details are not raised before a state became known."""
    from app.models.difficulty_table import DifficultyTable
    from app.models.fumen import FumenTableEntry
    from app.routers.analysis import get_table_clear_distribution

    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    table_id, fumen_id = uuid.uuid4(), uuid.uuid4()
    await _untyped_table(db_session, DifficultyTable)
    await _untyped_table(db_session, FumenTableEntry)
    await db_session.execute(sa.insert(DifficultyTable.__table__).values(id=table_id, name="T", slug="t", level_order=["1"]))
    await db_session.execute(sa.insert(FumenTableEntry.__table__).values(table_id=table_id, fumen_id=fumen_id, level="1"))
    db_session.add(Fumen(fumen_id=fumen_id, sha256=SHA, md5="b" * 32, notes_total=100))
    db_session.add(_transition_row(user.id, fumen_id))
    await db_session.flush()
    result = await get_table_clear_distribution(table_id, client_type="bmz", user_id=None, as_of=as_of, current_user=user, db=db_session)
    assert [song["clear_type"] for song in result["songs"]] == [clear_type]


@pytest.mark.parametrize("end_day,expected", [(22, (1, 50)), (23, (5, 150))])
def test_state_before_a_cutoff(end_day, expected):
    from app.utils.bmz_events import state_before
    row = _transition_row(uuid.uuid4(), uuid.uuid4())
    view = state_before(row, datetime(2026, 11, end_day + 1, tzinfo=UTC))
    assert (view.clear_type, view.exscore) == expected


def _sweep_row(day, order, options, clear, exscore, sha=SHA):
    return {
        "fumen_sha256": sha, "fumen_md5": None, "clear_type": clear, "exscore": exscore, "rate": exscore / 2,
        "rank": "A", "min_bp": 5, "client_type": "bmz_beatoraja", "options": options,
        "effective_ts": datetime(2026, 11, day, tzinfo=UTC),
    }


@pytest.mark.asyncio
async def test_rating_history_applies_each_state_on_its_own_date(monkeypatch):
    """A state between plays raises rating on its date; a later row cannot block earlier ones."""
    other = "b" * 64
    targets = [{"sha256": key, "md5": None, "title": key[0], "artist": "B", "level": "1"} for key in (SHA, other)]
    first = {**_options(None, FAILED_PLAY, {**FAILED_PLAY}, order=2), "bmz_state_history": [{**HARD_STATE, "at": _at(23)}]}
    rows = [
        _sweep_row(21, 2, first, 5, 150),
        _sweep_row(22, 4, _options(None, FAILED_PLAY, order=4), 1, 50, sha=other),
        _sweep_row(25, 8, _options(HARD_STATE, FAILED_PLAY, order=8), 5, 150),
    ]

    async def fetch(*args, **kwargs):
        return targets, rows

    monkeypatch.setattr(ranking_dashboard, "_fetch_table_score_rows", fetch)
    monkeypatch.setattr(ranking_dashboard, "_contribution_value", lambda score, level, *args: (float(score.exscore), level))
    cfg = SimpleNamespace(table_id=uuid.uuid4(), top_n=2)
    checkpoints, daily, _ = await rating_derived_data._build_user_table_rating_derived_rows(uuid.uuid4(), cfg, object(), set())
    assert [(row["effective_date"].day, row["rating"]) for row in checkpoints] == [(21, 50), (22, 100), (23, 200)]
    assert [row["effective_date"].day for row in daily] == [21, 22]
    sweep = await ranking_dashboard._compute_rating_update_sweep(uuid.uuid4(), cfg, object(), "T", date(2026, 11, 21), date(2026, 11, 25))
    assert sweep["counts_by_date"] == {f"2026-11-{day}": int(day in (21, 22)) for day in range(21, 26)}
    _, until = await ranking_dashboard._query_table_score_history(uuid.uuid4(), cfg, object(), date(2026, 11, 22))
    assert max(row["exscore"] for row in until) == 50


@pytest.mark.asyncio
async def test_weekly_baseline_ignores_state_learned_during_the_week():
    """A state learned during the week is included at week end only."""
    earlier = _weekly_row(10, {**_options(None, FAILED_PLAY, {**FAILED_PLAY}, order=2), "bmz_state_history": [{**HARD_STATE, "at": _at(18)}]})
    native = {"clear_type": 5, "exscore": 150, "notes": 100, "min_bp": 5}
    play = _weekly_row(21, _options(HARD_STATE, native))
    record = evaluate_user_records({"u": [earlier, play]}, datetime(2026, 11, 16, tzinfo=UTC), datetime(2026, 11, 23, tzinfo=UTC))["u"]
    assert (record.baseline.exscore, record.improvement.exscore_delta) == (50, 100)
    assert record.improved is True


@pytest.mark.asyncio
async def test_embedded_references_make_old_materializations_stale(db_session):
    """A user holding only play rows still needs rating data built for this contract."""
    user_id = uuid.uuid4()
    assert not await rating_derived_data.has_bmz_scores(user_id, db_session)
    db_session.add(_stored(user_id, 21, _options(HARD_STATE, FAILED_PLAY)))
    await db_session.flush()
    assert await rating_derived_data.has_bmz_scores(user_id, db_session)


async def _untyped_table(db, model):
    """Create a SQLite stand-in for a model whose DDL is PostgreSQL-only."""
    columns = ", ".join(f'"{column.name}"' for column in model.__table__.columns)
    await db.execute(sa.text(f"CREATE TABLE {model.__tablename__} ({columns})"))


@pytest.mark.asyncio
async def test_table_clear_distribution_ignores_stored_pure_imports(db_session):
    """A table lamp cannot come from an excluded BMZ import."""
    from app.models.difficulty_table import DifficultyTable
    from app.models.fumen import FumenTableEntry
    from app.routers.analysis import get_table_clear_distribution

    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    table_id, fumen_id = uuid.uuid4(), uuid.uuid4()
    await _untyped_table(db_session, DifficultyTable)
    await _untyped_table(db_session, FumenTableEntry)
    await db_session.execute(sa.insert(DifficultyTable.__table__).values(id=table_id, name="T", slug="t", level_order=["1"]))
    await db_session.execute(sa.insert(FumenTableEntry.__table__).values(table_id=table_id, fumen_id=fumen_id, level="1"))
    db_session.add(Fumen(fumen_id=fumen_id, sha256=SHA, md5="b" * 32, notes_total=100))
    db_session.add(_stored(user.id, 20, {"bmz_import_only": True}, fumen_id=fumen_id))
    await db_session.flush()
    result = await get_table_clear_distribution(table_id, client_type="bmz", user_id=None, as_of=None, current_user=user, db=db_session)
    assert [song["clear_type"] for song in result["songs"]] == [0]


@pytest.mark.asyncio
async def test_sync_status_counts_only_eligible_scores(db_session):
    from app.routers.sync import get_sync_status
    user = SimpleNamespace(id=uuid.uuid4())
    db_session.add(_stored(user.id, 20, {"bmz_import_only": True}))
    db_session.add(_stored(user.id, 21, _options(None, FAILED_PLAY), scorehash="native"))
    await db_session.flush()
    assert (await get_sync_status(current_user=user, db=db_session))["total_scores"] == 1


@pytest.mark.asyncio
async def test_same_second_states_follow_source_order_across_charts(monkeypatch):
    """A100, B110 are played, then later states raise A and B: B's play led Top-1 at that time."""
    other = "b" * 64
    targets = [{"sha256": key, "md5": None, "title": key[0], "artist": "B", "level": "1"} for key in (SHA, other)]
    rows = []
    for order, key, played, learned, learned_order in [(2, SHA, 100, 120, 6), (4, other, 110, 130, 8)]:
        play = {"clear_type": 1, "exscore": played, "notes": 100, "min_bp": 5}
        options = {
            **_options(None, play, play, order=order),
            "bmz_state_history": [{**play, "exscore": learned, "at": _at(21), "order": learned_order}],
        }
        rows.append(_sweep_row(21, order, options, 1, learned, sha=key))

    async def fetch(*args, **kwargs):
        return targets, rows

    monkeypatch.setattr(ranking_dashboard, "_fetch_table_score_rows", fetch)
    monkeypatch.setattr(ranking_dashboard, "_contribution_value", lambda score, level, *args: (float(score.exscore), level))
    cfg = SimpleNamespace(table_id=uuid.uuid4(), top_n=1)
    _, expanded = await ranking_dashboard._query_table_score_history(uuid.uuid4(), cfg, object(), date(2026, 11, 21))
    assert [row["exscore"] for row in expanded] == [100, 110, 120, 130]
    sweep = await ranking_dashboard._compute_rating_update_sweep(uuid.uuid4(), cfg, object(), "T", date(2026, 11, 21), date(2026, 11, 21))
    assert sweep["counts_by_date"] == {"2026-11-21": 1}
    _, daily, _ = await rating_derived_data._build_user_table_rating_derived_rows(uuid.uuid4(), cfg, object(), set())
    assert [row["update_count"] for row in daily] == [1]


@pytest.mark.asyncio
async def test_backdated_record_splitting_a_group_corrects_the_first_play_evidence(db_session):
    """A lower per-row play count is not staleness when the source revision advanced."""
    from app.models.course import Course
    from app.routers.analysis import get_course_activity
    from app.routers.scores import get_my_scores
    from app.utils.bmz_events import state_before

    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    course_hash = "c" * 64
    db_session.add(Course(id=uuid.uuid4(), name="Split course", md5_list=["b" * 32], sha256_list=[course_hash], constraint=[], is_active=True, dan_title="T"))
    await db_session.flush()

    def play(scorehash, hour, clear, exscore, play_count, revision, baseline, history=()):
        native = {"clear_type": clear, "exscore": exscore, "notes": 200, "min_bp": 10}
        options = {**_options(baseline, native, order=hour), "bmz_revision": revision}
        final = history[-1] if history else {**native, "play_count": play_count}
        if history:
            options.update(bmz_event_state={**native, "play_count": play_count - 1}, bmz_state_history=list(history))
        return ScoreSyncItem(client_type="bmz_beatoraja", fumen_hash_others=course_hash, scorehash=scorehash, clear_type=final["clear_type"], exscore=final["exscore"], notes=200, play_count=play_count, options=options, recorded_at=datetime(2026, 11, 21, hour, tzinfo=UTC))

    imported = {"clear_type": 4, "exscore": 150, "notes": 200, "min_bp": 8, "play_count": 3}
    grouped = play("anchor-1", 3, 5, 200, 3, [3, 3], None)
    grouped = grouped.model_copy(update={"recorded_at": datetime(2026, 11, 21, 2, tzinfo=UTC)})
    assert (await _sync_bmz(SyncRequest(scores=[grouped]), user, db_session)).errors == []
    importing = {**imported, "play_count": 2, "at": int(datetime(2026, 11, 21, 2, tzinfo=UTC).timestamp()), "order": 8}
    split = [
        play("anchor-1", 1, 1, 100, 2, [4, 4], None, [importing]),
        play("anchor-2", 3, 5, 200, 4, [4, 4], {**imported, "play_count": 2}),
    ]
    result = await _sync_bmz(SyncRequest(scores=split), user, db_session)
    assert (result.errors, result.inserted_scores, result.has_event_metadata_changes) == ([], 1, True)

    history = await get_my_scores(client_type="bmz", limit=50, offset=0, current_user=user, db=db_session)
    assert sorted((row.recorded_at[11:13], row.clear_type, row.exscore) for row in history) == [("01", 1, 100), ("03", 5, 200)]
    activity = await get_course_activity(year=None, days=None, client_type=None, date=None, user_id=None, current_user=user, db=db_session)
    assert [(row["date"], row["clear_type"]) for row in activity] == [("2026-11-21", 5)]
    first = await db_session.scalar(sa.select(UserScore).where(UserScore.scorehash == "anchor-1"))
    await db_session.refresh(first)
    # Stored performance is never lowered, but dated views follow the evidence.
    assert (first.clear_type, first.exscore) == (5, 200)
    assert first.options["bmz_native_best"]["clear_type"] == 1
    dated = state_before(first, datetime(2026, 11, 22, tzinfo=UTC))
    assert (dated.clear_type, dated.exscore) == (4, 150)
    from app.utils.bmz_events import expand_bmz_history_rows
    expanded = expand_bmz_history_rows([{"client_type": first.client_type, "options": first.options, "clear_type": first.clear_type, "exscore": first.exscore, "min_bp": first.min_bp, "effective_ts": first.recorded_at.replace(tzinfo=UTC)}])
    assert [row["exscore"] for row in expanded] == [100, 150]

    stale = await _sync_bmz(SyncRequest(scores=[grouped]), user, db_session)
    assert (stale.metadata_updated, stale.inserted_scores) == (0, 0)
    replay = await _sync_bmz(SyncRequest(scores=split), user, db_session)
    assert (replay.metadata_updated, replay.inserted_scores, replay.has_event_metadata_changes) == (0, 0, False)


@pytest.mark.asyncio
async def test_revision_only_change_does_not_invalidate_derived_data(db_session):
    user = SimpleNamespace(id=uuid.uuid4())
    item = _play_item()
    await _sync_bmz(SyncRequest(scores=[item]), user, db_session)
    row = (await db_session.execute(sa.select(UserScore))).scalar_one()
    await db_session.refresh(row)
    synced_at = row.synced_at
    newer = item.model_copy(update={"options": {**item.options, "bmz_revision": [9, 1]}})
    result = await _sync_bmz(SyncRequest(scores=[newer]), user, db_session)
    assert result.has_event_metadata_changes is False
    await db_session.refresh(row)
    assert (row.synced_at, row.options["bmz_revision"]) == (synced_at, [9, 1])


@pytest.mark.asyncio
async def test_clear_only_play_with_unknown_lamp_is_stored_without_inventing_one(db_session):
    """A mixed source bucket proves a play only; it must count without any lamp."""
    await _analysis_tables(db_session)
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    goal = await _add_goal(db_session, user_id=user.id, client_type="bmz_beatoraja", fumen_sha256=SHA, target_clear_type=1)
    item = ScoreSyncItem(
        client_type="bmz_beatoraja", fumen_sha256=SHA, scorehash="clear-only", clear_type=None, play_count=1, clear_count=0,
        options={**_options(None, None), "bmz_revision": [0, 1]}, recorded_at=datetime(2026, 11, 20, tzinfo=UTC),
    )
    for expected_inserted in (1, 0):
        result = await _sync_bmz(SyncRequest(scores=[item]), user, db_session)
        assert (result.inserted_scores, result.errors) == (expected_inserted, [])
    row = (await db_session.execute(sa.select(UserScore).where(eligible_score(UserScore)))).scalar_one()
    assert (row.clear_type, row.exscore, row.play_count) == (None, None, 1)
    assert await _goal_status(db_session, goal) == "active"

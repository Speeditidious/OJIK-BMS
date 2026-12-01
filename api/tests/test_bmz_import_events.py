"""Server separation of silent BMZ state from native play events.

Import rows are identified by their recorded provenance. Embedded baselines and
states stand for earlier local state or a source-proven native aggregate.
"""
from datetime import UTC, date, datetime
from types import SimpleNamespace
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from app.models.score import UserScore
from app.utils import client_types
from app.services import ranking_dashboard, rating_derived_data
from tests.test_sync_goal_achievement import db_session


CASES = [
    ("bmz_beatoraja", {"source_kinds": ["Lr2"]}, True),
    ("bmz_lr2oraja", {"source_kinds": ["Beatoraja", "Lr2"]}, True),
    ("bmz_lr2oraja_dx", {"source_kind": "Beatoraja"}, True),
    ("bmz_beatoraja", {"imported_lr2": True}, True),
    ("bmz_beatoraja", {"source_kinds": ["Local"], "source_kind": "Lr2", "imported_lr2": True}, False),
    ("bmz_beatoraja", {"source_kinds": ["Local", "Lr2"]}, False),
    ("bmz_beatoraja", {"bmz_import_only": True, "source_kinds": ["Local"]}, True),
    ("bmz_beatoraja", {"bmz_import_only": False, "source_kinds": ["Lr2"]}, False),
    ("bmz_beatoraja", {"source_kinds": [], "source_kind": "Lr2"}, True),
    ("bmz_beatoraja", {"imported_play_count": 100}, False),
    ("bmz_beatoraja", None, False),
    ("lr2", {"bmz_import_only": True, "source_kind": "Lr2"}, False),
    ("beatoraja", {"source_kinds": ["Lr2"]}, False),
]


@pytest.mark.parametrize("client_type,options,expected", CASES)
@pytest.mark.asyncio
async def test_import_origin_python_and_sql_agree(client_type, options, expected):
    """The same stored provenance must yield the same event policy in both paths."""
    assert client_types.is_bmz_imported_event(client_type, options) is expected
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.connect() as connection:
        row = sa.select(
            sa.literal(client_type).label("client_type"),
            sa.literal(options, type_=sa.JSON).label("options"),
        ).subquery()
        result = await connection.scalar(sa.select(client_types.bmz_imported_event_sql(row.c.client_type, row.c.options)))
        assert result is expected
    await engine.dispose()


def _row(day, exscore, imported, hour=9):
    return {
        "fumen_sha256": "a" * 64, "fumen_md5": None, "clear_type": 5,
        "exscore": exscore, "rate": 85.0, "rank": "AA", "min_bp": 10,
        "client_type": "bmz_beatoraja", "options": {"bmz_import_only": imported},
        "effective_ts": datetime(2026, 11, day, hour, tzinfo=UTC),
    }


@pytest.mark.asyncio
async def test_rating_imports_advance_best_without_native_update_events(monkeypatch):
    """A later native tie must use imported state as its comparison baseline."""
    targets = [{"sha256": "a" * 64, "md5": None, "title": "A", "artist": "B", "level": "1"}]
    rows = [_row(20, 100, True), _row(21, 100, False), _row(22, 110, False)]
    async def query(*args, **kwargs):
        return targets, rows
    monkeypatch.setattr(ranking_dashboard, "_query_table_score_history", query)
    monkeypatch.setattr(rating_derived_data, "_query_table_score_history", query)
    monkeypatch.setattr(ranking_dashboard, "_contribution_value", lambda score, level, *args: (float(score.exscore), level))
    cfg = SimpleNamespace(table_id=uuid.uuid4(), top_n=1)
    result = await ranking_dashboard._compute_rating_update_sweep(
        uuid.uuid4(), cfg, object(), "T", date(2026, 11, 20), date(2026, 11, 22), include_updated_keys=True,
    )
    assert result["counts_by_date"] == {"2026-11-20": 0, "2026-11-21": 0, "2026-11-22": 1}
    checkpoints, daily, _ = await rating_derived_data._build_user_table_rating_derived_rows(uuid.uuid4(), cfg, object(), set())
    assert checkpoints[0]["rating"] == 100
    assert [(row["effective_date"], row["update_count"]) for row in daily] == [(date(2026, 11, 22), 1)]


@pytest.mark.asyncio
async def test_same_day_import_then_native_tie_has_no_rating_event(monkeypatch):
    """Imported increases cannot be credited to an unchanged Local snapshot."""
    targets = [{"sha256": "a" * 64, "md5": None, "title": "A", "artist": "B", "level": "1"}]
    rows = [_row(20, 100, False), _row(21, 110, True), _row(21, 110, False, hour=10)]
    async def query(*args, **kwargs):
        return targets, rows
    monkeypatch.setattr(ranking_dashboard, "_query_table_score_history", query)
    monkeypatch.setattr(rating_derived_data, "_query_table_score_history", query)
    monkeypatch.setattr(ranking_dashboard, "_contribution_value", lambda score, level, *args: (float(score.exscore), level))
    cfg = SimpleNamespace(table_id=uuid.uuid4(), top_n=1)
    result = await ranking_dashboard._compute_rating_update_sweep(uuid.uuid4(), cfg, object(), "T", date(2026, 11, 21), date(2026, 11, 21))
    assert result["counts_by_date"] == {"2026-11-21": 0}
    checkpoints, daily, _ = await rating_derived_data._build_user_table_rating_derived_rows(uuid.uuid4(), cfg, object(), set())
    assert checkpoints[-1]["rating"] == 110
    assert [row["effective_date"] for row in daily] == [date(2026, 11, 20)]


@pytest.mark.asyncio
async def test_score_history_hides_imports_but_best_details_keep_rule_state(db_session):
    """Original LR2 rows survive while an import-only BMZ lane is absent everywhere."""
    from app.models.fumen import Fumen
    from app.routers.scores import get_fumen_row_detail, get_my_scores, get_scores_for_fumen
    user_id, fumen_id = uuid.uuid4(), uuid.uuid4()
    user = SimpleNamespace(id=user_id, first_synced_at={})
    await db_session.execute(sa.text("CREATE TABLE users (id CHAR(32) PRIMARY KEY, first_synced_at JSON)"))
    db_session.add(Fumen(fumen_id=fumen_id, sha256="a" * 64, md5="b" * 32, keymode=5, notes_total=100))
    for client, options in [("lr2", None), ("bmz_beatoraja", {"source_kinds": ["Lr2"]}), ("bmz_lr2oraja", {"source_kinds": ["Local"]})]:
        db_session.add(UserScore(id=uuid.uuid4(), user_id=user_id, fumen_id=fumen_id, fumen_sha256="a" * 64, fumen_md5="b" * 32, client_type=client, clear_type=5, exscore=100, recorded_at=datetime(2026, 11, 20, tzinfo=UTC), synced_at=datetime(2026, 11, 24, tzinfo=UTC), options=options))
    await db_session.flush()
    listed = await get_my_scores(client_type=None, limit=50, offset=0, current_user=user, db=db_session)
    assert {row.client_type for row in listed} == {"lr2", "bmz_lr2oraja"}
    history = await get_scores_for_fumen(str(fumen_id), user_id=None, current_user=user, db=db_session)
    assert {row.client_type for row in history} == {"lr2", "bmz_lr2oraja"}
    details = await get_fumen_row_detail(fumen_id, user_id=None, as_of=None, current_user=user, db=db_session)
    assert {row.client_type for row in details.records} == {"lr2", "bmz_lr2oraja"}


@pytest.mark.asyncio
async def test_old_derived_import_counts_are_not_fresh(db_session, monkeypatch):
    """Old materializations must not leak imported update events after deployment."""
    user_id, table_id = uuid.uuid4(), uuid.uuid4()
    for ddl in [
        "CREATE TABLE user_rankings (user_id CHAR(32), table_id CHAR(32), calculated_at DATETIME)",
        "CREATE TABLE user_table_rating_checkpoints (user_id CHAR(32), table_id CHAR(32), effective_date DATE)",
        "CREATE TABLE user_rating_derived_state (user_id CHAR(32), table_id CHAR(32), schema_version INTEGER, config_fingerprint TEXT, last_rebuilt_effective_date DATE, rebuilt_at DATETIME, source_version INTEGER, rating_content_revision INTEGER)",
    ]:
        await db_session.execute(sa.text(ddl))
    db_session.add(UserScore(id=uuid.uuid4(), user_id=user_id, client_type="bmz_beatoraja", options={"source_kinds": ["Lr2"]}, synced_at=datetime(2026, 11, 20, tzinfo=UTC)))
    await db_session.flush()
    await db_session.execute(sa.text("INSERT INTO user_rankings VALUES (:user, :table, '2026-11-24')"), {"user": user_id.hex, "table": table_id.hex})
    await db_session.execute(sa.text("INSERT INTO user_table_rating_checkpoints VALUES (:user, :table, '2026-11-20')"), {"user": user_id.hex, "table": table_id.hex})
    assert not await rating_derived_data.has_fresh_user_rating_derived_data(user_id, [table_id], db_session)
    assert not await rating_derived_data.has_fresh_user_table_rating_derived_data(user_id, table_id, db_session)


async def _analysis_tables(db_session):
    await db_session.execute(sa.text("CREATE TABLE user_favorite_difficulty_tables (user_id CHAR(32), table_id CHAR(32), display_order INTEGER)"))


@pytest.mark.asyncio
async def test_score_updates_compare_native_candidate_against_accepted_baseline(db_session):
    """The first stored improvement starts from its accepted baseline, not NO PLAY."""
    from app.routers.analysis import get_score_updates
    await _analysis_tables(db_session)
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    state = {"clear_type": 5, "min_bp": 10, "max_combo": 50, "notes": 100}
    options = {
        "bmz_import_only": False, "bmz_baseline": {**state, "exscore": 100},
        "bmz_event_state": {**state, "exscore": 110},
    }
    # Columns hold a later accepted 120; events stop at the play's 110.
    db_session.add(UserScore(
        id=uuid.uuid4(), user_id=user.id, client_type="bmz_beatoraja", fumen_sha256="a" * 64,
        clear_type=5, exscore=120, min_bp=10, max_combo=50, options=options,
        recorded_at=datetime(2026, 11, 21, tzinfo=UTC), synced_at=datetime(2026, 11, 24, tzinfo=UTC),
    ))
    await db_session.flush()
    result = await get_score_updates(client_type="bmz", date=None, limit=50, user_id=None, current_user=user, db=db_session)
    assert result["clear_type_updates"] == []
    assert len(result["exscore_updates"]) == 1
    update = result["exscore_updates"][0]
    assert (update["prev_exscore"], update["new_exscore"], update["is_new_play"]) == (100, 110, True)
    assert update["current_state"]["exscore"] == 120


@pytest.mark.asyncio
async def test_import_only_day_has_no_activity_or_day_summary_events(db_session, monkeypatch):
    """Day summaries and calendar counters agree with the filtered event list."""
    from app.routers import analysis
    await _analysis_tables(db_session)
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    db_session.add(UserScore(id=uuid.uuid4(), user_id=user.id, client_type="bmz_beatoraja", fumen_sha256="a" * 64, clear_type=5, exscore=100, options={"source_kinds": ["Lr2"]}, recorded_at=datetime(2026, 11, 20, tzinfo=UTC), synced_at=datetime(2026, 11, 24, tzinfo=UTC)))
    await db_session.flush()
    # Adapt PostgreSQL date projection to SQLite while keeping the actual event queries.
    await db_session.run_sync(lambda session: session.connection().connection.dbapi_connection.create_function("timezone", 2, lambda _tz, value: value))
    monkeypatch.setattr(analysis, "cast", lambda expression, _type: sa.func.date(expression, type_=sa.Date()))
    def no_ranking():
        raise RuntimeError("Ranking unavailable in isolated test")
    async def day_stats(*_args):
        return {"has_rows": False, "playcount": 0, "playtime": 0, "notes_hit": 0, "playcount_uncertain": False, "playtime_uncertain": False, "notes_hit_uncertain": False}
    async def no_plays(*_args):
        return {}
    monkeypatch.setattr(analysis, "get_ranking_config", no_ranking)
    monkeypatch.setattr(analysis, "_get_day_stats", day_stats)
    monkeypatch.setattr(analysis, "_get_daily_plays", no_plays)
    result = await analysis.get_recent_updates(limit=20, client_type="bmz", date="2026-11-20", table_slug=None, user_id=None, current_user=user, db=db_session)
    assert result["updates"] == []
    assert result["day_summary"]["new_plays"] == 0
    assert result["day_summary"]["total_updates"] == 0
    heatmap = await analysis.get_activity_heatmap(year=2026, client_type="bmz", user_id=None, current_user=user, db=db_session)
    assert heatmap["data"] == []


async def _sync_bmz(payload, user, db_session, queue_calls=None):
    """Run real score ingestion in SQLite, adapting PostgreSQL-only bookkeeping."""
    import asyncio

    from unittest.mock import MagicMock, patch
    from app.routers import sync
    execute = db_session.execute
    async def execute_without_first_sync_metadata(statement, *args, **kwargs):
        if str(statement).lstrip().startswith("UPDATE users"):
            return SimpleNamespace(rowcount=0)
        return await execute(statement, *args, **kwargs)
    async def same_day_rows(user_id, sha256s, md5s, dates, db):
        rows = (await db.execute(sa.select(UserScore).where(UserScore.user_id == user_id).order_by(UserScore.recorded_at))).scalars().all()
        return {(row.fumen_sha256 or row.fumen_md5, row.client_type, row.recorded_at.date()): row for row in rows if row.recorded_at and row.recorded_at.date() in dates and client_types.is_eligible_score(row.client_type, row.options)}
    with patch.object(db_session, "execute", execute_without_first_sync_metadata), patch.object(sync, "_fetch_same_day_rows", same_day_rows), patch("app.tasks.ranking_calculator.recalculate_user_rankings.delay", MagicMock()) as queued:
        result = await sync.sync_data(payload, debug=False, current_user=user, db=db_session)
        # Dispatch now runs off-loop; observe its completion before counting
        # calls and before the broker mock leaves scope.
        if sync._READ_WAKEUP_TASKS:
            await asyncio.gather(*list(sync._READ_WAKEUP_TASKS))
        if queue_calls is not None:
            queue_calls.append(queued.call_count)
        return result


@pytest.mark.parametrize("separate_requests", [False, True])
@pytest.mark.parametrize("same_timestamp", [False, True])
@pytest.mark.asyncio
async def test_ingestion_keeps_import_to_native_transition_as_comparison_baseline(db_session, separate_requests, same_timestamp):
    """Same-day native ties cannot inherit an import gain after a merge."""
    from app.routers.sync import ScoreSyncItem, SyncRequest
    from app.routers.analysis import get_score_updates
    await _analysis_tables(db_session)
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    items = [ScoreSyncItem(
        client_type="bmz_beatoraja", fumen_sha256="a" * 64, scorehash=f"segment-{index}",
        clear_type=5, exscore=exscore, play_count=index + 1,
        options={"bmz_import_only": imported, "bmz_event_order": index + 1, "bmz_baseline": None if index == 0 else {"clear_type": 5, "exscore": 110, "play_count": 2}}, recorded_at=datetime(2026, 11, day, 9 if same_timestamp else hour, tzinfo=UTC),
    ) for index, (day, hour, exscore, imported) in enumerate([(20, 9, 100, False), (21, 9, 110, True), (21, 10, 110, False)])]
    if separate_requests:
        for item in items:
            result = await _sync_bmz(SyncRequest(scores=[item]), user, db_session)
            assert result.errors == []
    else:
        result = await _sync_bmz(SyncRequest(scores=items), user, db_session)
        assert result.errors == []
    stored = (await db_session.execute(sa.select(UserScore).order_by(UserScore.recorded_at))).scalars().all()
    assert [row.options["bmz_import_only"] for row in stored] == [False, False]
    result = await get_score_updates(client_type="bmz", date=None, limit=50, user_id=None, current_user=user, db=db_session)
    assert result["exscore_updates"] == []
    assert result["clear_type_updates"] == []
    assert result["play_count_updates"][0]["prev_play_count"] == 2
    repeated = await _sync_bmz(SyncRequest(scores=items), user, db_session)
    assert repeated.errors == []
    assert await db_session.scalar(sa.select(sa.func.count()).select_from(UserScore)) == 2


@pytest.mark.parametrize("native_evidence,expected", [
    ({"clear_type": 1, "exscore": 110, "notes": 100, "min_bp": 10}, "active"),
    ({"clear_type": 5, "exscore": 110, "notes": 100, "min_bp": 10}, "achieved"),
    (None, "active"),
])
@pytest.mark.asyncio
async def test_native_goal_uses_actual_segment_values_not_imported_lamp(db_session, native_evidence, expected):
    """Improving native EX alone cannot claim an inherited imported Hard clear."""
    from app.routers.sync import ScoreSyncItem, SyncRequest
    from tests.test_sync_goal_achievement import _add_goal, _goal_status
    user = SimpleNamespace(id=uuid.uuid4())
    goal = await _add_goal(db_session, user_id=user.id, client_type="bmz_beatoraja", fumen_sha256="a" * 64, target_clear_type=5)
    imported = ScoreSyncItem(client_type="bmz_beatoraja", fumen_sha256="a" * 64, clear_type=5, exscore=100, play_count=1, options={"bmz_import_only": True}, recorded_at=datetime(2026, 11, 20, tzinfo=UTC))
    options = {"bmz_import_only": False}
    if native_evidence is not None:
        options["bmz_native_best"] = native_evidence
    native = imported.model_copy(update={"scorehash": "play", "exscore": 110, "play_count": 2, "options": options, "recorded_at": datetime(2026, 11, 21, tzinfo=UTC)})
    result = await _sync_bmz(SyncRequest(scores=[imported, native]), user, db_session)
    assert result.errors == []
    assert await _goal_status(db_session, goal) == expected


@pytest.mark.parametrize("tie_boundary", [False, True])
@pytest.mark.asyncio
async def test_import_only_top_n_entry_cannot_credit_earlier_native_gain(monkeypatch, tie_boundary):
    """Only a native event that actually contributes to Top-N can earn an update."""
    targets = [
        {"sha256": "a" * 64, "md5": None, "title": "Alpha", "artist": "B", "level": "1"},
        {"sha256": "b" * 64, "md5": None, "title": "Beta", "artist": "B", "level": "1"},
    ]
    other = {**_row(20, 115, False), "fumen_sha256": "b" * 64}
    rows = [_row(20, 100, False), other, _row(21, 115 if tie_boundary else 110, False), _row(21, 120, True, hour=10)]
    async def query(*args, **kwargs):
        return targets, rows
    monkeypatch.setattr(ranking_dashboard, "_query_table_score_history", query)
    monkeypatch.setattr(rating_derived_data, "_query_table_score_history", query)
    monkeypatch.setattr(ranking_dashboard, "_contribution_value", lambda score, level, *args: (float(score.exscore), level))
    cfg = SimpleNamespace(table_id=uuid.uuid4(), top_n=1)
    result = await ranking_dashboard._compute_rating_update_sweep(uuid.uuid4(), cfg, object(), "T", date(2026, 11, 21), date(2026, 11, 21))
    assert result["counts_by_date"] == {"2026-11-21": int(tie_boundary)}
    _, daily, _ = await rating_derived_data._build_user_table_rating_derived_rows(uuid.uuid4(), cfg, object(), set())
    assert sum(row["update_count"] for row in daily if row["effective_date"] == date(2026, 11, 21)) == int(tie_boundary)


@pytest.mark.asyncio
async def test_earlier_native_update_survives_later_import_and_native_tie(db_session, monkeypatch):
    """Event lists retain a genuine native update before an imported gain that day."""
    from app.routers import analysis
    await _analysis_tables(db_session)
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    plays = [(20, 9, 100, False, None), (21, 9, 110, False, 100), (21, 10, 120, True, None), (21, 11, 120, False, 120)]
    for index, (day, hour, exscore, imported, before) in enumerate(plays):
        contract = {} if imported else {"bmz_baseline": None if before is None else {"clear_type": 5, "exscore": before, "notes": 100}}
        db_session.add(UserScore(id=uuid.uuid4(), user_id=user.id, client_type="bmz_beatoraja", fumen_sha256="a" * 64, clear_type=5, exscore=exscore, options={"bmz_import_only": imported, "bmz_event_order": index, **contract}, recorded_at=datetime(2026, 11, day, hour, tzinfo=UTC), synced_at=datetime(2026, 11, 24, tzinfo=UTC)))
    await db_session.flush()
    await db_session.run_sync(lambda session: session.connection().connection.dbapi_connection.create_function("timezone", 2, lambda _tz, value: value))
    monkeypatch.setattr(analysis, "cast", lambda expression, _type: sa.func.date(expression, type_=sa.Date()))
    subq = analysis._build_activity_subquery(user, "bmz")
    count = await db_session.scalar(sa.select(sa.func.count()).where(subq.c.day == date(2026, 11, 21), analysis._improvement_filter(subq), subq.c.rn_in_day == 1, ~client_types.bmz_imported_event_sql(subq.c.client_type, subq.c.options)))
    assert count == 1
    result = await analysis.get_score_updates(client_type="bmz", date=None, limit=50, user_id=None, current_user=user, db=db_session)
    assert [(row["prev_exscore"], row["new_exscore"]) for row in result["exscore_updates"]] == [(100, 110)]


@pytest.mark.asyncio
async def test_other_bmz_rule_cannot_replace_imported_comparison_baseline(db_session, monkeypatch):
    """Each BMZ rule compares native events against its own imported state."""
    from app.routers import analysis
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    for day, client, score, imported in [(20, "bmz_beatoraja", 100, True), (21, "bmz_lr2oraja", 50, True), (22, "bmz_beatoraja", 100, False)]:
        db_session.add(UserScore(id=uuid.uuid4(), user_id=user.id, client_type=client, fumen_sha256="a" * 64, clear_type=5, exscore=score, options={"bmz_import_only": imported}, recorded_at=datetime(2026, 11, day, tzinfo=UTC), synced_at=datetime(2026, 11, 24, tzinfo=UTC)))
    await db_session.flush()
    await db_session.run_sync(lambda session: session.connection().connection.dbapi_connection.create_function("timezone", 2, lambda _tz, value: value))
    monkeypatch.setattr(analysis, "cast", lambda expression, _type: sa.func.date(expression, type_=sa.Date()))
    subq = analysis._build_activity_subquery(user, "bmz")
    assert await db_session.scalar(sa.select(sa.func.count()).where(subq.c.day == date(2026, 11, 22), analysis._improvement_filter(subq))) == 0


@pytest.mark.asyncio
async def test_nonfinal_provenance_repair_signals_final_batch_recalculation(db_session):
    """Only BMZ event-metadata repairs propagate the existing cross-batch dirty flag."""
    from app.routers.sync import ScoreSyncItem, SyncRequest
    user = SimpleNamespace(id=uuid.uuid4())
    options = {"bmz_import_only": False, "bmz_event_order": 2, "bmz_baseline": {"clear_type": 5, "exscore": 100}}
    item = ScoreSyncItem(client_type="bmz_beatoraja", fumen_sha256="a" * 64, scorehash="repair", clear_type=5, exscore=100, options=options, recorded_at=datetime(2026, 11, 20, tzinfo=UTC))
    db_session.add(UserScore(id=uuid.uuid4(), user_id=user.id, client_type=item.client_type, fumen_sha256=item.fumen_sha256, scorehash=item.scorehash, clear_type=5, exscore=100, options={**options, "bmz_baseline": None}, recorded_at=item.recorded_at, synced_at=datetime(2026, 11, 24, tzinfo=UTC)))
    await db_session.flush()
    queued = []
    first = await _sync_bmz(SyncRequest(scores=[item], is_final_batch=False), user, db_session, queued)
    assert first.has_event_metadata_changes
    assert first.synced_scores == first.inserted_scores == 0
    assert queued == [0]
    last = await _sync_bmz(SyncRequest(scores=[item], is_final_batch=True, has_previous_score_changes=first.has_event_metadata_changes), user, db_session, queued)
    assert last.errors == []
    assert not last.has_event_metadata_changes
    assert queued == [0, 1]


@pytest.mark.parametrize("client,version,expected", [("lr2", 1, True), ("beatoraja", 1, True), ("bmz_beatoraja", 3, False), ("bmz_beatoraja", 4, True)])
@pytest.mark.asyncio
async def test_derived_freshness_keeps_legacy_and_accepts_current_bmz_schema(db_session, monkeypatch, client, version, expected):
    """Version invalidation is scoped to users with imported BMZ score state."""
    from app.models.ranking import UserRatingDerivedState
    user_id, table_id = uuid.uuid4(), uuid.uuid4()
    for ddl in [
        "CREATE TABLE user_rankings (user_id CHAR(32), table_id CHAR(32), calculated_at DATETIME)",
        "CREATE TABLE user_table_rating_checkpoints (user_id CHAR(32), table_id CHAR(32), effective_date DATE)",
        "CREATE TABLE user_rating_derived_state (user_id CHAR(32), table_id CHAR(32), schema_version INTEGER, config_fingerprint TEXT, last_rebuilt_effective_date DATE, rebuilt_at DATETIME, source_version INTEGER, rating_content_revision INTEGER)",
    ]:
        await db_session.execute(sa.text(ddl))
    config = SimpleNamespace(exp_level_step=100, tables=[])
    monkeypatch.setattr(rating_derived_data, "get_ranking_config", lambda: config)
    db_session.add(UserScore(id=uuid.uuid4(), user_id=user_id, client_type=client, options={"source_kinds": ["Local"]}, synced_at=datetime(2026, 11, 20, tzinfo=UTC)))
    db_session.add(UserRatingDerivedState(user_id=user_id, table_id=table_id, schema_version=version, config_fingerprint=rating_derived_data._ranking_config_fingerprint(config), rebuilt_at=datetime(2026, 11, 24, tzinfo=UTC)))
    await db_session.flush()
    await db_session.execute(sa.text("INSERT INTO user_rankings VALUES (:user, :table, '2026-11-24')"), {"user": user_id.hex, "table": table_id.hex})
    await db_session.execute(sa.text("INSERT INTO user_table_rating_checkpoints VALUES (:user, :table, '2026-11-20')"), {"user": user_id.hex, "table": table_id.hex})
    assert await rating_derived_data.has_fresh_user_rating_derived_data(user_id, [table_id], db_session) is expected
    assert await rating_derived_data.has_fresh_user_table_rating_derived_data(user_id, table_id, db_session) is expected


@pytest.mark.asyncio
async def test_embedded_baseline_replaces_archived_import_as_comparison_state(db_session, monkeypatch):
    """A stored archived import is not read; the play's baseline prevents a false update."""
    from app.routers import analysis
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    contract = {"source_kinds": ["Local"], "bmz_baseline": {"clear_type": 5, "exscore": 100}}
    for day, options in [(20, {"source_kinds": ["Lr2"], "history_only": True}), (21, contract)]:
        db_session.add(UserScore(id=uuid.uuid4(), user_id=user.id, client_type="bmz_beatoraja", fumen_sha256="a" * 64, clear_type=5, exscore=100, options=options, recorded_at=datetime(2026, 11, day, tzinfo=UTC), synced_at=datetime(2026, 11, 24, tzinfo=UTC)))
    await db_session.flush()
    await db_session.run_sync(lambda session: session.connection().connection.dbapi_connection.create_function("timezone", 2, lambda _tz, value: value))
    monkeypatch.setattr(analysis, "cast", lambda expression, _type: sa.func.date(expression, type_=sa.Date()))
    subq = analysis._build_activity_subquery(user, "bmz")
    row = (await db_session.execute(sa.select(subq))).one()
    assert (row.prev_ex, row.rn) == (100, 1)
    assert await db_session.scalar(sa.select(sa.func.count()).select_from(subq).where(analysis._improvement_filter(subq))) == 0


@pytest.mark.parametrize("archived_import,native_clear,earlier_native_clear,expected", [
    (False, 3, None, [("2026-11-10", 3)]),
    (True, 3, None, [("2026-11-10", 3)]),
    (False, 1, None, []),
    (False, None, None, []),
    (False, 5, 3, [("2026-11-08", 3)]),
    (False, 3, 1, [("2026-11-10", 3)]),
])
@pytest.mark.asyncio
async def test_course_activity_reports_first_actual_native_clear(db_session, archived_import, native_clear, earlier_native_clear, expected):
    """Course events use played clear evidence independently of imported lamp state."""
    from app.models.course import Course
    from app.routers.analysis import get_course_activity

    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    course_hash = "a" * 64
    db_session.add(Course(id=uuid.uuid4(), name="Native clear course", md5_list=["b" * 32], sha256_list=[course_hash], constraint=[], is_active=True, dan_title="Test"))
    imported_options = {"source_kinds": ["Lr2"]}
    if archived_import:
        imported_options["history_only"] = True
    snapshots = [(5, imported_options)]
    if earlier_native_clear is not None:
        snapshots.append((8, {"bmz_import_only": False, "bmz_event_order": 4, "bmz_native_best": {"clear_type": earlier_native_clear}}))
    native_options = {"bmz_import_only": False, "bmz_event_order": 6}
    if native_clear is not None:
        native_options["bmz_native_best"] = {"clear_type": native_clear}
    snapshots.append((10, native_options))
    for day, options in snapshots:
        db_session.add(UserScore(
            id=uuid.uuid4(), user_id=user.id, client_type="bmz_lr2oraja", fumen_hash_others=course_hash,
            clear_type=5, exscore=100, rate=50.0, options=options,
            recorded_at=datetime(2026, 11, day, tzinfo=UTC), synced_at=datetime(2026, 11, 24, tzinfo=UTC),
        ))
    await db_session.flush()
    activity = await get_course_activity(year=None, days=None, client_type=None, date=None, user_id=None, current_user=user, db=db_session)
    assert [(row["date"], row["clear_type"]) for row in activity] == expected

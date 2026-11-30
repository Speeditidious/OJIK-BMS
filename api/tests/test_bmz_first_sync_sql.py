"""Behavioral regression for best-score display timestamps around the first sync.

The expressions under test are PostgreSQL-only, so each is evaluated on a dedicated
test database using literal rows in a read-only transaction. No tables are read.
"""
import os
import re
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.services.ranking_calculator import BestScore, bulk_query_best_scores
from app.services.ranking_dashboard import _query_best_state_times

_TEST_DATABASE_NAME = re.compile(r"ojik_bms_test|bmz_integration_test_\w+")


class _CapturingSession:
    """Record the statement text and return no rows."""

    sql = ""

    async def execute(self, statement, params=None):
        self.sql = str(statement)
        return self

    def mappings(self):
        return self

    def all(self):
        return []


def _dedicated_test_database_url() -> str:
    """Return DATABASE_URL only when it explicitly names a PostgreSQL test database."""
    value = os.environ.get("DATABASE_URL")
    if value:
        url = make_url(value)
        # Query parameters are rejected because they can redirect the connection.
        if url.get_backend_name() == "postgresql" and not url.query and _TEST_DATABASE_NAME.fullmatch(url.database or ""):
            return value
    pytest.skip("Requires DATABASE_URL for a dedicated PostgreSQL test database")


async def _run_best_state_times(db: _CapturingSession) -> None:
    score = BestScore.__new__(BestScore)
    await _query_best_state_times(uuid.uuid4(), uuid.uuid4(), db, [], {("a" * 64, None): score})


async def _run_bulk_best_scores(db: _CapturingSession) -> None:
    await bulk_query_best_scores(uuid.uuid4(), db)


async def _rendered_display_case(run_query) -> str:
    """Return the display timestamp expression that the application sends."""
    db = _CapturingSession()
    await run_query(db)
    end = db.sql.index("END AS display_recorded_at") + len("END")
    # Walk back from the closing END to its CASE, skipping nested expressions.
    depth = 0
    for token in reversed(list(re.finditer(r"\b(?:CASE|END)\b", db.sql[:end]))):
        depth += 1 if token.group() == "END" else -1
        if depth == 0:
            return db.sql[token.start():end]
    raise AssertionError("Unbalanced display timestamp expression")


def _at(hour: int, second: int = 0) -> datetime:
    return datetime(2026, 11, 20, hour, 0, second, tzinfo=UTC)


@pytest.mark.asyncio
@pytest.mark.parametrize("run_query", [_run_best_state_times, _run_bulk_best_scores], ids=["best_state_times", "bulk_best_scores"])
async def test_display_time_hides_first_sync_window_per_client(run_query):
    """Unrecorded rows stay undated through the shared or own first-sync window."""
    url = _dedicated_test_database_url()
    query = text(f"""
        WITH us AS (
            SELECT CAST(:client_type AS text) AS client_type,
                   CAST(:synced_at AS timestamptz) AS synced_at,
                   CAST(:recorded_at AS timestamptz) AS recorded_at
        ),
        u AS (
            SELECT jsonb_build_object(CAST(:sync_key AS text), CAST(:first_synced_at AS text)) AS first_synced_at
        )
        SELECT {await _rendered_display_case(run_query)} FROM us, u
    """)
    # (client type, first_synced_at key); all BMZ rules share one key.
    clients = [
        ("bmz_beatoraja", "bmz"),
        ("bmz_lr2oraja", "bmz"),
        ("bmz_lr2oraja_dx", "bmz"),
        ("lr2", "lr2"),
        ("beatoraja", "beatoraja"),
        ("bmzx", "bmzx"),
    ]
    # (case, synced_at, recorded_at, expected display time); first sync is 00:00.
    timings = [
        ("inside window", _at(2), None, None),
        ("window boundary", _at(3), None, None),
        ("outside window", _at(3, 1), None, _at(3, 1)),
        ("recorded", _at(2), _at(1), _at(1)),
    ]

    actual, expected = {}, {}
    engine = create_async_engine(url)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            for client_type, sync_key in clients:
                for case, synced_at, recorded_at, display_at in timings:
                    result = await connection.execute(query, {
                        "client_type": client_type, "sync_key": sync_key, "first_synced_at": _at(0).isoformat(),
                        "synced_at": synced_at, "recorded_at": recorded_at,
                    })
                    actual[client_type, case] = result.scalar_one()
                    expected[client_type, case] = display_at
            await connection.rollback()
    finally:
        await engine.dispose()

    assert len(expected) == 24
    assert actual == expected

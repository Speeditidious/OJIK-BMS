"""Stored overview data remains available during a pending rebuild."""
import uuid
from datetime import date
from types import SimpleNamespace

import pytest

from app.routers import analysis


@pytest.mark.asyncio
async def test_overview_uses_stored_pending_data_without_live_sweep(monkeypatch):
    user = SimpleNamespace(id=uuid.uuid4())
    tables = [SimpleNamespace(table_id=uuid.uuid4())]

    async def status(*_args):
        return True, True, 1

    async def stored(*_args):
        return [{"date": "2026-01-01", "count": 3}]

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("overview must not sweep raw score history")

    async def snapshot(*_args):
        return {"dates": await stored(), "pending": True, "generation_identity": 1}

    monkeypatch.setattr(analysis, "get_ranking_config", lambda: SimpleNamespace(tables=tables))
    monkeypatch.setattr(analysis, "_read_published_aggregate", snapshot)
    monkeypatch.setattr(analysis, "_published_aggregate_status", status, raising=False)
    monkeypatch.setattr(analysis, "fetch_user_rating_update_daily", stored)
    monkeypatch.setattr("app.services.ranking_dashboard.compute_rating_updates_aggregated", forbidden)
    rows, pending = await analysis._fetch_aggregated_rating_update_rows(user, tables, date(2026, 1, 1), date(2026, 1, 2), object())
    assert rows == [{"date": "2026-01-01", "count": 3}]
    assert pending is True


@pytest.mark.asyncio
async def test_aggregated_date_uses_published_counts_during_pending(monkeypatch):
    user = SimpleNamespace(id=uuid.uuid4())
    config = SimpleNamespace(tables=[SimpleNamespace(table_id=uuid.uuid4())])

    async def resolve(*_args):
        return user

    async def status(*_args):
        return True, True, 4

    async def count(*_args):
        return 3

    async def tables(*_args):
        return [{"table_slug": "test", "count": 3}]

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("aggregate path must not sweep")

    async def snapshot(*_args):
        return {"date": "2026-01-01", "count": await count(), "tables": await tables(), "pending": True, "generation_identity": 4}

    monkeypatch.setattr(analysis, "_read_published_aggregate", snapshot)
    analysis._RATING_UPDATES_AGG_CACHE.clear()
    monkeypatch.setattr(analysis, "_resolve_target_user", resolve)
    monkeypatch.setattr(analysis, "get_ranking_config", lambda: config)
    monkeypatch.setattr(analysis, "_published_aggregate_status", status)
    monkeypatch.setattr(analysis, "fetch_user_rating_update_count_for_date", count)
    monkeypatch.setattr(analysis, "fetch_user_rating_update_tables_for_date", tables)
    monkeypatch.setattr("app.services.ranking_dashboard.compute_rating_updates_aggregated", forbidden)
    response = await analysis.get_rating_updates_aggregated(None, None, date(2026, 1, 1), None, None, None, None, object())
    assert response == {"date": "2026-01-01", "count": 3, "tables": [{"table_slug": "test", "count": 3}], "pending": True, "generation_identity": 4}


@pytest.mark.asyncio
async def test_live_date_count_and_entries_come_from_same_sweep(monkeypatch):
    user = SimpleNamespace(id=uuid.uuid4(), first_synced_at={})
    table = SimpleNamespace(table_id=uuid.uuid4(), top_n=5)
    config = SimpleNamespace(get_table_by_slug=lambda _: table)

    class Result:
        def scalar_one_or_none(self):
            return "X"

    class Session:
        async def execute(self, _query):
            return Result()

        async def get(self, *_args):
            return None

    async def resolve(*_args):
        return user

    async def status(*_args):
        return True, False, 1

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def snapshot(*_args):
        yield Session(), SimpleNamespace(requested_version=1, published_version=0), user, SimpleNamespace(symbol="X", rating_content_revision=0)

    async def stored(*_args):
        return [{"date": "2026-01-01", "count": 1}]

    async def live(*_args, **_kwargs):
        return {"date": "2026-01-01", "count": 2, "entries": [{"id": "a"}, {"id": "b"}], "dates": [], "top_n": 5}

    analysis._RATING_UPDATES_CACHE.clear()
    monkeypatch.setattr(analysis, "_resolve_target_user", resolve)
    monkeypatch.setattr(analysis, "get_ranking_config", lambda: config)
    monkeypatch.setattr("app.routers.rankings._published_history_status", status)
    monkeypatch.setattr("app.services.recalc_generation.live_read_snapshot", snapshot)
    monkeypatch.setattr("app.services.rating_derived_data._ranking_config_fingerprint", lambda _config: "test")
    monkeypatch.setattr(analysis, "fetch_user_table_rating_update_daily", stored)
    monkeypatch.setattr(analysis, "compute_rating_updates", live)
    response = await analysis.get_rating_updates("test", None, None, date(2026, 1, 1), None, None, None, None, Session())
    assert response["count"] == len(response["entries"]) == 2

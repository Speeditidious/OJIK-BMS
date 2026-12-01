"""History requests must serve published results without inline calculation."""
import uuid
from datetime import date
from types import SimpleNamespace

import pytest

from app.models.user import User
from app.routers import rankings


@pytest.mark.asyncio
async def test_pending_history_serves_published_points_without_replay(monkeypatch):
    user = User(id=uuid.uuid4(), username="test", is_active=True)
    table = SimpleNamespace(slug="test", table_id=uuid.uuid4(), max_level=10)
    config = SimpleNamespace(exp_level_step=100, get_table_by_slug=lambda _: table)
    monkeypatch.setattr(rankings, "_get_config_or_503", lambda: config)

    async def status(*_args):
        return True, True, 4

    async def fetch(*_args):
        return [SimpleNamespace(date=date(2026, 1, 1), exp=1, exp_level=0, rating=2, rating_norm=0.1)]

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("inline recalculation or replay")

    async def snapshot(*_args):
        return await fetch(), True, 4

    monkeypatch.setattr(rankings, "_published_history_status", status, raising=False)
    monkeypatch.setattr(rankings, "_read_published_history", snapshot)
    monkeypatch.setattr(rankings, "fetch_user_table_rating_history_points", fetch)
    monkeypatch.setattr("app.services.ranking_calculator.recalculate_user", forbidden)
    monkeypatch.setattr("app.services.ranking_calculator.compute_ranking_history_for_user", forbidden)
    result = await rankings.get_ranking_history("test", date(2026, 1, 1), date(2026, 1, 2), None, user, object())
    assert result["pending"] is True
    assert result["generation_identity"] == 4
    assert result["points"][0]["rating"] == 2


@pytest.mark.asyncio
async def test_incompatible_history_is_unavailable_while_pending(monkeypatch):
    user = User(id=uuid.uuid4(), username="test", is_active=True)
    table = SimpleNamespace(slug="test", table_id=uuid.uuid4(), max_level=10)
    config = SimpleNamespace(exp_level_step=100, get_table_by_slug=lambda _: table)
    monkeypatch.setattr(rankings, "_get_config_or_503", lambda: config)

    async def status(*_args):
        return False, True, 0

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("incompatible checkpoints must not be served")

    async def snapshot(*_args):
        return [], True, 0

    monkeypatch.setattr(rankings, "_published_history_status", status)
    monkeypatch.setattr(rankings, "_read_published_history", snapshot)
    monkeypatch.setattr(rankings, "fetch_user_table_rating_history_points", forbidden)
    result = await rankings.get_ranking_history("test", date(2026, 1, 1), date(2026, 1, 2), None, user, object())
    assert result["pending"] is True
    assert result["points"] == []


@pytest.mark.asyncio
async def test_read_wakeup_does_not_block_event_loop_on_unavailable_broker(monkeypatch):
    import asyncio
    import threading
    from app.routers import sync

    started = threading.Event()
    release = threading.Event()

    def slow_broker(_user_id):
        started.set()
        release.wait(2)

    monkeypatch.setattr(sync, "_queue_ranking_recalculation", slow_broker)
    try:
        sync._schedule_ranking_recalculation(uuid.uuid4())
        await asyncio.wait_for(asyncio.to_thread(started.wait, 1), timeout=1)
        await asyncio.wait_for(asyncio.sleep(0), timeout=0.1)
    finally:
        release.set()
        await asyncio.sleep(0.05)

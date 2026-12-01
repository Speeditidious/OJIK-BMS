"""Celery tasks for ranking recalculation."""
import asyncio
import logging
import uuid

from app.tasks import celery_app

logger = logging.getLogger(__name__)


def _run_async(coro):
    """Run an async coroutine in a new or existing event loop."""
    try:
        loop = asyncio.get_event_loop()
        if loop.is_closed():
            raise RuntimeError("closed")
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop.run_until_complete(coro)


@celery_app.task(
    name="app.tasks.ranking_calculator.recalculate_user_rankings",
    bind=True,
    max_retries=2,
    default_retry_delay=60,
)
def recalculate_user_rankings(self, user_id: str) -> dict:
    """Recalculate all table rankings for a single user (post-sync trigger)."""
    try:
        return _run_async(_async_recalculate_user(uuid.UUID(user_id)))
    except Exception as exc:
        logger.warning(f"Ranking recalc failed for user {user_id}: {exc}")
        try:
            raise self.retry(exc=exc)
        except self.MaxRetriesExceededError:
            return {"status": "failed", "user_id": user_id, "error": str(exc)}


@celery_app.task(name="app.tasks.ranking_calculator.reconcile_pending_rankings")
def reconcile_pending_rankings() -> int:
    """Wake a bounded set of abandoned or retryable ranking requests."""
    return _run_async(_async_reconcile_pending_rankings())


async def _async_reconcile_pending_rankings() -> int:
    from app.core.database import AsyncSessionLocal
    from app.services.recalc_generation import reserve_due

    async with AsyncSessionLocal() as db:
        user_ids = await reserve_due(db)
        await db.commit()
    for user_id in user_ids:
        try:
            recalculate_user_rankings.delay(str(user_id))
        except Exception:
            logger.warning("Failed to dispatch pending ranking request", exc_info=True)
    return len(user_ids)


@celery_app.task(
    name="app.tasks.ranking_calculator.recalculate_all_rankings",
    bind=True,
    max_retries=1,
    default_retry_delay=300,
)
def recalculate_all_rankings(self, table_slug: str | None = None, log_id: str | None = None) -> dict:
    """Recalculate rankings for all users. Optionally limit to a single table by slug."""
    try:
        return _run_async(_async_recalculate_all(table_slug, uuid.UUID(log_id) if log_id else None))
    except Exception as exc:
        logger.error(f"Bulk ranking recalc failed: {exc}")
        if log_id:
            _run_async(_mark_rank_log_failed(uuid.UUID(log_id), str(exc)))
        try:
            raise self.retry(exc=exc)
        except self.MaxRetriesExceededError:
            return {"status": "failed", "error": str(exc)}


async def _async_recalculate_user(user_id: uuid.UUID) -> dict:
    from app.core.database import AsyncSessionLocal, engine
    from app.services.ranking_config import init_ranking_config
    from app.services.recalc_generation import (
        calculate_and_publish,
        reserve_read_wakeup,
    )

    async with AsyncSessionLocal() as db:
        config = await init_ranking_config(db)
    if not await calculate_and_publish(engine, user_id, config):
        return {"status": "pending", "user_id": str(user_id), "tables": len(config.tables)}

    async with AsyncSessionLocal() as db:
        follow_up = await reserve_read_wakeup(db, user_id)
        await db.commit()
    if follow_up:
        try:
            recalculate_user_rankings.delay(str(user_id))
        except Exception:
            logger.warning("Failed to dispatch ranking follow-up", exc_info=True)
    logger.info(f"Ranking recalculated for user {user_id}")
    return {"status": "ok", "user_id": str(user_id), "tables": len(config.tables)}


async def _mark_rank_log_failed(log_id: uuid.UUID, error_message: str) -> None:
    from sqlalchemy import select

    from app.core.database import AsyncSessionLocal
    from app.models.admin_action_log import AdminActionLog
    from app.services.admin_action_log import (
        append_line,
        refresh_parent_status,
        set_status,
    )

    await append_line(log_id, f"Ranking recalculation failed: {error_message}", level="error")
    await set_status(log_id, "failed", error_message=error_message)
    async with AsyncSessionLocal() as db:
        result = await db.execute(select(AdminActionLog.parent_log_id).where(AdminActionLog.id == log_id))
        parent_log_id = result.scalar_one_or_none()
    if parent_log_id:
        await refresh_parent_status(parent_log_id)


async def _async_recalculate_all(table_slug: str | None = None, log_id: uuid.UUID | None = None) -> dict:
    from app.core.database import AsyncSessionLocal, engine
    from app.services.admin_action_log import (
        append_line,
        refresh_parent_status,
        set_status,
    )
    from app.services.ranking_calculator import select_ranking_user_ids
    from app.services.ranking_config import init_ranking_config
    from app.services.recalc_generation import calculate_and_publish, request_full

    total_users = 0
    derived_rebuilds = 0
    if log_id:
        await set_status(log_id, "running")
        await append_line(log_id, f"Starting ranking recalculation: {table_slug or 'all tables'}")
    async with AsyncSessionLocal() as db:
        config = await init_ranking_config(db)
        targets = config.tables
        if table_slug is not None:
            targets = [t for t in targets if t.slug == table_slug]
        if not targets:
            result = {
                "status": "ok",
                "tables": 0,
                "total_users": 0,
                "derived_rebuilds": 0,
            }
            if log_id:
                await append_line(log_id, "No ranking tables matched")
                await set_status(log_id, "success")
                from sqlalchemy import select

                from app.models.admin_action_log import AdminActionLog

                async with AsyncSessionLocal() as parent_db:
                    parent_result = await parent_db.execute(
                        select(AdminActionLog.parent_log_id).where(AdminActionLog.id == log_id)
                    )
                    parent_log_id = parent_result.scalar_one_or_none()
                if parent_log_id:
                    await refresh_parent_status(parent_log_id)
            return result
        user_ids = sorted(await select_ranking_user_ids(db), key=str)
        await db.commit()
        for user_id in user_ids:
            await request_full(db, user_id)
            await db.commit()
            if await calculate_and_publish(engine, user_id, config):
                derived_rebuilds += 1
        total_users = len(user_ids) * len(targets)

    result = {
        "status": "ok",
        "tables": len(targets),
        "total_users": total_users,
        "derived_rebuilds": derived_rebuilds,
    }
    if log_id:
        await append_line(log_id, f"Ranking recalculation complete: {result}")
        await set_status(log_id, "success")
        from sqlalchemy import select

        from app.models.admin_action_log import AdminActionLog

        async with AsyncSessionLocal() as db:
            parent_result = await db.execute(select(AdminActionLog.parent_log_id).where(AdminActionLog.id == log_id))
            parent_log_id = parent_result.scalar_one_or_none()
        if parent_log_id:
            await refresh_parent_status(parent_log_id)
    return result

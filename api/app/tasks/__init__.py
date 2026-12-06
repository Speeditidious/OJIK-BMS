from celery import Celery
from celery.schedules import crontab

from app.core.config import settings
from app.parsers.table_fetcher import (
    DEFAULT_UPDATE_SCHEDULE,
    get_default_table_configs,
    get_update_config,
)

UPDATE_ALL_TABLES_TASK = "app.tasks.table_updater.update_all_difficulty_tables"
RECALCULATE_ALL_RANKINGS_TASK = "app.tasks.ranking_calculator.recalculate_all_rankings"
REFRESH_FUMEN_POPULARITY_TASK = "app.tasks.fumen_popularity.refresh_dirty_fumen_popularity"
REBUILD_FUMEN_POPULARITY_WINDOWS_TASK = "app.tasks.fumen_popularity.rebuild_fumen_popularity_windows"
REBUILD_ACTIVITY_RANKING_TASK = "app.tasks.activity_ranking.rebuild_activity_ranking"
GENERATE_WEEKLIES_TASK = "app.tasks.weekly_generator.generate_weeklies"
REPAIR_UNRESOLVED_SCORE_FUMENS_TASK = "app.tasks.table_updater.repair_unresolved_score_fumens"

celery_app = Celery(
    "ojik_tasks",
    broker=settings.REDIS_URL,
    backend=settings.REDIS_URL,
    include=[
        "app.tasks.table_updater",
        "app.tasks.ranking_calculator",
        "app.tasks.fumen_popularity",
        "app.tasks.activity_ranking",
        "app.tasks.weekly_generator",
    ],
)


def _scheduled_update_slugs(table_configs: list[dict]) -> list[str]:
    """Return auto-updated table slugs with dedicated schedules."""
    return [
        cfg["slug"]
        for cfg in table_configs
        if cfg.get("auto_update", True)
        and cfg.get("slug")
        and cfg.get("update_schedule")
    ]


def _build_update_schedule(schedule_config: dict):
    """Build a Celery schedule from a table update schedule config."""
    schedule_type = schedule_config.get("type")
    if schedule_type != "weekly":
        raise ValueError(f"Unsupported table update schedule type: {schedule_type}")

    return crontab(
        minute=schedule_config.get("minute", 0),
        hour=schedule_config.get("hour", 0),
        day_of_week=schedule_config["day_of_week"],
    )


def build_beat_schedule(update_config: dict, table_configs: list[dict]) -> dict:
    """Build Celery beat schedule entries for table updates and ranking jobs.

    Long-period jobs use fixed wall-clock times in the beat timezone: an interval
    schedule restarts whenever celery-beat is recreated on deploy, postponing the run.
    """
    update_schedule = update_config.get("update_schedule", DEFAULT_UPDATE_SCHEDULE)
    user_update_schedule = update_config.get("user_table_update_schedule", DEFAULT_UPDATE_SCHEDULE)
    scheduled_slugs = _scheduled_update_slugs(table_configs)
    beat_schedule = {
        "update-difficulty-tables": {
            "task": UPDATE_ALL_TABLES_TASK,
            "schedule": _build_update_schedule(update_schedule),
            "kwargs": {
                "exclude_slugs": scheduled_slugs,
                "default_only": True,
                "force": False,
                "respect_auto_update": True,
            },
        },
        "recalculate-all-rankings": {
            "task": RECALCULATE_ALL_RANKINGS_TASK,
            # After the 04:00 table updates.
            "schedule": crontab(minute=0, hour=5),
        },
        "reconcile-pending-rankings": {
            "task": "app.tasks.ranking_calculator.reconcile_pending_rankings",
            "schedule": 30,
        },
        "refresh-fumen-popularity": {
            "task": REFRESH_FUMEN_POPULARITY_TASK,
            "schedule": 300,
        },
        "rebuild-fumen-popularity-windows": {
            "task": REBUILD_FUMEN_POPULARITY_WINDOWS_TASK,
            "schedule": crontab(minute=0, hour=4),
        },
        "repair-unresolved-score-fumens": {
            "task": REPAIR_UNRESOLVED_SCORE_FUMENS_TASK,
            "schedule": 300,
        },
        "rebuild-activity-ranking": {
            "task": REBUILD_ACTIVITY_RANKING_TASK,
            "schedule": 900,
        },
        "update-user-difficulty-tables": {
            "task": UPDATE_ALL_TABLES_TASK,
            "schedule": _build_update_schedule(user_update_schedule),
            "kwargs": {
                "user_only": True,
                "force": False,
            },
        },
    }

    for cfg in table_configs:
        if not cfg.get("auto_update", True):
            continue
        schedule_config = cfg.get("update_schedule")
        slug = cfg.get("slug")
        if not schedule_config or not slug:
            continue
        beat_schedule[f"update-difficulty-table-{slug}"] = {
            "task": UPDATE_ALL_TABLES_TASK,
            "schedule": _build_update_schedule(schedule_config),
            "kwargs": {
                "slugs": [slug],
                "default_only": True,
                "force": False,
                "respect_auto_update": True,
            },
        }

    from app.services.weekly_config import load_weekly_config

    weekly_cfg = load_weekly_config()
    beat_schedule["generate-weeklies"] = {
        "task": GENERATE_WEEKLIES_TASK,
        "schedule": crontab(
            minute=weekly_cfg.settings.rollover_minute,
            hour=weekly_cfg.settings.rollover_hour,
            day_of_week=weekly_cfg.settings.rollover_day_of_week,
        ),
    }

    return beat_schedule


_update_config = get_update_config()
_default_table_configs = get_default_table_configs()

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone=_update_config.get("update_timezone", "Asia/Seoul"),
    enable_utc=True,
    beat_schedule=build_beat_schedule(_update_config, _default_table_configs),
)

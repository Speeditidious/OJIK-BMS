"""Tests for difficulty table auto-update schedule configuration."""

from celery.schedules import crontab

from app.parsers.table_fetcher import get_default_table_configs, get_update_config
from app.tasks import (
    RECALCULATE_ALL_RANKINGS_TASK,
    UPDATE_ALL_TABLES_TASK,
    build_beat_schedule,
)

STELLAVERSE_SLUGS = {"starlight", "satellite", "stella", "solar", "supernova"}


def test_difficulty_table_update_config_includes_timezone_and_schedule_overrides():
    """The real config keeps a default interval and adds Stellaverse schedules."""
    update_config = get_update_config()
    table_configs = get_default_table_configs()

    monday_4am = {"type": "weekly", "day_of_week": "mon", "hour": 4, "minute": 0}
    assert update_config["update_schedule"] == monday_4am
    assert update_config["user_table_update_schedule"] == monday_4am
    assert update_config["update_timezone"] == "Asia/Seoul"

    schedules_by_slug = {
        cfg["slug"]: cfg["update_schedule"]
        for cfg in table_configs
        if cfg.get("update_schedule")
    }

    assert set(schedules_by_slug) == STELLAVERSE_SLUGS
    for schedule_config in schedules_by_slug.values():
        assert schedule_config == {
            "type": "weekly",
            "day_of_week": "mon",
            "hour": 4,
            "minute": 0,
        }


def _assert_crontab(schedule, *, day_of_week: str, hour: int, minute: int = 0) -> None:
    assert isinstance(schedule, crontab)
    assert schedule._orig_day_of_week == day_of_week
    assert schedule._orig_hour == hour
    assert schedule._orig_minute == minute


def test_build_beat_schedule_updates_remaining_tables_weekly_at_4am():
    """Default and user tables update at Monday 04:00, skipping tables with dedicated schedules."""
    beat_schedule = build_beat_schedule(
        get_update_config(),
        get_default_table_configs(),
    )

    default_entry = beat_schedule["update-difficulty-tables"]

    assert default_entry["task"] == UPDATE_ALL_TABLES_TASK
    _assert_crontab(default_entry["schedule"], day_of_week="mon", hour=4)
    _assert_crontab(beat_schedule["update-user-difficulty-tables"]["schedule"], day_of_week="mon", hour=4)
    assert set(default_entry["kwargs"]["exclude_slugs"]) == STELLAVERSE_SLUGS
    assert default_entry["kwargs"]["default_only"] is True
    assert default_entry["kwargs"]["force"] is False
    assert default_entry["kwargs"]["respect_auto_update"] is True


def test_build_beat_schedule_adds_stellaverse_weekly_4am_entries():
    """Stellaverse tables update at Monday 04:00 in the configured beat timezone."""
    beat_schedule = build_beat_schedule(
        get_update_config(),
        get_default_table_configs(),
    )

    for slug in STELLAVERSE_SLUGS:
        entry = beat_schedule[f"update-difficulty-table-{slug}"]
        schedule = entry["schedule"]

        assert entry["task"] == UPDATE_ALL_TABLES_TASK
        assert entry["kwargs"] == {
            "slugs": [slug],
            "default_only": True,
            "force": False,
            "respect_auto_update": True,
        }
        assert isinstance(schedule, crontab)
        assert schedule._orig_day_of_week == "mon"
        assert schedule._orig_hour == 4
        assert schedule._orig_minute == 0


def test_build_beat_schedule_runs_daily_jobs_at_fixed_times():
    """Daily jobs use fixed times so beat restarts on deploy cannot postpone them.

    Rankings run at 05:00, after the 04:00 table updates.
    """
    beat_schedule = build_beat_schedule(
        get_update_config(),
        get_default_table_configs(),
    )

    entry = beat_schedule["recalculate-all-rankings"]
    schedule = entry["schedule"]

    assert entry["task"] == RECALCULATE_ALL_RANKINGS_TASK
    _assert_crontab(schedule, day_of_week="*", hour=5)
    _assert_crontab(beat_schedule["rebuild-fumen-popularity-windows"]["schedule"], day_of_week="*", hour=4)


def test_build_beat_schedule_does_not_schedule_disabled_tables():
    """auto_update=false entries are not scheduled even when they define overrides."""
    custom_schedule = {"type": "weekly", "day_of_week": "tue", "hour": 3, "minute": 30}
    beat_schedule = build_beat_schedule(
        {"update_schedule": custom_schedule},
        [
            {"slug": "default-table"},
            {
                "slug": "weekly-table",
                "update_schedule": {
                    "type": "weekly",
                    "day_of_week": "mon",
                    "hour": 0,
                    "minute": 0,
                },
            },
            {
                "slug": "disabled-table",
                "auto_update": False,
                "update_schedule": {
                    "type": "weekly",
                    "day_of_week": "mon",
                    "hour": 0,
                    "minute": 0,
                },
            },
        ],
    )

    _assert_crontab(beat_schedule["update-difficulty-tables"]["schedule"], day_of_week="tue", hour=3, minute=30)
    assert beat_schedule["update-difficulty-tables"]["kwargs"] == {
        "exclude_slugs": ["weekly-table"],
        "default_only": True,
        "force": False,
        "respect_auto_update": True,
    }
    assert "update-difficulty-table-weekly-table" in beat_schedule
    assert "update-difficulty-table-disabled-table" not in beat_schedule

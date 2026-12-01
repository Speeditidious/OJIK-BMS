"""Synchronously request coordinated ranking recalculation (Celery bypass).

Usage: docker compose exec api python -m scripts.recalculate_rankings [--slug satellite]
"""
import argparse
import asyncio

from app.tasks.ranking_calculator import _async_recalculate_all


async def main(slug: str | None) -> None:
    """Rebuild through the same per-user lock and publication as background work."""
    result = await _async_recalculate_all(slug)
    print(result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Recalculate rankings synchronously (no Celery)")
    parser.add_argument("--slug", default=None, help="Difficulty table slug (default: all)")
    args = parser.parse_args()
    asyncio.run(main(args.slug))

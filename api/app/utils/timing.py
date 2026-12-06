"""Structured request/task timing logs (P0 measurement).

One INFO summary line per measured operation; per-step detail stays at DEBUG.
Only identifiers, counts and durations are logged — never score payloads or
tokens.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger("ojik.timing")


class StepTimer:
    """Accumulate named step durations for one summary line."""

    def __init__(self) -> None:
        self.started = time.perf_counter()
        self._mark = self.started
        self.steps: dict[str, float] = {}

    def step(self, name: str) -> None:
        """Close the current step under ``name``."""
        now = time.perf_counter()
        self.steps[name] = self.steps.get(name, 0.0) + (now - self._mark) * 1000
        self._mark = now

    @property
    def total_ms(self) -> float:
        return (time.perf_counter() - self.started) * 1000


def _format(fields: dict[str, Any]) -> str:
    return " ".join(f"{key}={value:.1f}" if isinstance(value, float) else f"{key}={value}" for key, value in fields.items())


def log_timing(event: str, timer: StepTimer, **fields: Any) -> None:
    """Emit the INFO summary and DEBUG step breakdown."""
    logger.info("%s total_ms=%.1f %s", event, timer.total_ms, _format(fields))
    if timer.steps and logger.isEnabledFor(logging.DEBUG):
        logger.debug("%s steps %s", event, _format({f"{k}_ms": v for k, v in timer.steps.items()}))


@contextmanager
def timed(event: str, **fields: Any) -> Iterator[dict[str, Any]]:
    """Time a block; callers may add result fields to the yielded dict."""
    timer = StepTimer()
    extra: dict[str, Any] = {}
    outcome = "error"
    try:
        yield extra
        outcome = "ok"
    finally:
        log_timing(event, timer, outcome=outcome, **fields, **extra)


def timed_endpoint(event: str):
    """Decorate an async FastAPI endpoint with one timing summary line."""
    import functools

    def decorate(func):
        @functools.wraps(func)
        async def wrapper(*args: Any, **kwargs: Any):
            with timed(event):
                return await func(*args, **kwargs)

        return wrapper

    return decorate

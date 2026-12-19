"""Where a job's time went, in one log line when the job ends.

Also reports how long the event loop kept its tasks waiting. Both go to
the ``executor_service.timings`` logger at INFO; raise its level to turn
them off.
"""

import asyncio
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from time import perf_counter
from uuid import UUID

logger = logging.getLogger("executor_service.timings")

LOOP_LAG_SAMPLE_SECONDS = 0.5
LOOP_LAG_REPORT_SECONDS = 60.0


class JobTimings:
    """Seconds one job spent in each named phase."""

    def __init__(self) -> None:
        self._started = perf_counter()
        self._seconds: dict[str, float] = {}
        self._calls: dict[str, int] = {}

    def add(self, name: str, seconds: float) -> None:
        self._seconds[name] = self._seconds.get(name, 0.0) + seconds
        self._calls[name] = self._calls.get(name, 0) + 1

    def log(self, execution_id: UUID, mode: str) -> None:
        total = perf_counter() - self._started
        # Whatever no phase covers: mostly this job's own transactions.
        other = max(total - sum(self._seconds.values()), 0.0)
        phases = " ".join(
            f"{name}_ms={seconds * 1000:.1f}"
            for name, seconds in self._seconds.items()
        )
        logger.info(
            "Execution job timings execution_id=%s mode=%s steps=%s"
            " total_ms=%.1f %s other_ms=%.1f",
            execution_id,
            mode,
            self._calls.get("code_execute", 0),
            total * 1000,
            phases,
            other * 1000,
        )


_job: ContextVar[JobTimings | None] = ContextVar(
    "execution_job_timings", default=None
)


def begin_job() -> JobTimings | None:
    """Start timing the job this task runs; None when nobody reads it."""
    if not logger.isEnabledFor(logging.INFO):
        return None
    timings = JobTimings()
    _job.set(timings)
    return timings


@contextmanager
def phase(name: str) -> Iterator[None]:
    """Count the enclosed time as ``name`` in the current job."""
    timings = _job.get()
    if timings is None:
        yield
        return
    started = perf_counter()
    try:
        yield
    finally:
        timings.add(name, perf_counter() - started)


async def report_event_loop_lag() -> None:
    """Log how late the event loop ran its tasks, once a minute.

    A task that should wake after a fixed sleep wakes late when something
    else holds the loop; every job in the process waits that long too.
    """
    loop = asyncio.get_running_loop()
    worst = total = 0.0
    samples = 0
    report_at = loop.time() + LOOP_LAG_REPORT_SECONDS
    while True:
        due = loop.time() + LOOP_LAG_SAMPLE_SECONDS
        await asyncio.sleep(LOOP_LAG_SAMPLE_SECONDS)
        lag = max(loop.time() - due, 0.0)
        worst = max(worst, lag)
        total += lag
        samples += 1
        if loop.time() >= report_at:
            logger.info(
                "Event loop lag max_ms=%.1f mean_ms=%.1f samples=%s",
                worst * 1000,
                total / samples * 1000,
                samples,
            )
            worst = total = 0.0
            samples = 0
            report_at = loop.time() + LOOP_LAG_REPORT_SECONDS

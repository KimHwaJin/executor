import asyncio
import logging
import time
from uuid import uuid4

import pytest

from executor_service.infrastructure.execution_worker import timings
from executor_service.infrastructure.execution_worker.runtime_calls import (
    run_runtime_operation,
)


async def test_job_logs_where_its_time_went(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="executor_service.timings")
    execution_id = uuid4()

    async def job() -> None:
        job_timings = timings.begin_job()
        assert job_timings is not None
        with timings.phase("claim"):
            await asyncio.sleep(0.01)
        for _ in range(2):
            await run_runtime_operation(
                "executor.runtime.code.execute",
                asyncio.sleep(0.01),
                execution_id=execution_id,
                target_id=uuid4(),
            )
        job_timings.log(execution_id, "MULTI")

    # Each job is its own task, so jobs never share their timings.
    await asyncio.gather(
        asyncio.create_task(job()), asyncio.create_task(job())
    )

    lines = [record.getMessage() for record in caplog.records]
    assert len(lines) == 2
    for line in lines:
        assert f"execution_id={execution_id} mode=MULTI steps=2" in line
        fields = dict(
            field.split("=") for field in line.split() if "=" in field
        )
        assert float(fields["claim_ms"]) >= 10
        assert 20 <= float(fields["code_execute_ms"]) < 200
        assert float(fields["total_ms"]) >= 30


async def test_timings_cost_nothing_when_nobody_reads_them(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="executor_service.timings")

    async def job() -> None:
        assert timings.begin_job() is None
        with timings.phase("claim"):
            pass

    await asyncio.create_task(job())
    assert not caplog.records


async def test_held_event_loop_is_reported(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.INFO, logger="executor_service.timings")
    monkeypatch.setattr(timings, "LOOP_LAG_SAMPLE_SECONDS", 0.01)
    monkeypatch.setattr(timings, "LOOP_LAG_REPORT_SECONDS", 0.05)
    reporter = asyncio.create_task(timings.report_event_loop_lag())
    try:
        await asyncio.sleep(0.02)
        time.sleep(0.2)  # noqa: ASYNC251 - holding the loop is the point
        await asyncio.sleep(0.05)
    finally:
        reporter.cancel()
        await asyncio.gather(reporter, return_exceptions=True)

    line = caplog.records[0].getMessage()
    assert line.startswith("Event loop lag max_ms=")
    assert float(line.split("max_ms=")[1].split()[0]) >= 150

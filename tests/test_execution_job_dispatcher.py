import asyncio
from uuid import uuid4

import pytest

from executor_service.infrastructure.execution_worker.dispatcher import (
    ExecutionJobDispatcher,
)


async def test_failed_job_is_logged_with_its_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    dispatcher = ExecutionJobDispatcher()
    dispatcher.set_accepting(True)
    execution_id = uuid4()

    async def fail() -> None:
        raise RuntimeError("claim failed")

    dispatcher.dispatch(execution_id, fail())
    await dispatcher.wait_idle()
    await asyncio.sleep(0)

    [record] = caplog.records
    assert record.getMessage() == (
        f"Execution job failed execution_id={execution_id} "
        f"job=execution-{execution_id}"
    )
    assert record.exc_info is not None
    assert str(record.exc_info[1]) == "claim failed"
    assert dispatcher.active_job_count == 0


async def test_finished_and_cancelled_jobs_are_not_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    dispatcher = ExecutionJobDispatcher()
    dispatcher.set_accepting(True)

    async def finish() -> None:
        return None

    dispatcher.dispatch(uuid4(), finish())
    dispatcher.dispatch(uuid4(), asyncio.Event().wait())
    await asyncio.sleep(0)
    await dispatcher.cancel_all()
    await dispatcher.wait_idle()

    assert caplog.records == []


async def test_run_turned_away_by_an_ending_job_asks_for_a_retry() -> None:
    retries = 0

    def retry() -> None:
        nonlocal retries
        retries += 1

    dispatcher = ExecutionJobDispatcher(on_slot_free=retry)
    dispatcher.set_accepting(True)
    execution_id = uuid4()
    ending = asyncio.Event()

    async def missed() -> bool:
        await ending.wait()
        return False

    async def next_run() -> None:
        return None

    # A second submission during an unsuccessful claim still needs a retry.
    dispatcher.dispatch(execution_id, missed())
    await asyncio.sleep(0)
    dispatcher.dispatch(execution_id, next_run())
    assert retries == 0

    ending.set()
    await dispatcher.wait_idle()

    assert retries == 1


async def test_releases_one_slot_without_waiting_for_idle() -> None:
    counts = asyncio.Queue[int]()
    dispatcher = ExecutionJobDispatcher(
        on_slot_free=lambda: counts.put_nowait(dispatcher.active_job_count)
    )
    dispatcher.set_accepting(True)
    ending = asyncio.Event()

    async def finish() -> bool:
        return True

    dispatcher.dispatch(uuid4(), ending.wait())
    dispatcher.dispatch(uuid4(), finish())
    try:
        assert await asyncio.wait_for(counts.get(), 1) == 1
    finally:
        dispatcher.set_accepting(False)
        ending.set()
        await dispatcher.wait_idle()
    assert counts.empty()


@pytest.mark.parametrize("replace", [False, True])
async def test_unclaimed_work_does_not_self_poll(replace: bool) -> None:
    wake = asyncio.Event()
    dispatcher = ExecutionJobDispatcher(on_slot_free=wake.set)
    dispatcher.set_accepting(True)
    execution_id = uuid4()

    async def missed() -> bool:
        return False

    if replace:
        dispatcher.dispatch(execution_id, asyncio.Event().wait())
    dispatcher.dispatch(execution_id, missed(), replace=replace)
    await dispatcher.wait_idle()
    assert not wake.is_set()

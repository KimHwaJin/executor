"""A job whose lease is lost frees its slot at once and leaves the rest alone."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, ClassVar, cast
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from executor_service.application.services import ExecutionService
from executor_service.domain.enums import ExecutionStatus, OperationMode
from executor_service.domain.models import utc_now
from executor_service.domain.runtime import (
    RuntimeExecutionResult,
    RuntimeOutputHandler,
)
from executor_service.infrastructure.db.base import Base
from executor_service.infrastructure.db.models import (
    ExecutionHandoverORM,
    ExecutionORM,
)
from executor_service.infrastructure.db.session import (
    create_engine,
    create_session_factory,
)
from executor_service.infrastructure.execution_leases import (
    ExecutionLeaseLostError,
)
from executor_service.infrastructure.execution_worker.lease_heartbeat import (
    LEASE_LOST_CANCEL_MESSAGE,
    ExecutionLeaseWatch,
)
from tests.test_start_requeue import (
    LIVE_ENDPOINT,
    PartlyDeadDriver,
    _command,
    _target,
    _worker,
)


class EndlessStepDriver(PartlyDeadDriver):
    """Starts a kernel whose Step never finishes."""

    deleted: ClassVar[list[str]] = []
    interrupted: ClassVar[list[str]] = []
    running: ClassVar[asyncio.Event]

    async def run_code(
        self,
        _runtime_session_id: str,
        _code: str,
        output_handler: RuntimeOutputHandler,
    ) -> RuntimeExecutionResult:
        del output_handler
        self.running.set()
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    async def interrupt_session(self, _runtime_session_id: str) -> None:
        self.interrupted.append(_runtime_session_id)

    async def delete_session(self, _runtime_session_id: str) -> None:
        self.deleted.append(_runtime_session_id)


@pytest_asyncio.fixture
async def engine(tmp_path: Path) -> AsyncIterator[AsyncEngine]:
    """A file database: the job and the test write at the same time."""
    test_engine = create_engine(f"sqlite+aiosqlite:///{tmp_path}/lease.db")
    async with test_engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield test_engine
    await test_engine.dispose()


@pytest.mark.parametrize("mode", [OperationMode.SINGLE, OperationMode.MULTI])
async def test_lost_lease_frees_the_slot_before_the_step_ends(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: OperationMode,
) -> None:
    factory = create_session_factory(engine)
    async with factory() as session, session.begin():
        session.add(_target("live", LIVE_ENDPOINT))
    execution = await execution_service.submit(
        _command(f"lease-lost-{mode.value}", mode)
    )
    worker = _worker(engine, tmp_path, monkeypatch)
    monkeypatch.setattr(
        "executor_service.infrastructure.runtime_adapters.JupyterRuntimeDriver",
        EndlessStepDriver,
    )
    EndlessStepDriver.deleted = []
    EndlessStepDriver.interrupted = []
    EndlessStepDriver.running = asyncio.Event()
    cast(Any, worker._lease_heartbeat)._heartbeat_seconds = 0.05

    job = asyncio.create_task(worker._runner.run(execution.id))
    await asyncio.wait_for(EndlessStepDriver.running.wait(), timeout=5)
    # Another Worker recovered the Execution after the lease expired.
    async with factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == execution.id)
            .values(
                lease_owner="other-worker",
                fencing_token=ExecutionORM.fencing_token + 1,
                lease_expires_at=utc_now(),
            )
        )
        row = await session.get(ExecutionORM, execution.id)
        assert row is not None
        new_fence = row.fencing_token

    # Returns long before the Step would; a cancelled job would raise.
    await asyncio.wait_for(job, timeout=5)

    async with factory() as session:
        row = await session.get(ExecutionORM, execution.id)
        handovers = await session.scalar(
            select(func.count()).select_from(ExecutionHandoverORM)
        )
    assert row is not None
    assert row.status == ExecutionStatus.RUNNING
    assert row.lease_owner == "other-worker"
    assert row.fencing_token == new_fence
    assert row.runtime_session_id is not None
    assert row.failure_type is None
    assert handovers == 0
    assert EndlessStepDriver.deleted == []
    assert EndlessStepDriver.interrupted == []


async def _lost_heartbeat() -> None:
    await asyncio.sleep(0)
    raise ExecutionLeaseLostError("fence moved")


async def test_watch_cancels_its_job_with_the_lease_lost_message() -> None:
    async def job() -> str:
        owner = asyncio.current_task()
        assert owner is not None
        watch = ExecutionLeaseWatch(
            asyncio.create_task(_lost_heartbeat()), owner
        )
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError as exc:
            assert watch.lost
            assert LEASE_LOST_CANCEL_MESSAGE in exc.args
            assert watch.release()
            return "released"
        finally:
            await watch.stop()
        return "not cancelled"

    assert await asyncio.wait_for(job(), timeout=2) == "released"


async def test_watch_does_not_swallow_another_cancellation() -> None:
    async def job() -> None:
        owner = asyncio.current_task()
        assert owner is not None

        heartbeat = asyncio.create_task(_lost_heartbeat())
        watch = ExecutionLeaseWatch(heartbeat, owner)
        # A shutdown lands together with the lost lease.
        heartbeat.add_done_callback(lambda _done: owner.cancel())
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            assert watch.lost
            if watch.release():
                return
            raise
        finally:
            await watch.stop()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(job(), timeout=2)


async def test_stopped_watch_ignores_a_later_lost_lease() -> None:
    gate = asyncio.Event()

    async def heartbeat() -> None:
        await gate.wait()
        raise ExecutionLeaseLostError(str(uuid4()))

    async def job() -> bool:
        owner = asyncio.current_task()
        assert owner is not None
        watch = ExecutionLeaseWatch(asyncio.create_task(heartbeat()), owner)
        await watch.stop()
        gate.set()
        await asyncio.sleep(0.01)
        return watch.lost

    assert await job() is False

"""Durable-state admission tests for the Execution Worker."""

import asyncio
from collections.abc import Coroutine
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from executor_service.application.commands import (
    StepSpec,
    SubmitExecutionCommand,
)
from executor_service.application.services import ExecutionService
from executor_service.domain.enums import (
    AttemptStatus,
    ExecutionStatus,
    HandoverReason,
    OperationMode,
    RuntimePool,
    RuntimeTargetStatus,
    TriggerType,
)
from executor_service.domain.models import utc_now
from executor_service.infrastructure.artifacts import ExecutionArtifactManager
from executor_service.infrastructure.db.models import (
    ExecutionAttemptORM,
    ExecutionHandoverORM,
    ExecutionORM,
    RuntimeTargetORM,
)
from executor_service.infrastructure.db.session import create_session_factory
from executor_service.infrastructure.execution_worker import ExecutionWorker
from executor_service.infrastructure.execution_worker.work_admission import (
    WorkAdmissionProcessor,
)
from executor_service.infrastructure.result_storage import (
    FilesystemExecutionResultStore,
)
from executor_service.infrastructure.runtime_adapters import (
    RuntimeAdapterRegistry,
)
from executor_service.infrastructure.runtime_registry import (
    RuntimeTargetRegistry,
)
from executor_service.settings import Settings
from tests.runtime_credentials import runtime_credential_fields


async def test_reconcile_takes_only_free_slots_and_rotates(
    execution_service: ExecutionService,
    engine: AsyncEngine,
) -> None:
    executions = [
        await execution_service.submit(_command(str(index)))
        for index in range(5)
    ]
    cancelling = await execution_service.submit(_command("cancelling"))
    factory = create_session_factory(engine)
    async with factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == executions[-1].id)
            .values(status=ExecutionStatus.FINALIZING)
        )
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == cancelling.id)
            .values(status=ExecutionStatus.CANCEL_REQUESTED)
        )
    seen: list[UUID] = []

    def dispatch(execution_id, coroutine, **kwargs):
        coroutine.close()
        seen.append(execution_id)

    processor = WorkAdmissionProcessor(
        factory,
        Mock(dispatch=dispatch, cancellation_ids=set(), active_job_count=1),
        AsyncMock(),
        AsyncMock(),
        target_selector=Mock(admits=AsyncMock(return_value=True)),
        worker_id="worker-a",
        max_active_jobs=3,
    )
    # Cancellation needs no slot; runs fill the two free ones, oldest first.
    assert await processor.reconcile() == 3
    assert seen == [cancelling.id, executions[0].id, executions[1].id]
    # Blocked heads do not starve later runs: the next pass moves on.
    seen.clear()
    assert await processor.reconcile() == 3
    assert seen == [cancelling.id, executions[2].id, executions[3].id]
    seen.clear()
    # Use the last slot before returning, without preferring the head.
    assert await processor.reconcile() == 3
    assert seen == [cancelling.id, executions[4].id, executions[0].id]
    seen.clear()
    assert await processor.reconcile() == 3
    assert seen[1:] == [executions[1].id, executions[2].id]


async def test_cursor_exact_end_wraps_without_a_poll_or_duplicate(
    execution_service: ExecutionService, engine: AsyncEngine, tmp_path: Path
) -> None:
    first = await execution_service.submit(_command("first"))
    second = await execution_service.submit(_command("second"))
    worker = _worker(engine, tmp_path)
    admission = worker._work_admission
    async with create_session_factory(engine)() as session, session.begin():
        session.add(_target(max_concurrent_executions=4))
        await session.flush()
        assert await admission._next_runs(session, 2) == [first.id, second.id]
        # Both remain eligible. Start at the head in the very next pass.
        assert await admission._next_runs(session, 1) == [first.id]
        # Even a page larger than the entire queue must visit each ID once.
        assert await admission._next_runs(session, 4) == [second.id, first.id]
        assert await admission._next_runs(session, 4) == [first.id, second.id]


async def test_returned_slot_starts_next_run_without_poll_or_submit(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "executor_service.infrastructure.execution_worker.worker"
        ".RECONCILE_INTERVAL_SECONDS",
        3600,
    )
    factory = create_session_factory(engine)
    async with factory() as session, session.begin():
        session.add(_target(max_concurrent_executions=2))
    first = await execution_service.submit(_command("one"))
    second = await execution_service.submit(_command("two"))
    worker = _worker(engine, tmp_path, max_active=1)
    started = asyncio.Queue[UUID]()
    release = asyncio.Event()

    async def run(execution_id: UUID) -> bool:
        assert await worker._claimer.claim(execution_id) is not None
        started.put_nowait(execution_id)
        await release.wait()
        return True

    monkeypatch.setattr(worker._runner, "run", run)
    loop = asyncio.create_task(worker._reconcile_loop())
    try:
        assert await asyncio.wait_for(started.get(), 2) == first.id
        assert worker.active_job_count == 1
        release.set()
        assert await asyncio.wait_for(started.get(), 2) == second.id
    finally:
        release.set()
        loop.cancel()
        await asyncio.gather(loop, return_exceptions=True)
        await worker._dispatcher.wait_idle()


async def test_full_worker_dispatches_only_cancellations(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    caplog: pytest.LogCaptureFixture,
) -> None:
    queued = await execution_service.submit(_command("queued"))
    seen: list[UUID] = []

    def dispatch(execution_id, coroutine, **kwargs):
        coroutine.close()
        seen.append(execution_id)

    dispatcher = Mock(
        dispatch=dispatch, cancellation_ids=set(), active_job_count=3
    )
    processor = WorkAdmissionProcessor(
        create_session_factory(engine),
        dispatcher,
        AsyncMock(),
        AsyncMock(),
        target_selector=Mock(admits=AsyncMock(return_value=True)),
        worker_id="worker-a",
        max_active_jobs=3,
    )
    with caplog.at_level("INFO"):
        assert await processor.reconcile() == 0
        assert await processor.reconcile() == 0
        dispatcher.active_job_count = 2
        assert await processor.reconcile() == 1
    assert seen == [queued.id]
    # A full Worker is logged when it fills and when it frees, not per pass.
    assert [record.getMessage() for record in caplog.records] == [
        "Executor Worker full; new Executions wait "
        "active_job_count=3 max_active=3",
        "Executor Worker has free slots again free_slots=1",
    ]


async def test_cancellation_under_another_live_lease_is_left_to_its_owner(
    execution_service: ExecutionService,
    engine: AsyncEngine,
) -> None:
    others = await execution_service.submit(_command("others"))
    mine = await execution_service.submit(_command("mine"))
    expired = await execution_service.submit(_command("expired"))
    factory = create_session_factory(engine)
    now = utc_now()
    leases = {
        others.id: ("worker-b", now + timedelta(seconds=60)),
        mine.id: ("worker-a", now + timedelta(seconds=60)),
        expired.id: ("worker-b", now - timedelta(seconds=1)),
    }
    async with factory() as session, session.begin():
        for execution_id, (owner, expires_at) in leases.items():
            await session.execute(
                update(ExecutionORM)
                .where(ExecutionORM.id == execution_id)
                .values(
                    status=ExecutionStatus.CANCEL_REQUESTED,
                    lease_owner=owner,
                    lease_expires_at=expires_at,
                )
            )
    seen: list[UUID] = []

    def dispatch(execution_id, coroutine, **kwargs):
        coroutine.close()
        seen.append(execution_id)

    processor = WorkAdmissionProcessor(
        factory,
        Mock(dispatch=dispatch, cancellation_ids=set(), active_job_count=3),
        AsyncMock(),
        AsyncMock(),
        target_selector=Mock(admits=AsyncMock(return_value=True)),
        worker_id="worker-a",
        max_active_jobs=3,
    )
    assert await processor.reconcile() == 2
    assert set(seen) == {mine.id, expired.id}


async def test_released_steps_take_only_free_slots_oldest_first(
    execution_service: ExecutionService,
    engine: AsyncEngine,
) -> None:
    released = [
        await execution_service.submit(_command(f"released-{index}"))
        for index in range(3)
    ]
    queued = await execution_service.submit(_command("queued"))
    factory = create_session_factory(engine)
    now = utc_now()
    async with factory() as session, session.begin():
        for age, execution in enumerate(released):
            await session.execute(
                update(ExecutionORM)
                .where(ExecutionORM.id == execution.id)
                .values(status=ExecutionStatus.RUNNING)
            )
            session.add(
                ExecutionHandoverORM(
                    execution_id=execution.id,
                    reason=HandoverReason.EXECUTOR_SHUTDOWN,
                    paused_since=now - timedelta(seconds=age),
                    created_at=now,
                )
            )
    seen: list[UUID] = []

    def dispatch(execution_id, coroutine, **kwargs):
        coroutine.close()
        seen.append(execution_id)

    processor = WorkAdmissionProcessor(
        factory,
        Mock(dispatch=dispatch, cancellation_ids=set(), active_job_count=1),
        AsyncMock(),
        AsyncMock(),
        target_selector=Mock(admits=AsyncMock(return_value=True)),
        worker_id="worker-a",
        max_active_jobs=3,
    )
    assert await processor.reconcile() == 2
    assert seen == [released[2].id, released[1].id]
    assert queued.id not in seen


def _command(name: str) -> SubmitExecutionCommand:
    return SubmitExecutionCommand(
        idempotency_key=f"work-admission-{name}-{uuid4().hex}",
        operation_mode=OperationMode.SINGLE,
        trigger_type=TriggerType.INTERACTIVE,
        runtime_profile="basic",
        user_id="work-admission-user",
        project_id="work-admission-project",
        session_id="work-admission-session",
        tenant_id="test-tenant",
        steps=(StepSpec(sequence=0, code="print('ok')"),),
    )


async def test_reconcile_dispatches_each_durable_work_state(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queued = await execution_service.submit(_command("queued"))
    finalizing = await execution_service.submit(_command("finalizing"))
    cancelling = await execution_service.submit(_command("cancelling"))
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(_target(max_concurrent_executions=2))
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == finalizing.id)
            .values(status=ExecutionStatus.FINALIZING)
        )
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == cancelling.id)
            .values(status=ExecutionStatus.CANCEL_REQUESTED)
        )

    settings = Settings(runtime_enabled=False, storage_root=tmp_path)
    worker = ExecutionWorker(
        session_factory=session_factory,
        settings=settings,
        registry=RuntimeTargetRegistry(session_factory, settings),
        artifact_manager=ExecutionArtifactManager(session_factory),
        result_store=FilesystemExecutionResultStore(settings.storage_root),
        driver_factory=RuntimeAdapterRegistry(settings),
    )
    dispatched: list[tuple[UUID, bool]] = []

    def record_dispatch(
        execution_id: UUID,
        coroutine: Coroutine[Any, Any, None],
        *,
        replace: bool = False,
    ) -> None:
        coroutine.close()
        dispatched.append((execution_id, replace))

    monkeypatch.setattr(worker._dispatcher, "dispatch", record_dispatch)
    reconciled = await worker._work_admission.reconcile()

    assert reconciled == 3
    assert set(dispatched) == {
        (queued.id, False),
        (finalizing.id, False),
        (cancelling.id, True),
    }


async def test_duplicate_dispatch_keeps_one_active_job(
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _worker(engine, tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()
    invocations = 0

    async def blocking_execution(_execution_id: UUID) -> None:
        nonlocal invocations
        invocations += 1
        started.set()
        await release.wait()

    monkeypatch.setattr(worker._runner, "run", blocking_execution)
    execution_id = uuid4()
    worker._dispatcher.dispatch(execution_id, worker._runner.run(execution_id))
    await started.wait()
    worker._dispatcher.dispatch(execution_id, worker._runner.run(execution_id))
    assert worker.active_job_count == 1
    assert invocations == 1

    release.set()
    await worker._dispatcher.wait_idle()
    await asyncio.sleep(0)
    assert worker.active_job_count == 0


async def test_two_workers_create_only_one_execution_attempt(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    execution = await execution_service.submit(_command("claim-once"))
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(
            RuntimeTargetORM(
                name=f"claim-target-{uuid4().hex}",
                connection_config={"endpoint": "http://127.0.0.1:9"},
                **runtime_credential_fields(),
                pool=RuntimePool.INTERACTIVE,
                status=RuntimeTargetStatus.ACTIVE,
                max_concurrent_executions=2,
                supported_profiles=["basic"],
                enabled=True,
            )
        )
    first_worker = _worker(engine, tmp_path)
    second_worker = _worker(engine, tmp_path)

    assert await first_worker._claimer.claim(execution.id) is not None
    assert await second_worker._claimer.claim(execution.id) is None
    async with session_factory() as session:
        attempts = await session.scalar(
            select(func.count(ExecutionAttemptORM.id)).where(
                ExecutionAttemptORM.execution_id == execution.id,
                ExecutionAttemptORM.status == AttemptStatus.RUNNING,
            )
        )
    assert attempts == 1


def _worker(
    engine: AsyncEngine, tmp_path: Path, *, max_active: int = 20
) -> ExecutionWorker:
    settings = Settings(
        runtime_enabled=False,
        storage_root=tmp_path,
        execution_worker_max_active=max_active,
    )
    session_factory = create_session_factory(engine)
    worker = ExecutionWorker(
        session_factory=session_factory,
        settings=settings,
        registry=RuntimeTargetRegistry(session_factory, settings),
        artifact_manager=ExecutionArtifactManager(session_factory),
        result_store=FilesystemExecutionResultStore(settings.storage_root),
        driver_factory=RuntimeAdapterRegistry(settings),
    )
    # Exercise active-Worker internals without starting background loops.
    worker._dispatcher.set_accepting(True)
    worker._stopped = False
    return worker


def _target(*, max_concurrent_executions: int) -> RuntimeTargetORM:
    return RuntimeTargetORM(
        name=f"admission-target-{uuid4().hex}",
        connection_config={"endpoint": "http://127.0.0.1:9"},
        **runtime_credential_fields(),
        pool=RuntimePool.INTERACTIVE,
        status=RuntimeTargetStatus.ACTIVE,
        max_concurrent_executions=max_concurrent_executions,
        supported_profiles=["basic"],
        enabled=True,
    )


async def test_full_targets_spare_new_runs_a_claim(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(_target(max_concurrent_executions=1))
    running = await execution_service.submit(_command("running"))
    waiting = await execution_service.submit(_command("waiting"))
    retained = await execution_service.submit(_command("retained"))
    worker = _worker(engine, tmp_path)
    # The only slot is taken.
    assert await worker._claimer.claim(running.id) is not None
    dispatched: list[UUID] = []

    def record_dispatch(
        execution_id: UUID,
        coroutine: Coroutine[Any, Any, None],
        *,
        replace: bool = False,
    ) -> None:
        coroutine.close()
        dispatched.append(execution_id)

    monkeypatch.setattr(worker._dispatcher, "dispatch", record_dispatch)

    assert await worker._work_admission.reconcile() == 0
    assert dispatched == []

    # A run that already has a kernel goes to its own Target: not held back.
    async with session_factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == retained.id)
            .values(runtime_session_id="retained-kernel")
        )
    assert await worker._work_admission.reconcile() == 1
    assert dispatched == [retained.id]

    # The slot frees: the next pass offers the waiting run again.
    dispatched.clear()
    async with session_factory() as session, session.begin():
        await session.execute(
            update(ExecutionAttemptORM)
            .where(ExecutionAttemptORM.execution_id == running.id)
            .values(status=AttemptStatus.SUCCEEDED)
        )
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == running.id)
            .values(status=ExecutionStatus.SUCCEEDED)
        )
    assert await worker._work_admission.reconcile() == 2
    assert set(dispatched) == {waiting.id, retained.id}


async def test_reconcile_caps_cancellations_over_multiple_passes(
    execution_service, engine
):
    from executor_service.infrastructure.execution_worker.dispatcher import (
        ExecutionJobDispatcher,
    )

    ids = [
        (await execution_service.submit(_command(str(index)))).id
        for index in range(7)
    ]
    factory = create_session_factory(engine)
    async with factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id.in_(ids))
            .values(status=ExecutionStatus.CANCEL_REQUESTED)
        )
    dispatcher = ExecutionJobDispatcher()
    release = asyncio.Event()
    cancellation = Mock(cancel=lambda _execution_id: release.wait())
    admission = WorkAdmissionProcessor(
        factory,
        dispatcher,
        AsyncMock(),
        cancellation,
        target_selector=Mock(),
        worker_id="worker",
        max_active_jobs=6,
        max_cancellations=2,
    )
    try:
        assert await admission.reconcile() == 2
        assert len(dispatcher.cancellation_ids) == 2
        assert await admission.reconcile() == 0
    finally:
        release.set()
        await dispatcher.wait_idle()

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar
from uuid import uuid4

import pytest
from redis.asyncio import Redis
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from executor_service.application.commands import (
    CreateOperationCommand,
    RetryExecutionCommand,
    StepSpec,
    SubmitExecutionCommand,
)
from executor_service.application.services import ExecutionService
from executor_service.domain.enums import (
    AttemptStatus,
    ExecutionStatus,
    FailureType,
    FinalizedBy,
    OperationMode,
    OperationStatus,
    RetryStrategy,
    RuntimeAbortStatus,
    RuntimePool,
    RuntimeSessionCleanupStatus,
    RuntimeTargetStatus,
    StepStatus,
    TriggerType,
)
from executor_service.domain.errors import InvalidStateTransitionError
from executor_service.domain.models import Execution, utc_now
from executor_service.domain.results import StepResultIdentity
from executor_service.domain.runtime import (
    RuntimeAbortResult,
    RuntimeExecutionError,
    RuntimeExecutionResult,
    RuntimeExecutionTimeoutError,
    RuntimeKernelUsage,
    RuntimeOutputHandler,
    RuntimeOutputLimitExceededError,
    RuntimeResourceMetric,
    RuntimeResourceObservation,
    RuntimeStepUsage,
    RuntimeStorageSnapshot,
)
from executor_service.infrastructure.artifacts import ExecutionArtifactManager
from executor_service.infrastructure.db.models import (
    ExecutionAttemptORM,
    ExecutionEventORM,
    ExecutionOperationORM,
    ExecutionORM,
    ExecutionStepAttemptORM,
    ExecutionStepORM,
    RuntimeTargetORM,
)
from executor_service.infrastructure.db.session import create_session_factory
from executor_service.infrastructure.execution_leases import ExecutionLease
from executor_service.infrastructure.execution_worker import ExecutionWorker
from executor_service.infrastructure.execution_worker.handover import StepRun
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
from tests.runtime_storage_fake import (
    InMemoryRuntimeStorage,
    error_record,
    stream_record,
)


class AnySession(frozenset[str]):
    """A kernel list that holds every session."""

    def __contains__(self, _item: object) -> bool:
        return True


class FakeJupyterGateway:
    session_exists_result = True
    deleted: ClassVar[list[str]] = []
    interrupted: ClassVar[list[str]] = []

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    async def close(self) -> None:
        pass

    async def session_exists(self, _runtime_session_id: str) -> bool:
        return self.session_exists_result

    async def list_session_ids(self) -> frozenset[str]:
        return AnySession() if self.session_exists_result else frozenset()

    async def interrupt_session(self, runtime_session_id: str) -> None:
        self.interrupted.append(runtime_session_id)

    async def delete_session(self, runtime_session_id: str) -> None:
        self.deleted.append(runtime_session_id)


class RecordingMultiDriver(InMemoryRuntimeStorage):
    executed: ClassVar[list[str]] = []
    fail_code: ClassVar[str | None] = None
    slow_code: ClassVar[str | None] = None
    limit_code: ClassVar[str | None] = None
    abort_status: ClassVar[RuntimeAbortStatus] = (
        RuntimeAbortStatus.IDLE_CONFIRMED
    )
    deleted: ClassVar[list[str]] = []
    delete_fails: ClassVar[bool] = False

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    async def close(self) -> None:
        pass

    async def status(self) -> dict[str, Any]:
        return {"status": "ok"}

    async def supported_profiles(self) -> list[str]:
        return ["basic"]

    async def resource_status(self) -> RuntimeResourceObservation:
        empty = RuntimeResourceMetric(
            used=None,
            capacity=None,
            utilization=None,
            source=None,
            estimated=None,
        )
        return RuntimeResourceObservation(
            process_count=None,
            cpu=empty,
            memory=empty,
        )

    async def kernel_usage(self) -> tuple[RuntimeKernelUsage, ...]:
        return ()

    async def session_last_activity(self, session_id: str) -> datetime | None:
        del session_id
        return None

    async def start_session(self, profile: str, working_directory: str) -> str:
        del profile, working_directory
        return "operation-kernel"

    async def delete_session(self, session_id: str) -> None:
        self.deleted.append(session_id)
        if self.delete_fails:
            raise RuntimeError("expected delete failure")

    async def interrupt_session(self, session_id: str) -> None:
        del session_id

    async def abort_session(
        self, session_id: str, timeout_seconds: float
    ) -> RuntimeAbortResult:
        del session_id, timeout_seconds
        return RuntimeAbortResult(self.abort_status)

    async def session_exists(self, session_id: str) -> bool:
        del session_id
        return True

    async def list_session_ids(self) -> frozenset[str]:
        return AnySession()

    async def run_code(
        self,
        session_id: str,
        code: str,
        output_handler: RuntimeOutputHandler,
    ) -> RuntimeExecutionResult:
        del session_id
        self.executed.append(code)
        if code == self.slow_code:
            await asyncio.sleep(2)
        if code == self.limit_code:
            raise RuntimeOutputLimitExceededError(1048576)
        # Each Step reports its own measurement: its code length in MiB.
        usage = RuntimeStepUsage(
            peak_memory_bytes=len(code) << 20, cpu_seconds=0.5
        )
        if code == self.fail_code:
            await output_handler(error_record("RuntimeError", "expected"))
            error = RuntimeExecutionError("expected operation failure")
            error.usage = usage
            raise error
        await output_handler(stream_record(f"{code}\n"))
        return RuntimeExecutionResult(
            execution_count=len(self.executed), usage=usage
        )


class SlowExecutionDriver(RecordingMultiDriver):
    async def run_code(
        self,
        session_id: str,
        code: str,
        output_handler: RuntimeOutputHandler,
    ) -> RuntimeExecutionResult:
        del session_id, code, output_handler
        await asyncio.sleep(2)
        return RuntimeExecutionResult(execution_count=1)


def _step_run(*, submitted: bool = False) -> StepRun:
    return StepRun(
        sequence=0,
        request_id=uuid4(),
        submitted=submitted,
        artifact_baseline=RuntimeStorageSnapshot(files=(), manifest_size=0),
    )


def _patch_runtime_driver(
    monkeypatch: pytest.MonkeyPatch, driver_type: type[Any]
) -> None:
    monkeypatch.setattr(
        "executor_service.infrastructure.runtime_adapters.JupyterRuntimeDriver",
        driver_type,
    )


def _multi_command(key: str) -> SubmitExecutionCommand:
    code = "value = 1"
    return SubmitExecutionCommand(
        idempotency_key=key,
        operation_mode=OperationMode.MULTI,
        operation_wait_timeout_seconds=3600,
        trigger_type=TriggerType.INTERACTIVE,
        runtime_profile="basic",
        user_id="lifecycle-user",
        project_id="lifecycle-project",
        session_id="lifecycle-session",
        tenant_id="test-tenant",
        steps=(
            StepSpec(
                sequence=0,
                code=code,
                tool_name="initialize",
            ),
        ),
    )


async def _make_waiting(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    key: str,
    *,
    wait_expired: bool = False,
    execution_expired: bool = False,
    server_enabled: bool = True,
    operation_status: OperationStatus = OperationStatus.SUCCEEDED,
    operation_failure_type: FailureType | None = None,
) -> tuple[Execution, ExecutionAttemptORM]:
    execution = await execution_service.submit(_multi_command(key))
    now = utc_now()
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        target = RuntimeTargetORM(
            name=f"target-{key}",
            connection_config={"endpoint": f"http://fake-jupyter-{key}"},
            **runtime_credential_fields(),
            pool=RuntimePool.INTERACTIVE,
            status=(
                RuntimeTargetStatus.ACTIVE
                if server_enabled
                else RuntimeTargetStatus.OFFLINE
            ),
            max_concurrent_executions=2,
            supported_profiles=["basic"],
            enabled=server_enabled,
        )
        session.add(target)
        await session.flush()
        attempt = ExecutionAttemptORM(
            execution_id=execution.id,
            attempt_number=1,
            runtime_target_id=target.id,
            runtime_session_id=f"kernel-{key}",
            status=AttemptStatus.WAITING,
            lease_owner=None,
            lease_expires_at=None,
            heartbeat_at=now,
            started_at=now - timedelta(minutes=1),
        )
        session.add(attempt)
        await session.flush()
        session.add(
            ExecutionStepAttemptORM(
                execution_id=execution.id,
                execution_attempt_id=attempt.id,
                execution_step_id=execution.steps[0].id,
                sequence=0,
                tool_name="initialize",
                input_parameters={},
                status=StepStatus.SUCCEEDED,
                started_at=now - timedelta(minutes=1),
                finished_at=now,
            )
        )
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == execution.id)
            .values(
                status=ExecutionStatus.WAITING_FOR_OPERATION,
                runtime_target_id=target.id,
                runtime_session_id=attempt.runtime_session_id,
                started_at=now - timedelta(minutes=1),
                operation_wait_expires_at=(
                    now - timedelta(seconds=1)
                    if wait_expired
                    else now + timedelta(hours=1)
                ),
                execution_expires_at=(
                    now - timedelta(seconds=1)
                    if execution_expired
                    else now + timedelta(days=1)
                ),
                version=2,
            )
        )
        await session.execute(
            update(ExecutionStepORM)
            .where(ExecutionStepORM.id == execution.steps[0].id)
            .values(
                status=(
                    StepStatus.SUCCEEDED
                    if operation_status == OperationStatus.SUCCEEDED
                    else StepStatus.FAILED
                ),
                finished_at=now,
            )
        )
        await session.execute(
            update(ExecutionOperationORM)
            .where(ExecutionOperationORM.execution_id == execution.id)
            .values(
                status=operation_status,
                failure_type=operation_failure_type,
                error_message=(
                    None
                    if operation_status == OperationStatus.SUCCEEDED
                    else "Step exceeded its timeout."
                ),
                finished_at=now,
            )
        )
    return execution, attempt


def _worker(
    engine: AsyncEngine, tmp_path: Path
) -> tuple[ExecutionWorker, Redis]:
    settings = Settings(
        runtime_enabled=False,
        storage_root=tmp_path,
        execution_lease_seconds=30,
        execution_heartbeat_seconds=5,
        jupyter_request_timeout_seconds=0.1,
    )
    session_factory = create_session_factory(engine)
    redis = Redis.from_url("redis://127.0.0.1:6379/15", decode_responses=True)
    registry = RuntimeTargetRegistry(session_factory, settings)
    worker = ExecutionWorker(
        session_factory=session_factory,
        settings=settings,
        registry=registry,
        artifact_manager=ExecutionArtifactManager(session_factory),
        result_store=FilesystemExecutionResultStore(settings.storage_root),
        driver_factory=RuntimeAdapterRegistry(settings),
    )
    return worker, redis


async def test_runtime_step_enforces_operation_and_step_timeouts(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    command = replace(
        _multi_command("runtime-timeout-contract"),
        operation_timeout_seconds=1,
        steps=(StepSpec(0, "slow()", step_timeout_seconds=1),),
    )
    execution = await execution_service.submit(command)
    operation_id = execution.active_operation_id
    assert operation_id is not None
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(ExecutionOperationORM)
            .where(ExecutionOperationORM.id == operation_id)
            .values(started_at=utc_now() - timedelta(seconds=2))
        )

    worker, redis = _worker(engine, tmp_path)
    try:
        step = execution.steps[0]
        source_reference = await worker._result_store.snapshot_source(
            execution.id,
            operation_id,
            step.id,
            "slow()",
        )
        result_identity = StepResultIdentity(
            execution_id=execution.id,
            operation_id=operation_id,
            step_id=step.id,
            sequence=0,
            execution_attempt_id=uuid4(),
            fencing_token=1,
        )
        with pytest.raises(RuntimeExecutionTimeoutError) as operation_error:
            await worker._step_executor.execute(
                RecordingMultiDriver(),
                "runtime-session",
                "slow()",
                run=_step_run(),
                result_identity=result_identity,
                source_reference=source_reference,
                lease=ExecutionLease(
                    execution.id,
                    result_identity.execution_attempt_id,
                    "test",
                    1,
                ),
            )
        assert operation_error.value.scope == "Operation"

        async with session_factory() as session, session.begin():
            await session.execute(
                update(ExecutionOperationORM)
                .where(ExecutionOperationORM.id == operation_id)
                .values(operation_timeout_seconds=None, started_at=utc_now())
            )
        submitted = _step_run(submitted=True)
        SlowExecutionDriver.submitted[submitted.request_id] = "slow()"
        with pytest.raises(RuntimeExecutionTimeoutError) as step_error:
            await worker._step_executor.execute(
                SlowExecutionDriver(),
                "runtime-session",
                "slow()",
                run=submitted,
                result_identity=result_identity,
                source_reference=source_reference,
                lease=ExecutionLease(
                    execution.id,
                    result_identity.execution_attempt_id,
                    "test",
                    1,
                ),
            )
        assert step_error.value.scope == "Step"
    finally:
        await redis.aclose()


@pytest.fixture(autouse=True)
def _reset_fake_gateway() -> None:
    RecordingMultiDriver.reset_storage()
    FakeJupyterGateway.session_exists_result = True
    FakeJupyterGateway.deleted = []
    FakeJupyterGateway.interrupted = []
    RecordingMultiDriver.executed = []
    RecordingMultiDriver.fail_code = None
    RecordingMultiDriver.slow_code = None
    RecordingMultiDriver.limit_code = None
    RecordingMultiDriver.abort_status = RuntimeAbortStatus.IDLE_CONFIRMED
    RecordingMultiDriver.deleted = []
    RecordingMultiDriver.delete_fails = False


@pytest.mark.parametrize(
    ("fail_code", "expected_status", "expected_steps"),
    [
        (
            None,
            OperationStatus.SUCCEEDED,
            [StepStatus.SUCCEEDED, StepStatus.SUCCEEDED, StepStatus.SUCCEEDED],
        ),
        (
            "raise expected",
            OperationStatus.FAILED,
            [StepStatus.SUCCEEDED, StepStatus.FAILED, StepStatus.SKIPPED],
        ),
    ],
)
async def test_multi_operation_executes_submitted_steps_until_boundary(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_code: str | None,
    expected_status: OperationStatus,
    expected_steps: list[StepStatus],
) -> None:
    command = _multi_command(f"operation-{expected_status.value.lower()}")
    command = replace(
        command,
        steps=(
            StepSpec(0, "first"),
            StepSpec(1, "raise expected"),
            StepSpec(2, "third"),
        ),
    )
    execution = await execution_service.submit(command)
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(
            RuntimeTargetORM(
                name=f"operation-target-{expected_status.value.lower()}",
                connection_config={"endpoint": "http://operation.invalid"},
                **runtime_credential_fields(),
                pool=RuntimePool.INTERACTIVE,
                status=RuntimeTargetStatus.ACTIVE,
                max_concurrent_executions=1,
                supported_profiles=["basic"],
                enabled=True,
            )
        )
    RecordingMultiDriver.fail_code = fail_code
    _patch_runtime_driver(monkeypatch, RecordingMultiDriver)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._runner.run(execution.id)
    finally:
        await redis.aclose()

    async with session_factory() as session:
        row = await session.get(ExecutionORM, execution.id)
        operation = await session.get(
            ExecutionOperationORM, execution.active_operation_id
        )
        steps = list(
            await session.scalars(
                select(ExecutionStepORM)
                .where(ExecutionStepORM.execution_id == execution.id)
                .order_by(ExecutionStepORM.sequence)
            )
        )
        events = list(
            await session.scalars(
                select(ExecutionEventORM).where(
                    ExecutionEventORM.execution_id == execution.id,
                    ExecutionEventORM.event_type
                    == "execution.operation_completed",
                    ExecutionEventORM.payload["status"].as_string()
                    == expected_status.value,
                )
            )
        )
        step_result_events = list(
            await session.scalars(
                select(ExecutionEventORM)
                .where(
                    ExecutionEventORM.execution_id == execution.id,
                    ExecutionEventORM.event_type == "execution.step_completed",
                )
                .order_by(ExecutionEventORM.created_at)
            )
        )
        ordered_event_types = list(
            await session.scalars(
                select(ExecutionEventORM.event_type)
                .where(ExecutionEventORM.execution_id == execution.id)
                .order_by(ExecutionEventORM.created_at, ExecutionEventORM.id)
            )
        )
    assert row is not None and operation is not None
    assert row.status == ExecutionStatus.WAITING_FOR_OPERATION, (
        row.error_message
    )
    assert operation.status == expected_status
    assert [step.status for step in steps] == expected_steps
    assert RecordingMultiDriver.executed == (
        ["first", "raise expected", "third"]
        if fail_code is None
        else ["first", "raise expected"]
    )
    notebook_path = next(iter(RecordingMultiDriver.notebooks))
    notebook = RecordingMultiDriver.notebooks[notebook_path]
    assert [cell["source"] for cell in notebook["cells"]] == [
        "first",
        "raise expected",
        "third",
    ]
    assert [cell["execution_count"] for cell in notebook["cells"]] == (
        [1, 2, 3] if fail_code is None else [1, None, None]
    )
    assert [bool(cell["outputs"]) for cell in notebook["cells"]] == (
        [True, True, True] if fail_code is None else [True, True, False]
    )
    assert len(events) == 1
    assert events[0].payload["operation"]["id"] == str(operation.id)
    assert len(step_result_events) == (3 if fail_code is None else 2)
    assert [
        event.payload["step"]["sequence"] for event in step_result_events
    ] == list(range(len(step_result_events)))
    for index, event in enumerate(step_result_events, start=1):
        assert event.payload["operation"]["id"] == str(operation.id)
        assert event.payload["step"]["id"] == str(steps[index - 1].id)
        result_ref = event.payload["result_ref"]
        assert result_ref["storage"] == "SHARED_PV"
        assert result_ref["relative_path"].startswith("executor/executions/")
        assert len(result_ref["checksum_sha256"]) == 64
        assert result_ref["size_bytes"] > 0
        assert event.payload["attempt"]["id"] == str(
            operation.execution_attempt_id
        )
        assert "outputs" not in event.payload
        assert "content" not in event.payload
        assert "base64" not in str(event.payload).lower()
        assert event.payload["output_summary"]["count"] > 0
        assert event.payload["usage"] == {
            "peak_memory_bytes": (
                len(RecordingMultiDriver.executed[index - 1]) << 20
            ),
            "cpu_seconds": 0.5,
        }
    async with session_factory() as session:
        step_attempts = list(
            await session.scalars(
                select(ExecutionStepAttemptORM)
                .where(ExecutionStepAttemptORM.execution_id == execution.id)
                .order_by(ExecutionStepAttemptORM.sequence)
            )
        )
    measured = [
        (attempt.peak_memory_bytes, attempt.cpu_seconds)
        for attempt in step_attempts
        if attempt.status != StepStatus.SKIPPED
    ]
    assert measured == [
        (len(code) << 20, 0.5) for code in RecordingMultiDriver.executed
    ]
    result_positions = [
        index
        for index, event_type in enumerate(ordered_event_types)
        if event_type == "execution.step_completed"
    ]
    assert max(result_positions) < ordered_event_types.index(
        "execution.operation_completed"
    )


@pytest.mark.parametrize(
    (
        "abort_status",
        "delete_fails",
        "expected_execution_status",
        "expected_abort_status",
        "expected_cleanup_status",
    ),
    [
        (
            RuntimeAbortStatus.IDLE_CONFIRMED,
            False,
            ExecutionStatus.WAITING_FOR_OPERATION,
            RuntimeAbortStatus.IDLE_CONFIRMED,
            RuntimeSessionCleanupStatus.NOT_REQUIRED,
        ),
        (
            RuntimeAbortStatus.FAILED,
            False,
            ExecutionStatus.FAILED,
            RuntimeAbortStatus.SESSION_DELETED,
            RuntimeSessionCleanupStatus.SUCCEEDED,
        ),
        (
            RuntimeAbortStatus.FAILED,
            True,
            ExecutionStatus.FAILED,
            RuntimeAbortStatus.FAILED,
            RuntimeSessionCleanupStatus.FAILED,
        ),
    ],
)
async def test_multi_timeout_requires_confirmed_abort_before_transition(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    abort_status: RuntimeAbortStatus,
    delete_fails: bool,
    expected_execution_status: ExecutionStatus,
    expected_abort_status: RuntimeAbortStatus,
    expected_cleanup_status: RuntimeSessionCleanupStatus,
) -> None:
    command = replace(
        _multi_command(f"timeout-{abort_status.value.lower()}-{delete_fails}"),
        steps=(
            StepSpec(
                0,
                "slow-timeout",
                step_timeout_seconds=1,
            ),
        ),
    )
    execution = await execution_service.submit(command)
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(
            RuntimeTargetORM(
                name=f"timeout-target-{abort_status.value}-{delete_fails}",
                connection_config={"endpoint": "http://timeout.invalid"},
                **runtime_credential_fields(),
                pool=RuntimePool.INTERACTIVE,
                status=RuntimeTargetStatus.ACTIVE,
                max_concurrent_executions=1,
                supported_profiles=["basic"],
                enabled=True,
            )
        )
    RecordingMultiDriver.slow_code = "slow-timeout"
    RecordingMultiDriver.abort_status = abort_status
    RecordingMultiDriver.delete_fails = delete_fails
    _patch_runtime_driver(monkeypatch, RecordingMultiDriver)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._runner.run(execution.id)
    finally:
        await redis.aclose()

    async with session_factory() as session:
        row = await session.get(ExecutionORM, execution.id)
        operation = await session.get(
            ExecutionOperationORM, execution.active_operation_id
        )
        step = await session.scalar(
            select(ExecutionStepORM).where(
                ExecutionStepORM.execution_id == execution.id
            )
        )
        abort_events = list(
            await session.scalars(
                select(ExecutionEventORM)
                .where(
                    ExecutionEventORM.execution_id == execution.id,
                    ExecutionEventORM.event_type.like(
                        "execution.runtime_abort_%"
                    ),
                )
                .order_by(ExecutionEventORM.created_at, ExecutionEventORM.id)
            )
        )
    assert row is not None and operation is not None and step is not None
    assert row.status == expected_execution_status, row.error_message
    assert row.runtime_abort_status == expected_abort_status, row.error_message
    assert row.runtime_session_cleanup_status == expected_cleanup_status
    assert operation.status == OperationStatus.FAILED
    assert step.status == StepStatus.FAILED
    assert abort_events == []
    assert RecordingMultiDriver.deleted == (
        []
        if abort_status == RuntimeAbortStatus.IDLE_CONFIRMED
        else ["operation-kernel"]
    )


async def test_multi_output_limit_waits_for_correction_after_safe_abort(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = replace(
        _multi_command("multi-output-limit"),
        steps=(StepSpec(0, "oversized-output"),),
    )
    execution = await execution_service.submit(command)
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(
            RuntimeTargetORM(
                name="multi-output-limit-target",
                connection_config={"endpoint": "http://limit.invalid"},
                **runtime_credential_fields(),
                pool=RuntimePool.INTERACTIVE,
                status=RuntimeTargetStatus.ACTIVE,
                max_concurrent_executions=1,
                supported_profiles=["basic"],
                enabled=True,
            )
        )
    RecordingMultiDriver.limit_code = "oversized-output"
    _patch_runtime_driver(monkeypatch, RecordingMultiDriver)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._runner.run(execution.id)
    finally:
        await redis.aclose()

    async with session_factory() as session:
        row = await session.get(ExecutionORM, execution.id)
        operation = await session.get(
            ExecutionOperationORM, execution.active_operation_id
        )
        step = await session.scalar(
            select(ExecutionStepORM).where(
                ExecutionStepORM.execution_id == execution.id
            )
        )
        event_types = set(
            await session.scalars(
                select(ExecutionEventORM.event_type).where(
                    ExecutionEventORM.execution_id == execution.id
                )
            )
        )

    assert row is not None and operation is not None and step is not None
    assert row.status == ExecutionStatus.WAITING_FOR_OPERATION
    assert row.failure_type == FailureType.OUTPUT_LIMIT_EXCEEDED
    assert row.runtime_abort_status == RuntimeAbortStatus.IDLE_CONFIRMED
    assert operation.status == OperationStatus.FAILED
    assert step.status == StepStatus.FAILED
    assert step.result_complete is False
    assert {
        "execution.step_completed",
        "execution.operation_completed",
    }.issubset(event_types)


@pytest.mark.parametrize(
    (
        "abort_status",
        "delete_fails",
        "expected_abort_status",
        "expected_cleanup_status",
        "expected_retry_strategy",
        "retains_session",
    ),
    [
        (
            RuntimeAbortStatus.IDLE_CONFIRMED,
            False,
            RuntimeAbortStatus.IDLE_CONFIRMED,
            RuntimeSessionCleanupStatus.NOT_REQUIRED,
            RetryStrategy.FROM_FAILED_STEP,
            True,
        ),
        (
            RuntimeAbortStatus.FAILED,
            False,
            RuntimeAbortStatus.SESSION_DELETED,
            RuntimeSessionCleanupStatus.SUCCEEDED,
            RetryStrategy.FROM_START,
            False,
        ),
        (
            RuntimeAbortStatus.FAILED,
            True,
            RuntimeAbortStatus.FAILED,
            RuntimeSessionCleanupStatus.FAILED,
            RetryStrategy.FROM_START,
            True,
        ),
    ],
)
async def test_single_timeout_controls_retry_and_session_reuse(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    abort_status: RuntimeAbortStatus,
    delete_fails: bool,
    expected_abort_status: RuntimeAbortStatus,
    expected_cleanup_status: RuntimeSessionCleanupStatus,
    expected_retry_strategy: RetryStrategy,
    retains_session: bool,
) -> None:
    command = replace(
        _multi_command(
            f"single-timeout-{abort_status.value.lower()}-{delete_fails}"
        ),
        operation_mode=OperationMode.SINGLE,
        operation_wait_timeout_seconds=None,
        steps=(
            StepSpec(
                0,
                "single-slow-timeout",
                step_timeout_seconds=1,
            ),
        ),
    )
    execution = await execution_service.submit(command)
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(
            RuntimeTargetORM(
                name=(
                    "single-timeout-target-"
                    f"{abort_status.value}-{delete_fails}"
                ),
                connection_config={"endpoint": "http://timeout.invalid"},
                **runtime_credential_fields(),
                pool=RuntimePool.INTERACTIVE,
                status=RuntimeTargetStatus.ACTIVE,
                max_concurrent_executions=1,
                supported_profiles=["basic"],
                enabled=True,
            )
        )
    RecordingMultiDriver.slow_code = "single-slow-timeout"
    RecordingMultiDriver.abort_status = abort_status
    RecordingMultiDriver.delete_fails = delete_fails
    _patch_runtime_driver(monkeypatch, RecordingMultiDriver)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._runner.run(execution.id)
    finally:
        await redis.aclose()

    async with session_factory() as session:
        row = await session.get(ExecutionORM, execution.id)
        attempt = await session.scalar(
            select(ExecutionAttemptORM).where(
                ExecutionAttemptORM.execution_id == execution.id
            )
        )
    assert row is not None and attempt is not None
    assert row.status == ExecutionStatus.FAILED
    assert row.failure_type == FailureType.STEP_TIMEOUT
    assert row.runtime_abort_status == expected_abort_status
    assert attempt.runtime_abort_status == expected_abort_status
    assert row.runtime_session_cleanup_status == expected_cleanup_status
    assert row.retry_strategy == expected_retry_strategy
    assert (row.runtime_session_id is not None) is retains_session

    if expected_cleanup_status == RuntimeSessionCleanupStatus.FAILED:
        with pytest.raises(
            InvalidStateTransitionError,
            match="unresolved abandoned Runtime session cleanup",
        ):
            await execution_service.retry(
                RetryExecutionCommand(
                    execution_id=execution.id,
                    idempotency_key=f"retry-blocked-{execution.id}",
                )
            )


async def test_multi_correction_resets_resolved_abort_state(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution = await execution_service.submit(
        replace(
            _multi_command("timeout-correction-reset"),
            steps=(
                StepSpec(
                    0,
                    "slow-before-correction",
                    step_timeout_seconds=1,
                ),
            ),
        )
    )
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(
            RuntimeTargetORM(
                name="timeout-correction-target",
                connection_config={"endpoint": "http://timeout.invalid"},
                **runtime_credential_fields(),
                pool=RuntimePool.INTERACTIVE,
                status=RuntimeTargetStatus.ACTIVE,
                max_concurrent_executions=1,
                supported_profiles=["basic"],
                enabled=True,
            )
        )
    RecordingMultiDriver.slow_code = "slow-before-correction"
    _patch_runtime_driver(monkeypatch, RecordingMultiDriver)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._runner.run(execution.id)
        async with session_factory() as session:
            timed_out = await session.get(ExecutionORM, execution.id)
        assert timed_out is not None
        assert timed_out.status == ExecutionStatus.WAITING_FOR_OPERATION
        assert (
            timed_out.runtime_abort_status == RuntimeAbortStatus.IDLE_CONFIRMED
        )

        await execution_service.create_operation_result(
            CreateOperationCommand(
                execution_id=execution.id,
                idempotency_key=f"timeout-correction-{execution.id}",
                expected_version=timed_out.version,
                steps=(StepSpec(1, "corrected = True"),),
            )
        )
        RecordingMultiDriver.slow_code = None
        await worker._runner.run(execution.id)
    finally:
        await redis.aclose()

    async with session_factory() as session:
        corrected = await session.get(ExecutionORM, execution.id)
        attempt = await session.scalar(
            select(ExecutionAttemptORM).where(
                ExecutionAttemptORM.execution_id == execution.id
            )
        )
    assert corrected is not None and attempt is not None
    assert corrected.status == ExecutionStatus.WAITING_FOR_OPERATION
    assert corrected.failure_type is None
    assert corrected.runtime_abort_status == RuntimeAbortStatus.NOT_REQUIRED
    assert attempt.failure_type is None
    assert attempt.runtime_abort_status == RuntimeAbortStatus.NOT_REQUIRED


async def test_expired_multi_wait_after_success_finalizes_execution(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution, _ = await _make_waiting(
        execution_service, engine, "wait-finalize", wait_expired=True
    )
    _patch_runtime_driver(monkeypatch, FakeJupyterGateway)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._multi_lifecycle.audit()
        await worker._multi_lifecycle.audit()
    finally:
        await redis.aclose()

    async with create_session_factory(engine)() as session:
        row = await session.get(ExecutionORM, execution.id)
    assert row is not None
    # The state a finalize call leaves; a Worker completes it SUCCEEDED.
    assert row.status == ExecutionStatus.FINALIZING
    assert row.finalization_requested is True
    assert row.finalized_by == FinalizedBy.WAIT_TIMEOUT
    assert row.operation_wait_expires_at is None
    assert row.failure_type is None
    assert row.runtime_session_id == "kernel-wait-finalize"
    assert FakeJupyterGateway.deleted == []


async def test_expired_multi_wait_fails_and_cleans_kernel_once(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution, _ = await _make_waiting(
        execution_service,
        engine,
        "wait-timeout",
        wait_expired=True,
        operation_status=OperationStatus.FAILED,
        operation_failure_type=FailureType.STEP_TIMEOUT,
    )
    _patch_runtime_driver(monkeypatch, FakeJupyterGateway)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._multi_lifecycle.audit()
        await worker._multi_lifecycle.audit()
    finally:
        await redis.aclose()

    session_factory = create_session_factory(engine)
    async with session_factory() as session:
        row = await session.get(ExecutionORM, execution.id)
        attempt = await session.scalar(
            select(ExecutionAttemptORM).where(
                ExecutionAttemptORM.execution_id == execution.id
            )
        )
        failed_events = await session.scalar(
            select(func.count(ExecutionEventORM.id)).where(
                ExecutionEventORM.execution_id == execution.id,
                ExecutionEventORM.event_type == "execution.completed",
                ExecutionEventORM.payload["status"].as_string() == "FAILED",
                ExecutionEventORM.payload["finalized_by"].as_string()
                == "WAIT_TIMEOUT",
            )
        )
    assert row is not None and attempt is not None
    assert row.status == ExecutionStatus.FAILED
    # The last Operation's failure, not the wait, is why it failed.
    assert row.failure_type == FailureType.STEP_TIMEOUT
    assert row.finalized_by == FinalizedBy.WAIT_TIMEOUT
    assert row.error_message is not None
    assert "Step exceeded its timeout." in row.error_message
    assert row.runtime_session_id is None
    assert (
        row.runtime_session_cleanup_status
        == RuntimeSessionCleanupStatus.SUCCEEDED
    )
    assert attempt.status == AttemptStatus.FAILED
    assert failed_events == 1
    assert FakeJupyterGateway.deleted == ["kernel-wait-timeout"]
    with pytest.raises(InvalidStateTransitionError):
        await execution_service.create_operation(
            CreateOperationCommand(
                execution_id=execution.id,
                idempotency_key="continue-after-timeout",
                expected_version=row.version,
                steps=(
                    StepSpec(
                        sequence=1,
                        code="print('too late')",
                    ),
                ),
            )
        )


async def test_restart_audit_detects_missing_kernel_without_cleanup(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution, _ = await _make_waiting(
        execution_service, engine, "kernel-lost"
    )
    FakeJupyterGateway.session_exists_result = False
    _patch_runtime_driver(monkeypatch, FakeJupyterGateway)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._multi_lifecycle.audit()
    finally:
        await redis.aclose()

    async with create_session_factory(engine)() as session:
        row = await session.get(ExecutionORM, execution.id)
    assert row is not None
    assert row.status == ExecutionStatus.FAILED
    assert row.failure_type == FailureType.RUNTIME_SESSION_LOST
    assert row.runtime_session_id is None
    assert (
        row.runtime_session_cleanup_status
        == RuntimeSessionCleanupStatus.NOT_REQUIRED
    )
    assert FakeJupyterGateway.deleted == []


async def test_disabled_target_fails_waiting_execution(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution, _ = await _make_waiting(
        execution_service, engine, "target-disabled", server_enabled=False
    )
    _patch_runtime_driver(monkeypatch, FakeJupyterGateway)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._multi_lifecycle.audit()
    finally:
        await redis.aclose()

    async with create_session_factory(engine)() as session:
        row = await session.get(ExecutionORM, execution.id)
    assert row is not None
    assert row.status == ExecutionStatus.FAILED
    assert row.failure_type == FailureType.RUNTIME_UNAVAILABLE
    assert (
        row.runtime_session_cleanup_status
        == RuntimeSessionCleanupStatus.SUCCEEDED
    )


async def test_execution_deadline_precedes_step_wait_deadline(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution, _ = await _make_waiting(
        execution_service,
        engine,
        "execution-timeout",
        wait_expired=True,
        execution_expired=True,
    )
    _patch_runtime_driver(monkeypatch, FakeJupyterGateway)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._multi_lifecycle.audit()
    finally:
        await redis.aclose()

    async with create_session_factory(engine)() as session:
        row = await session.get(ExecutionORM, execution.id)
    assert row is not None
    # A successful last Operation is finalized even at the maximum runtime,
    # and the expiry scan leaves that finalization alone.
    assert row.status == ExecutionStatus.FINALIZING
    assert row.finalized_by == FinalizedBy.MAX_RUNTIME


async def test_stuck_max_runtime_finalization_fails_after_grace(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution, _ = await _make_waiting(
        execution_service, engine, "finalize-stuck"
    )
    now = utc_now()
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == execution.id)
            .values(
                status=ExecutionStatus.FINALIZING,
                finalization_requested=True,
                finalized_by=FinalizedBy.MAX_RUNTIME,
                operation_wait_expires_at=None,
                execution_expires_at=now - timedelta(days=2),
            )
        )
    _patch_runtime_driver(monkeypatch, FakeJupyterGateway)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._multi_lifecycle.audit()
        if worker.active_job_count:
            await worker._dispatcher.wait_idle()
    finally:
        await redis.aclose()

    async with session_factory() as session:
        row = await session.get(ExecutionORM, execution.id)
    assert row is not None
    assert row.status == ExecutionStatus.FAILED
    assert row.failure_type == FailureType.EXECUTION_TIMEOUT
    assert row.finalized_by == FinalizedBy.MAX_RUNTIME
    assert FakeJupyterGateway.deleted == ["kernel-finalize-stuck"]


async def test_never_claimed_execution_fails_after_queue_timeout(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    stale = await execution_service.submit(_multi_command("queue-stale"))
    fresh = await execution_service.submit(_multi_command("queue-fresh"))
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == stale.id)
            .values(created_at=utc_now() - timedelta(days=1, seconds=1))
        )
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._multi_lifecycle.audit()
    finally:
        await redis.aclose()

    async with session_factory() as session:
        stale_row = await session.get(ExecutionORM, stale.id)
        fresh_row = await session.get(ExecutionORM, fresh.id)
        operation = await session.scalar(
            select(ExecutionOperationORM).where(
                ExecutionOperationORM.execution_id == stale.id
            )
        )
        step = await session.scalar(
            select(ExecutionStepORM).where(
                ExecutionStepORM.execution_id == stale.id
            )
        )
        completed = await session.scalar(
            select(func.count(ExecutionEventORM.id)).where(
                ExecutionEventORM.execution_id == stale.id,
                ExecutionEventORM.event_type == "execution.completed",
            )
        )
    assert stale_row is not None and fresh_row is not None
    assert operation is not None and step is not None
    assert stale_row.status == ExecutionStatus.FAILED
    assert stale_row.failure_type == FailureType.QUEUE_TIMEOUT
    assert stale_row.finalized_by is None
    assert operation.status == OperationStatus.FAILED
    assert operation.failure_type == FailureType.QUEUE_TIMEOUT
    assert step.status == StepStatus.SKIPPED
    assert completed == 1
    assert fresh_row.status == ExecutionStatus.QUEUED


async def test_running_execution_deadline_requests_cancel_and_reclaims_kernel(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution, _ = await _make_waiting(
        execution_service, engine, "running-timeout"
    )
    now = utc_now()
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == execution.id)
            .values(
                status=ExecutionStatus.RUNNING,
                execution_expires_at=now - timedelta(seconds=1),
                lease_owner="slow-worker",
                lease_expires_at=now - timedelta(seconds=1),
            )
        )
        await session.execute(
            update(ExecutionAttemptORM)
            .where(ExecutionAttemptORM.execution_id == execution.id)
            .values(
                status=AttemptStatus.RUNNING,
                lease_owner="slow-worker",
                lease_expires_at=now - timedelta(seconds=1),
            )
        )
    _patch_runtime_driver(monkeypatch, FakeJupyterGateway)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._multi_lifecycle.audit()
        if worker.active_job_count:
            await worker._dispatcher.wait_idle()
    finally:
        await redis.aclose()

    async with session_factory() as session:
        row = await session.get(ExecutionORM, execution.id)
        timeout_events = await session.scalar(
            select(func.count(ExecutionEventORM.id)).where(
                ExecutionEventORM.execution_id == execution.id,
                ExecutionEventORM.event_type == "execution.completed",
                ExecutionEventORM.payload["status"].as_string() == "FAILED",
                ExecutionEventORM.payload["finalized_by"].as_string()
                == "MAX_RUNTIME",
            )
        )
        attempt = await session.scalar(
            select(ExecutionAttemptORM).where(
                ExecutionAttemptORM.execution_id == execution.id
            )
        )
    assert row is not None and attempt is not None
    # Running past the maximum runtime is a failure, not a caller's cancel.
    assert row.status == ExecutionStatus.FAILED
    assert row.failure_type == FailureType.EXECUTION_TIMEOUT
    assert row.finalized_by == FinalizedBy.MAX_RUNTIME
    assert row.error_message == "Execution exceeded its maximum runtime."
    assert attempt.status == AttemptStatus.FAILED
    assert attempt.failure_type == FailureType.EXECUTION_TIMEOUT
    assert row.runtime_session_id is None
    assert timeout_events == 1
    assert FakeJupyterGateway.interrupted == ["kernel-running-timeout"]
    assert FakeJupyterGateway.deleted == ["kernel-running-timeout"]


async def test_appended_operation_is_claimed_without_the_session_history(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution = await execution_service.submit(_multi_command("claim-scope"))
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(
            RuntimeTargetORM(
                name="claim-scope-target",
                connection_config={"endpoint": "http://operation.invalid"},
                **runtime_credential_fields(),
                pool=RuntimePool.INTERACTIVE,
                status=RuntimeTargetStatus.ACTIVE,
                max_concurrent_executions=1,
                supported_profiles=["basic"],
                enabled=True,
            )
        )
    RecordingMultiDriver.fail_code = None
    _patch_runtime_driver(monkeypatch, RecordingMultiDriver)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._runner.run(execution.id)
        waiting = await execution_service.get(execution.id)
        assert waiting.status == ExecutionStatus.WAITING_FOR_OPERATION
        await execution_service.create_operation(
            CreateOperationCommand(
                execution_id=execution.id,
                idempotency_key="claim-scope-second",
                expected_version=waiting.version,
                steps=(StepSpec(1, "second = 2"), StepSpec(2, "third = 3")),
            )
        )
        claimed = await worker._claimer.claim(execution.id)
        assert claimed is not None
        assert [step.sequence for step in claimed[0].steps] == [1, 2]
    finally:
        await redis.aclose()

    # The command still sees the whole session.
    stored = await execution_service.get(execution.id)
    assert [step.sequence for step in stored.steps] == [0, 1, 2]


async def test_each_operation_gets_one_started_event(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execution = await execution_service.submit(_multi_command("start-events"))
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(
            RuntimeTargetORM(
                name="start-events-target",
                connection_config={"endpoint": "http://operation.invalid"},
                **runtime_credential_fields(),
                pool=RuntimePool.INTERACTIVE,
                status=RuntimeTargetStatus.ACTIVE,
                max_concurrent_executions=1,
                supported_profiles=["basic"],
                enabled=True,
            )
        )
    RecordingMultiDriver.fail_code = None
    _patch_runtime_driver(monkeypatch, RecordingMultiDriver)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._runner.run(execution.id)
        waiting = await execution_service.get(execution.id)
        await execution_service.create_operation(
            CreateOperationCommand(
                execution_id=execution.id,
                idempotency_key="start-events-second",
                expected_version=waiting.version,
                steps=(StepSpec(1, "second = 2"),),
            )
        )
        await worker._runner.run(execution.id)
    finally:
        await redis.aclose()

    async with session_factory() as session:
        started = list(
            await session.scalars(
                select(ExecutionEventORM.payload).where(
                    ExecutionEventORM.execution_id == execution.id,
                    ExecutionEventORM.event_type
                    == "execution.operation_started",
                )
            )
        )
    operation_ids = [payload["operation"]["id"] for payload in started]
    assert len(operation_ids) == 2
    assert len(set(operation_ids)) == 2


async def test_step_timeout_inputs_survive_worker_handover(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    from executor_service.domain.runtime import RuntimeStorageSnapshot
    from tests.test_status_reasons import _target

    execution = await execution_service.submit(
        replace(
            _multi_command("step-timing"),
            operation_timeout_seconds=120,
            steps=(StepSpec(0, "pass", step_timeout_seconds=30),),
        )
    )
    async with create_session_factory(engine)() as session, session.begin():
        session.add(_target())
    worker, redis = _worker(engine, tmp_path)
    try:
        claimed = await worker._claimer.claim(execution.id)
        assert claimed is not None
        _, _, lease = claimed
        executor = worker._step_executor
        run = await executor.mark_started(
            lease, 0, RuntimeStorageSnapshot(files=(), manifest_size=0)
        )
        assert run.timing is not None
        assert run.timing.step_timeout_seconds == 30
        assert run.timing.operation_timeout_seconds == 120
        assert run.timing.step_started_at is not None
        assert run.timing.operation_started_at is not None
        resumed = await executor.load_run(lease)
        assert resumed.request_id == run.request_id
        assert resumed.timing is None
        persisted = await executor._load_timing(lease, resumed.sequence)
        assert persisted.step_started_at is not None
        assert persisted.step_started_at.replace(
            tzinfo=None
        ) == run.timing.step_started_at.replace(tzinfo=None)
        assert (
            persisted.operation_started_at == run.timing.operation_started_at
        )
        assert (
            persisted.step_timeout_seconds == run.timing.step_timeout_seconds
        )
        assert (
            persisted.operation_timeout_seconds
            == run.timing.operation_timeout_seconds
        )
    finally:
        await redis.aclose()

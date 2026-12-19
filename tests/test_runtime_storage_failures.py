"""State and event consistency when Runtime-owned storage operations fail."""

from pathlib import Path
from typing import Any, ClassVar

import pytest
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from executor_service.application.commands import (
    StepSpec,
    SubmitExecutionCommand,
)
from executor_service.application.services import ExecutionService
from executor_service.domain.enums import (
    AttemptStatus,
    ExecutionStatus,
    FailureType,
    OperationMode,
    OperationStatus,
    RetryStrategy,
    RuntimePool,
    RuntimeSessionCleanupStatus,
    RuntimeTargetStatus,
    StepStatus,
    TriggerType,
)
from executor_service.domain.runtime import (
    RuntimeDriverError,
    RuntimeExecutionResult,
    RuntimeOutputHandler,
)
from executor_service.infrastructure.artifacts import ExecutionArtifactManager
from executor_service.infrastructure.db.models import (
    ExecutionAttemptORM,
    ExecutionOperationORM,
    ExecutionORM,
    ExecutionStepORM,
    OutboxEventORM,
    RuntimeTargetORM,
)
from executor_service.infrastructure.db.session import create_session_factory
from executor_service.infrastructure.execution_worker import ExecutionWorker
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
    stream_record,
)


class FailingRuntimeStorageDriver(InMemoryRuntimeStorage):
    failure_point: ClassVar[str] = ""
    code_ran: ClassVar[bool] = False
    deleted_sessions: ClassVar[list[str]] = []

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    @classmethod
    def configure(cls, failure_point: str) -> None:
        cls.reset_storage()
        cls.failure_point = failure_point
        cls.code_ran = False
        cls.deleted_sessions = []

    async def prepare_workspace(
        self, workspace_path: str, owner_path: str, owner_uid: int
    ) -> None:
        if self.failure_point == "prepare_workspace":
            raise RuntimeDriverError("workspace prepare failed")
        await super().prepare_workspace(workspace_path, owner_path, owner_uid)

    async def start_session(self, _runtime_profile: str, _path: str) -> str:
        return "storage-failure-kernel"

    async def run_code(
        self,
        _runtime_session_id: str,
        _code: str,
        output_handler: RuntimeOutputHandler,
    ) -> RuntimeExecutionResult:
        await output_handler(stream_record("done\n"))
        type(self).code_ran = True
        return RuntimeExecutionResult(execution_count=1)

    async def write_notebook(
        self, path: str, notebook: dict[str, Any]
    ) -> None:
        if self.failure_point == "write_notebook":
            raise RuntimeDriverError("notebook write failed")
        await super().write_notebook(path, notebook)

    async def artifact_snapshot(self, workspace_path: str) -> Any:
        # Once the cell has run, the snapshot is what finds its Artifacts.
        if self.failure_point == "artifact_discovery" and self.code_ran:
            raise RuntimeDriverError("artifact discovery failed")
        return await super().artifact_snapshot(workspace_path)

    async def interrupt_session(self, _runtime_session_id: str) -> None:
        pass

    async def delete_session(self, runtime_session_id: str) -> None:
        type(self).deleted_sessions.append(runtime_session_id)

    async def close(self) -> None:
        pass


@pytest.mark.parametrize(
    (
        "failure_point",
        "expected_execution_status",
        "expected_step_status",
        "expected_cleanup",
        "artifact_event",
    ),
    [
        (
            "prepare_workspace",
            ExecutionStatus.FAILED,
            StepStatus.SKIPPED,
            RuntimeSessionCleanupStatus.NOT_REQUIRED,
            False,
        ),
        (
            "write_notebook",
            ExecutionStatus.FAILED,
            StepStatus.SUCCEEDED,
            RuntimeSessionCleanupStatus.SUCCEEDED,
            False,
        ),
        (
            "artifact_discovery",
            ExecutionStatus.FAILED,
            StepStatus.SUCCEEDED,
            RuntimeSessionCleanupStatus.SUCCEEDED,
            True,
        ),
    ],
)
async def test_runtime_storage_failure_finalizes_consistent_state_and_events(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
    expected_execution_status: ExecutionStatus,
    expected_step_status: StepStatus,
    expected_cleanup: RuntimeSessionCleanupStatus,
    artifact_event: bool,
) -> None:
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(
            RuntimeTargetORM(
                name=f"storage-failure-{failure_point}",
                connection_config={"endpoint": "http://runtime.invalid:8888"},
                **runtime_credential_fields(),
                pool=RuntimePool.INTERACTIVE,
                status=RuntimeTargetStatus.ACTIVE,
                max_concurrent_executions=1,
                supported_profiles=["basic"],
                enabled=True,
            )
        )
    code = "print('done')"
    execution = await execution_service.submit(
        SubmitExecutionCommand(
            idempotency_key=f"storage-failure-{failure_point}",
            operation_mode=OperationMode.SINGLE,
            trigger_type=TriggerType.INTERACTIVE,
            runtime_profile="basic",
            user_id="storage-user",
            project_id="storage-project",
            session_id="storage-session",
            tenant_id="test-tenant",
            steps=(
                StepSpec(
                    sequence=0,
                    code=code,
                    tool_name="storage_failure_probe",
                ),
            ),
        )
    )
    settings = Settings(runtime_enabled=False, storage_root=tmp_path)
    redis = Redis.from_url("redis://127.0.0.1:6379/15", decode_responses=True)
    worker = ExecutionWorker(
        session_factory=session_factory,
        settings=settings,
        registry=RuntimeTargetRegistry(session_factory, settings),
        artifact_manager=ExecutionArtifactManager(session_factory),
        result_store=FilesystemExecutionResultStore(settings.storage_root),
        driver_factory=RuntimeAdapterRegistry(settings),
    )
    FailingRuntimeStorageDriver.configure(failure_point)
    monkeypatch.setattr(
        "executor_service.infrastructure.runtime_adapters.JupyterRuntimeDriver",
        FailingRuntimeStorageDriver,
    )
    try:
        await worker._runner.run(execution.id)
    finally:
        await redis.aclose()

    finished = await execution_service.get(execution.id)
    assert finished.status == expected_execution_status
    assert finished.runtime_session_cleanup_status == expected_cleanup
    if expected_execution_status == ExecutionStatus.FAILED:
        completion_failure = failure_point != "prepare_workspace"
        assert finished.failure_type == (
            FailureType.COMPLETION_FAILED
            if completion_failure
            else FailureType.RUNTIME_UNAVAILABLE
        )
        assert finished.retry_strategy == (
            RetryStrategy.NOT_RETRYABLE
            if completion_failure
            else RetryStrategy.FROM_START
        )
        assert finished.retry_from_sequence == (
            None if completion_failure else 0
        )
    else:
        assert finished.failure_type is None
        assert finished.retry_strategy == RetryStrategy.NOT_RETRYABLE

    async with session_factory() as session:
        attempt = await session.scalar(
            select(ExecutionAttemptORM).where(
                ExecutionAttemptORM.execution_id == execution.id
            )
        )
        execution_row = await session.get(ExecutionORM, execution.id)
        operation = await session.get(
            ExecutionOperationORM, execution.active_operation_id
        )
        step = await session.scalar(
            select(ExecutionStepORM).where(
                ExecutionStepORM.execution_id == execution.id
            )
        )
        event_types = list(
            await session.scalars(
                select(OutboxEventORM.event_type).where(
                    OutboxEventORM.aggregate_id == execution.id
                )
            )
        )

    assert execution_row is not None
    assert attempt is not None
    assert attempt.runtime_session_cleanup_status == expected_cleanup
    assert operation is not None
    assert operation.execution_attempt_id == attempt.id
    assert step is not None
    assert step.status == expected_step_status
    if expected_execution_status == ExecutionStatus.FAILED:
        assert attempt.status == AttemptStatus.FAILED
        assert attempt.failure_type == finished.failure_type
        assert attempt.retry_strategy == finished.retry_strategy
        assert operation.status == OperationStatus.FAILED
        assert "execution.operation_completed" in event_types
        assert "execution.completed" in event_types
    if failure_point == "write_notebook":
        assert execution_row.notebook_projection_status == "FAILED"
        assert execution_row.notebook_projection_attempt_count == 3
        assert execution_row.notebook_projection_error is not None
        assert "execution.operation_completed" in event_types
        assert "execution.completed" in event_types
    assert bool(FailingRuntimeStorageDriver.deleted_sessions) is (
        expected_cleanup == RuntimeSessionCleanupStatus.SUCCEEDED
    )

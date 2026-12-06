"""Later Steps run only on the kernel process that ran the first Step."""

from pathlib import Path
from typing import Any, ClassVar
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from executor_service.application.commands import (
    CreateOperationCommand,
    StepSpec,
    SubmitExecutionCommand,
)
from executor_service.application.services import ExecutionService
from executor_service.domain.enums import (
    ExecutionStatus,
    FailureType,
    OperationMode,
    RuntimePool,
    RuntimeTargetStatus,
    StepStatus,
    TriggerType,
)
from executor_service.domain.runtime import (
    RuntimeExecutionResult,
    RuntimeOutputHandler,
    RuntimeSessionLostError,
)
from executor_service.infrastructure.artifacts import ExecutionArtifactManager
from executor_service.infrastructure.db.models import (
    ExecutionORM,
    ExecutionStepORM,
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
from tests.runtime_storage_fake import InMemoryRuntimeStorage, stream_record


class RestartingKernel(InMemoryRuntimeStorage):
    """Reports its process, which restarts before ``restart_before``."""

    process: ClassVar[str] = "p1"
    restart_before: ClassVar[str | None] = None
    expected: ClassVar[list[str | None]] = []
    ran: ClassVar[list[str]] = []

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    async def start_session(self, *_args: object) -> str:
        return "kernel"

    async def start_execution(
        self,
        session_id: str,
        request_id: UUID,
        code: str,
        expected_instance_id: str | None = None,
    ) -> str | None:
        if code == type(self).restart_before:
            type(self).process = "p2"
        type(self).expected.append(expected_instance_id)
        if expected_instance_id not in (None, type(self).process):
            raise RuntimeSessionLostError("Jupyter kernel restarted.")
        await super().start_execution(session_id, request_id, code)
        return type(self).process

    async def run_code(
        self,
        _session_id: str,
        code: str,
        output_handler: RuntimeOutputHandler,
    ) -> RuntimeExecutionResult:
        type(self).ran.append(code)
        await output_handler(stream_record("ok\n"))
        return RuntimeExecutionResult(execution_count=1)

    async def interrupt_session(self, _session_id: str) -> None:
        pass

    async def delete_session(self, _session_id: str) -> None:
        pass

    async def close(self) -> None:
        pass


def _worker(
    engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> ExecutionWorker:
    session_factory = create_session_factory(engine)
    settings = Settings(runtime_enabled=False, storage_root=tmp_path)
    RestartingKernel.reset_storage()
    RestartingKernel.process = "p1"
    RestartingKernel.restart_before = None
    RestartingKernel.expected = []
    RestartingKernel.ran = []
    monkeypatch.setattr(
        "executor_service.infrastructure.runtime_adapters.JupyterRuntimeDriver",
        RestartingKernel,
    )
    return ExecutionWorker(
        session_factory=session_factory,
        settings=settings,
        registry=RuntimeTargetRegistry(session_factory, settings),
        artifact_manager=ExecutionArtifactManager(session_factory),
        result_store=FilesystemExecutionResultStore(settings.storage_root),
        driver_factory=RuntimeAdapterRegistry(settings),
    )


async def _run(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    worker: ExecutionWorker,
    mode: OperationMode,
) -> tuple[ExecutionORM, list[StepStatus]]:
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(
            RuntimeTargetORM(
                name="jupyter",
                connection_config={"endpoint": "http://jupyter.invalid"},
                **runtime_credential_fields(),
                pool=RuntimePool.INTERACTIVE,
                status=RuntimeTargetStatus.ACTIVE,
                max_concurrent_executions=1,
                supported_profiles=["basic"],
                enabled=True,
            )
        )
    execution = await execution_service.submit(
        SubmitExecutionCommand(
            idempotency_key=f"continuity-{mode.value}",
            operation_mode=mode,
            trigger_type=TriggerType.INTERACTIVE,
            runtime_profile="basic",
            user_id="continuity-user",
            project_id="continuity-project",
            session_id="continuity-session",
            tenant_id="test-tenant",
            operation_wait_timeout_seconds=(
                60 if mode == OperationMode.MULTI else None
            ),
            steps=tuple(
                StepSpec(sequence=index, code=code, tool_name="probe")
                for index, code in enumerate(["a = 1", "b = a", "c = b"])
            ),
        )
    )
    await worker._runner.run(execution.id)
    async with session_factory() as session:
        row = await session.get(ExecutionORM, execution.id)
        steps = list(
            await session.scalars(
                select(ExecutionStepORM.status)
                .where(ExecutionStepORM.execution_id == execution.id)
                .order_by(ExecutionStepORM.sequence)
            )
        )
    assert row is not None
    return row, steps


@pytest.mark.parametrize("mode", [OperationMode.SINGLE, OperationMode.MULTI])
async def test_every_later_step_expects_the_first_kernel_process(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: OperationMode,
) -> None:
    worker = _worker(engine, tmp_path, monkeypatch)

    row, steps = await _run(execution_service, engine, worker, mode)

    assert RestartingKernel.expected == [None, "p1", "p1"]
    assert row.runtime_instance_id == "p1"
    assert steps == [StepStatus.SUCCEEDED] * 3


@pytest.mark.parametrize("mode", [OperationMode.SINGLE, OperationMode.MULTI])
async def test_restarted_kernel_fails_the_step_without_running_it(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: OperationMode,
) -> None:
    worker = _worker(engine, tmp_path, monkeypatch)
    RestartingKernel.restart_before = "b = a"

    row, steps = await _run(execution_service, engine, worker, mode)

    # b = a would raise NameError on the fresh kernel: it never runs.
    assert RestartingKernel.ran == ["a = 1"]
    assert steps[0] == StepStatus.SUCCEEDED
    assert steps[1] == StepStatus.FAILED
    assert row.status == ExecutionStatus.FAILED


async def test_restart_while_multi_waits_stops_the_next_operation(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = _worker(engine, tmp_path, monkeypatch)
    waiting, _steps = await _run(
        execution_service, engine, worker, OperationMode.MULTI
    )
    assert waiting.status == ExecutionStatus.WAITING_FOR_OPERATION
    # The kernel restarts while the Execution waits for its next Operation.
    RestartingKernel.process = "p2"

    await execution_service.create_operation(
        CreateOperationCommand(
            execution_id=waiting.id,
            idempotency_key="after-restart",
            expected_version=waiting.version,
            steps=(StepSpec(sequence=3, code="d = c"),),
        )
    )
    await worker._runner.run(waiting.id)

    finished = await execution_service.get(waiting.id)
    assert "d = c" not in RestartingKernel.ran
    assert RestartingKernel.expected[-1] == "p1"
    assert finished.status == ExecutionStatus.FAILED
    assert finished.failure_type == FailureType.RUNTIME_SESSION_LOST

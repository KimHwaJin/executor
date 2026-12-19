"""The notebook is saved when a run ends, however it ends, not while it runs.

A saved notebook is a live Execution file, not successful Step evidence.
"""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar
from uuid import UUID, uuid4

import nbformat
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from executor_service.application.commands import (
    CancelExecutionCommand,
    CreateOperationCommand,
    FinalizeExecutionCommand,
    RetryExecutionCommand,
    StepSpec,
)
from executor_service.application.services import ExecutionService
from executor_service.domain.enums import (
    ArtifactStatus,
    ArtifactType,
    ExecutionStatus,
    FailureType,
    OperationMode,
)
from executor_service.domain.models import utc_now
from executor_service.domain.runtime import (
    RuntimeDriverError,
    RuntimeExecutionResult,
    RuntimeFileMetadata,
    RuntimeOutputHandler,
)
from executor_service.infrastructure.artifacts import ExecutionArtifactManager
from executor_service.infrastructure.db.models import (
    ExecutionArtifactORM,
    ExecutionAttemptORM,
    ExecutionORM,
    ExecutionStepAttemptORM,
)
from executor_service.infrastructure.db.session import create_session_factory
from executor_service.infrastructure.execution_leases import (
    ExecutionLeaseLostError,
    RecoveredExecution,
    require_owned_execution,
)
from executor_service.infrastructure.execution_worker.notebook_projector import (
    interruption_output,
)
from executor_service.infrastructure.workspace import WorkspaceManager
from tests.runtime_storage_fake import InMemoryRuntimeStorage
from tests.test_artifacts import _command, _seed_attempt
from tests.test_multi_lifecycle import (
    RecordingMultiDriver,
    _multi_command,
    _patch_runtime_driver,
    _worker,
)
from tests.test_required_result_completion import setup_runtime


async def test_notebook_identity_is_not_a_step_or_content_snapshot(
    execution_service: ExecutionService, engine: AsyncEngine
) -> None:
    execution = await execution_service.submit(_command())
    _, lease = await _seed_attempt(engine, execution.id, execution.steps[0].id)
    factory = create_session_factory(engine)
    async with factory() as session, session.begin():
        await session.execute(delete(ExecutionStepAttemptORM))
    workspace = WorkspaceManager().plan(execution)
    driver = InMemoryRuntimeStorage()
    driver.reset_storage()
    manager = ExecutionArtifactManager(factory)
    with pytest.raises(KeyError):
        await manager.register_notebook(
            driver=driver, workspace=workspace, lease=lease
        )
    async with factory() as session:
        assert not list(await session.scalars(select(ExecutionArtifactORM)))
    await driver.write_notebook(workspace.notebook_path, {"cells": []})
    first = await manager.register_notebook(
        driver=driver, workspace=workspace, lease=lease
    )
    async with factory() as session:
        initial = await session.get(ExecutionArtifactORM, first[0])
        assert initial is not None
        created_at = initial.created_at
        old_checksum = initial.checksum_sha256
    await driver.write_notebook(
        workspace.notebook_path, {"cells": [{"source": "new source"}]}
    )
    assert (
        await manager.register_notebook(
            driver=driver, workspace=workspace, lease=lease
        )
        == first
    )
    with pytest.raises(ExecutionLeaseLostError):
        await manager.register_notebook(
            driver=driver,
            workspace=workspace,
            lease=replace(lease, fencing_token=lease.fencing_token + 1),
        )
    await execution_service.cancel(
        CancelExecutionCommand(execution.id, uuid4().hex)
    )
    assert (
        await manager.register_notebook(
            driver=driver, workspace=workspace, lease=lease
        )
        == first
    )
    async with factory() as session:
        rows = list(await session.scalars(select(ExecutionArtifactORM)))
    assert len(rows) == 1
    artifact = rows[0]
    assert artifact.status == ArtifactStatus.AVAILABLE
    assert artifact.created_at == created_at
    assert artifact.checksum_sha256 != old_checksum
    assert artifact.execution_attempt_id is None
    assert artifact.execution_step_id is None
    assert artifact.execution_step_attempt_id is None
    assert artifact.artifact_metadata["content_semantics"] == "CURRENT_FILE"


class LiveNotebookDriver(RecordingMultiDriver):
    started: ClassVar[asyncio.Event]
    proceed: ClassVar[asyncio.Event]
    fail_project: ClassVar[bool] = False
    # Code whose run loses its connection instead of raising in the cell.
    broken_code: ClassVar[str | None] = None
    kernel_fails: ClassVar[bool] = False

    async def write_notebook(
        self, path: str, notebook: dict
    ) -> RuntimeFileMetadata | None:
        if self.fail_project:
            raise RuntimeDriverError("projection unavailable")
        return await super().write_notebook(path, notebook)

    async def start_session(self, profile: str, working_directory: str) -> str:
        if self.kernel_fails:
            raise RuntimeDriverError("kernel could not start")
        return await super().start_session(profile, working_directory)

    async def run_code(
        self,
        session_id: str,
        code: str,
        output_handler: RuntimeOutputHandler,
    ) -> RuntimeExecutionResult:
        self.started.set()
        await self.proceed.wait()
        if code == self.broken_code:
            raise RuntimeDriverError("connection lost")
        return await super().run_code(session_id, code, output_handler)


async def _live_runtime(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_runtime(engine, monkeypatch)
    LiveNotebookDriver.reset_storage()
    LiveNotebookDriver.executed = []
    LiveNotebookDriver.deleted = []
    LiveNotebookDriver.fail_code = None
    LiveNotebookDriver.slow_code = None
    LiveNotebookDriver.limit_code = None
    LiveNotebookDriver.delete_fails = False
    LiveNotebookDriver.fail_project = False
    LiveNotebookDriver.broken_code = None
    LiveNotebookDriver.kernel_fails = False
    LiveNotebookDriver.started = asyncio.Event()
    LiveNotebookDriver.proceed = asyncio.Event()
    _patch_runtime_driver(monkeypatch, LiveNotebookDriver)


async def _notebook(
    engine: AsyncEngine, execution_id: UUID
) -> ExecutionArtifactORM:
    async with create_session_factory(engine)() as session:
        rows = list(
            await session.scalars(
                select(ExecutionArtifactORM).where(
                    ExecutionArtifactORM.execution_id == execution_id,
                    ExecutionArtifactORM.artifact_type
                    == ArtifactType.NOTEBOOK,
                )
            )
        )
    assert len(rows) == 1
    assert rows[0].status == ArtifactStatus.AVAILABLE
    return rows[0]


async def _no_notebook(engine: AsyncEngine) -> None:
    async with create_session_factory(engine)() as session:
        assert not list(
            await session.scalars(
                select(ExecutionArtifactORM).where(
                    ExecutionArtifactORM.artifact_type == ArtifactType.NOTEBOOK
                )
            )
        )
    assert LiveNotebookDriver.notebooks == {}


def _cells(artifact: ExecutionArtifactORM) -> list[dict[str, Any]]:
    """The saved notebook's cells, read from the Runtime's own file."""
    assert artifact.relative_path is not None
    body = LiveNotebookDriver.files[artifact.relative_path][0]
    nbformat.validate(nbformat.reads(body.decode(), as_version=4))
    return json.loads(body)["cells"]


def _stopped(cell: dict[str, Any]) -> bool:
    """Whether the cell ends with the reason its run was stopped."""
    return bool(cell["outputs"]) and (
        cell["outputs"][-1]["ename"] == interruption_output("")["ename"]
    )


@pytest.mark.parametrize("mode", [OperationMode.SINGLE, OperationMode.MULTI])
@pytest.mark.parametrize("outcome", ["success", "error", "timeout", "cancel"])
async def test_notebook_is_saved_when_the_run_ends_however_it_ends(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: OperationMode,
    outcome: str,
) -> None:
    await _live_runtime(engine, monkeypatch)
    if outcome == "error":
        LiveNotebookDriver.fail_code = "value = 1"
    if outcome == "timeout":
        LiveNotebookDriver.slow_code = "value = 1"
    command = replace(
        _multi_command(uuid4().hex),
        operation_mode=mode,
        operation_wait_timeout_seconds=600
        if mode == OperationMode.MULTI
        else None,
        steps=(
            StepSpec(
                0,
                "value = 1",
                step_timeout_seconds=1 if outcome == "timeout" else None,
            ),
        ),
    )
    execution = await execution_service.submit(command)
    worker, redis = _worker(engine, tmp_path)
    task = asyncio.create_task(worker._runner.run(execution.id))
    try:
        await asyncio.wait_for(LiveNotebookDriver.started.wait(), 5)
        # Nothing is written before or while the code runs.
        await _no_notebook(engine)
        running = await execution_service.get(execution.id)
        assert running.notebook_projection_status == "NOT_STARTED"
        if outcome == "cancel":
            await execution_service.cancel(
                CancelExecutionCommand(execution.id, uuid4().hex)
            )
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await worker._cancellation.cancel(execution.id)
            cancelled = await execution_service.get(execution.id)
            assert cancelled.status == ExecutionStatus.CANCELLED
            assert cancelled.notebook_projection_status == "SUCCEEDED"
            [cell] = _cells(await _notebook(engine, execution.id))
            assert cell["source"] == "value = 1"
            assert _stopped(cell)
            return
        LiveNotebookDriver.proceed.set()
        await asyncio.wait_for(task, 5)
        observed = await execution_service.get(execution.id)
        original = await _notebook(engine, execution.id)
        assert original.execution_step_id is None
        [cell] = _cells(original)
        assert cell["source"] == "value = 1"
        assert cell["outputs"]
        if outcome == "success":
            assert cell["outputs"][0]["output_type"] == "stream"
        if outcome == "error":
            assert cell["outputs"][0]["output_type"] == "error"
            assert cell["outputs"][0]["ename"] == "RuntimeError"
        if outcome == "timeout":
            # The code raised nothing: the cell says why it stopped.
            assert _stopped(cell)
        if outcome in {"error", "timeout"}:
            LiveNotebookDriver.fail_code = None
            LiveNotebookDriver.slow_code = None
            if mode == OperationMode.SINGLE:
                assert observed.status == ExecutionStatus.FAILED
                await execution_service.retry(
                    RetryExecutionCommand(execution.id, uuid4().hex)
                )
            else:
                await execution_service.create_operation(
                    CreateOperationCommand(
                        execution_id=execution.id,
                        idempotency_key=uuid4().hex,
                        expected_version=observed.version,
                        steps=(StepSpec(1, "corrected = 2"),),
                    )
                )
            await worker._runner.run(execution.id)
        if mode == OperationMode.MULTI:
            waiting = await execution_service.get(execution.id)
            assert waiting.status == ExecutionStatus.WAITING_FOR_OPERATION
            await execution_service.finalize_execution(
                FinalizeExecutionCommand(
                    execution.id, uuid4().hex, waiting.version
                )
            )
            await worker._runner.run(execution.id)
        assert (await execution_service.get(execution.id)).status == (
            ExecutionStatus.SUCCEEDED
        )
        latest = await _notebook(engine, execution.id)
        assert latest.id == original.id
        assert latest.created_at == original.created_at
        cells = _cells(latest)
        if mode == OperationMode.MULTI and outcome in {"error", "timeout"}:
            # A later Operation adds its cell; the failed one stays as it was.
            assert [item["source"] for item in cells] == [
                "value = 1",
                "corrected = 2",
            ]
            assert cells[0]["outputs"][-1]["output_type"] == "error"
            assert cells[1]["outputs"][0]["output_type"] == "stream"
        else:
            assert [item["source"] for item in cells] == ["value = 1"]
            assert cells[0]["outputs"][0]["output_type"] == "stream"
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await redis.aclose()


@pytest.mark.parametrize("mode", [OperationMode.SINGLE, OperationMode.MULTI])
async def test_failure_outside_a_cell_keeps_what_ran_before_it(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: OperationMode,
) -> None:
    await _live_runtime(engine, monkeypatch)
    LiveNotebookDriver.broken_code = "second = 2"
    LiveNotebookDriver.proceed.set()
    execution = await execution_service.submit(
        replace(
            _multi_command(uuid4().hex),
            operation_mode=mode,
            operation_wait_timeout_seconds=600
            if mode == OperationMode.MULTI
            else None,
            steps=(
                StepSpec(0, "first = 1"),
                StepSpec(1, "second = 2"),
                StepSpec(2, "third = 3"),
            ),
        )
    )
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._runner.run(execution.id)
        failed = await execution_service.get(execution.id)
        assert failed.status == ExecutionStatus.FAILED
        assert failed.notebook_projection_status == "SUCCEEDED"
        first, second, third = _cells(await _notebook(engine, execution.id))
        assert first["source"] == "first = 1"
        assert first["outputs"][0]["output_type"] == "stream"
        assert second["source"] == "second = 2"
        assert _stopped(second)
        # A Step that never ran keeps its code and has no output.
        assert third["source"] == "third = 3"
        assert third["outputs"] == []
        assert LiveNotebookDriver.executed == ["first = 1"]
    finally:
        await redis.aclose()


@pytest.mark.parametrize("mode", [OperationMode.SINGLE, OperationMode.MULTI])
async def test_run_whose_kernel_never_started_keeps_its_code(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: OperationMode,
) -> None:
    await _live_runtime(engine, monkeypatch)
    LiveNotebookDriver.kernel_fails = True
    execution = await execution_service.submit(
        replace(
            _multi_command(uuid4().hex),
            operation_mode=mode,
            operation_wait_timeout_seconds=600
            if mode == OperationMode.MULTI
            else None,
            steps=(StepSpec(0, "value = 1"),),
        )
    )
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._runner.run(execution.id)
        failed = await execution_service.get(execution.id)
        assert failed.status == ExecutionStatus.FAILED
        artifact = await _notebook(engine, execution.id)
        assert failed.notebook_path == artifact.relative_path
        [cell] = _cells(artifact)
        assert cell["source"] == "value = 1"
        assert cell["outputs"] == []
    finally:
        await redis.aclose()


class ReportingSaveDriver(LiveNotebookDriver):
    """A Runtime whose notebook save reports the file it saved."""

    async def write_notebook(
        self, path: str, notebook: dict
    ) -> RuntimeFileMetadata:
        await super().write_notebook(path, notebook)
        return await InMemoryRuntimeStorage.file_metadata(self, path)

    async def file_metadata(self, path: str) -> RuntimeFileMetadata:
        raise AssertionError("the save already reported this file")


async def test_notebook_is_registered_from_what_its_save_reported(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _live_runtime(engine, monkeypatch)
    _patch_runtime_driver(monkeypatch, ReportingSaveDriver)
    LiveNotebookDriver.proceed.set()
    execution = await execution_service.submit(
        replace(
            _multi_command(uuid4().hex),
            operation_mode=OperationMode.SINGLE,
            operation_wait_timeout_seconds=None,
            steps=(StepSpec(0, "value = 1"),),
        )
    )
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._runner.run(execution.id)
        assert (await execution_service.get(execution.id)).status == (
            ExecutionStatus.SUCCEEDED
        )
        artifact = await _notebook(engine, execution.id)
        assert artifact.relative_path is not None
        body = LiveNotebookDriver.files[artifact.relative_path][0]
        assert artifact.size_bytes == len(body)
    finally:
        await redis.aclose()


class DyingWorkerDriver(LiveNotebookDriver):
    """Stalls between the first Step and the second, like a frozen Pod."""

    snapshots_since_first_step: ClassVar[int] = 0
    stalled: ClassVar[asyncio.Event]

    async def artifact_snapshot(self, workspace_path: str) -> Any:
        if self.executed:
            # The first is taken after the Step ran, the next before the
            # second Step starts.
            type(self).snapshots_since_first_step += 1
            if self.snapshots_since_first_step == 2:
                self.stalled.set()
                await asyncio.Event().wait()
        return await super().artifact_snapshot(workspace_path)


async def test_run_failed_by_lease_recovery_keeps_what_it_ran(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _live_runtime(engine, monkeypatch)
    DyingWorkerDriver.snapshots_since_first_step = 0
    DyingWorkerDriver.stalled = asyncio.Event()
    _patch_runtime_driver(monkeypatch, DyingWorkerDriver)
    LiveNotebookDriver.proceed.set()
    execution = await execution_service.submit(
        replace(
            _multi_command(uuid4().hex),
            operation_mode=OperationMode.SINGLE,
            operation_wait_timeout_seconds=None,
            steps=(StepSpec(0, "first = 1"), StepSpec(1, "second = 2")),
        )
    )
    worker, redis = _worker(engine, tmp_path)
    survivor, survivor_redis = _worker(engine, tmp_path)
    task = asyncio.create_task(worker._runner.run(execution.id))
    try:
        await asyncio.wait_for(DyingWorkerDriver.stalled.wait(), 5)
        await _no_notebook(engine)
        expired = utc_now() - timedelta(minutes=5)
        async with (
            create_session_factory(engine)() as session,
            session.begin(),
        ):
            await session.execute(
                update(ExecutionORM)
                .where(ExecutionORM.id == execution.id)
                .values(lease_expires_at=expired)
            )
            await session.execute(
                update(ExecutionAttemptORM)
                .where(ExecutionAttemptORM.execution_id == execution.id)
                .values(lease_expires_at=expired)
            )

        assert await survivor._lease_recovery.recover() == 1

        failed = await execution_service.get(execution.id)
        assert failed.status == ExecutionStatus.FAILED
        assert failed.failure_type == FailureType.LEASE_EXPIRED
        assert failed.notebook_projection_status == "SUCCEEDED"
        first, second = _cells(await _notebook(engine, execution.id))
        assert first["source"] == "first = 1"
        assert first["outputs"][0]["output_type"] == "stream"
        assert second["source"] == "second = 2"
        assert second["outputs"] == []
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await redis.aclose()
        await survivor_redis.aclose()


async def test_recovered_run_that_was_retried_is_left_to_its_new_run(
    execution_service: ExecutionService, engine: AsyncEngine, tmp_path: Path
) -> None:
    execution = await execution_service.submit(_command())
    factory = create_session_factory(engine)
    async with factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == execution.id)
            .values(status=ExecutionStatus.FAILED, fencing_token=3)
        )
    async with factory() as session, session.begin():
        owned = await require_owned_execution(
            session, RecoveredExecution(execution.id, 3)
        )
        assert owned.id == execution.id
    async with factory() as session, session.begin():
        with pytest.raises(ExecutionLeaseLostError):
            await require_owned_execution(
                session, RecoveredExecution(execution.id, 2)
            )
    # A retry puts it back in the queue: the old failure is not written.
    async with factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == execution.id)
            .values(status=ExecutionStatus.QUEUED)
        )
    async with factory() as session, session.begin():
        with pytest.raises(ExecutionLeaseLostError):
            await require_owned_execution(
                session, RecoveredExecution(execution.id, 3)
            )


async def test_failed_write_never_exposes_an_unsaved_notebook(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _live_runtime(engine, monkeypatch)
    LiveNotebookDriver.fail_project = True
    LiveNotebookDriver.proceed.set()
    execution = await execution_service.submit(_multi_command(uuid4().hex))
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._runner.run(execution.id)
        failed = await execution_service.get(execution.id)
        assert failed.status == ExecutionStatus.FAILED
        assert failed.notebook_projection_status == "FAILED"
        await _no_notebook(engine)
    finally:
        await redis.aclose()

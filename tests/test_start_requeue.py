"""An Execution whose Target is unreachable at start goes back to the queue."""

from datetime import timedelta
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest
from sqlalchemy import select, update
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
    RuntimeTargetStatus,
    StepStatus,
    TriggerType,
)
from executor_service.domain.models import utc_now
from executor_service.domain.runtime import (
    RuntimeDriverError,
    RuntimeExecutionResult,
    RuntimeOutputHandler,
    RuntimeUnreachableError,
)
from executor_service.infrastructure.artifacts import ExecutionArtifactManager
from executor_service.infrastructure.db.models import (
    ExecutionAttemptORM,
    ExecutionOperationORM,
    ExecutionORM,
    ExecutionStepORM,
    RuntimeTargetORM,
)
from executor_service.infrastructure.db.session import create_session_factory
from executor_service.infrastructure.execution_worker import ExecutionWorker
from executor_service.infrastructure.execution_worker.claiming import (
    MAX_START_REQUEUES,
    START_REQUEUE_MESSAGE,
)
from executor_service.infrastructure.jupyter.sessions import (
    JupyterSessionClient,
)
from executor_service.infrastructure.jupyter.transport import (
    JupyterHttpTransport,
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
from tests.runtime_storage_fake import (
    InMemoryRuntimeStorage,
    stream_record,
)

DEAD_ENDPOINT = "http://dead.invalid:8888"
LIVE_ENDPOINT = "http://live.invalid:8888"


class PartlyDeadDriver(InMemoryRuntimeStorage):
    """The dead endpoint refuses connections at the configured call."""

    failure_point: ClassVar[str] = "prepare_workspace"
    started_on: ClassVar[list[str]] = []

    def __init__(self, endpoint: str, *_args: Any, **_kwargs: Any) -> None:
        self._endpoint = endpoint

    def _fail_if_dead(self, point: str) -> None:
        if self._endpoint == DEAD_ENDPOINT and point == self.failure_point:
            raise RuntimeUnreachableError("connection refused")

    async def prepare_workspace(
        self, workspace_path: str, owner_path: str, owner_uid: int
    ) -> None:
        self._fail_if_dead("prepare_workspace")
        await super().prepare_workspace(workspace_path, owner_path, owner_uid)

    async def start_session(self, _runtime_profile: str, _path: str) -> str:
        self._fail_if_dead("start_session")
        type(self).started_on.append(self._endpoint)
        return "requeue-kernel"

    async def run_code(
        self,
        _runtime_session_id: str,
        _code: str,
        output_handler: RuntimeOutputHandler,
    ) -> RuntimeExecutionResult:
        await output_handler(stream_record("done\n"))
        return RuntimeExecutionResult(execution_count=1)

    async def interrupt_session(self, _runtime_session_id: str) -> None:
        pass

    async def delete_session(self, _runtime_session_id: str) -> None:
        pass

    async def close(self) -> None:
        pass


def _target(name: str, endpoint: str) -> RuntimeTargetORM:
    return RuntimeTargetORM(
        name=name,
        connection_config={"endpoint": endpoint},
        **runtime_credential_fields(),
        pool=RuntimePool.INTERACTIVE,
        status=RuntimeTargetStatus.ACTIVE,
        max_concurrent_executions=1,
        supported_profiles=["basic"],
        enabled=True,
    )


def _command(key: str, mode: OperationMode) -> SubmitExecutionCommand:
    return SubmitExecutionCommand(
        idempotency_key=key,
        operation_mode=mode,
        trigger_type=TriggerType.INTERACTIVE,
        runtime_profile="basic",
        user_id="requeue-user",
        project_id="requeue-project",
        session_id="requeue-session",
        tenant_id="test-tenant",
        operation_wait_timeout_seconds=(
            60 if mode == OperationMode.MULTI else None
        ),
        steps=(StepSpec(sequence=0, code="print('done')", tool_name="probe"),),
    )


def _worker(
    engine: AsyncEngine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> ExecutionWorker:
    session_factory = create_session_factory(engine)
    settings = Settings(runtime_enabled=False, storage_root=tmp_path)
    PartlyDeadDriver.reset_storage()
    PartlyDeadDriver.failure_point = "prepare_workspace"
    PartlyDeadDriver.started_on = []
    monkeypatch.setattr(
        "executor_service.infrastructure.runtime_adapters.JupyterRuntimeDriver",
        PartlyDeadDriver,
    )
    return ExecutionWorker(
        session_factory=session_factory,
        settings=settings,
        registry=RuntimeTargetRegistry(session_factory, settings),
        artifact_manager=ExecutionArtifactManager(session_factory),
        result_store=FilesystemExecutionResultStore(settings.storage_root),
        driver_factory=RuntimeAdapterRegistry(settings),
    )


async def _activate(session_id: str, response_kind: str) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path.endswith("/" + session_id)
        if response_kind == "refused":
            raise httpx.ConnectError("refused", request=request)
        if response_kind == "lost":
            raise httpx.ReadTimeout("response lost", request=request)
        if response_kind == "expired":
            return httpx.Response(
                404, json={"code": "kernel_reservation_expired"}
            )
        if response_kind == "unknown_404":
            return httpx.Response(404, text="not found")
        return httpx.Response(int(response_kind))

    transport = JupyterHttpTransport(LIVE_ENDPOINT, "token", 1, 1)
    await transport.close()
    transport.client = httpx.AsyncClient(
        base_url=LIVE_ENDPOINT, transport=httpx.MockTransport(respond)
    )
    try:
        await JupyterSessionClient(transport).start_reserved(
            session_id, "basic", "workspace"
        )
    finally:
        await transport.close()


@pytest.mark.parametrize("mode", [OperationMode.SINGLE, OperationMode.MULTI])
@pytest.mark.parametrize(
    "failure_point",
    ["prepare_workspace", "start_session", "refused", "expired"],
)
async def test_unreachable_target_requeues_and_another_target_runs_it(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: OperationMode,
    failure_point: str,
) -> None:
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(_target("dead", DEAD_ENDPOINT))
    execution = await execution_service.submit(
        _command(f"requeue-{mode.value}-{failure_point}", mode)
    )
    worker = _worker(engine, tmp_path, monkeypatch)
    PartlyDeadDriver.failure_point = failure_point

    reservations = []
    deleted = []
    if failure_point in {"refused", "expired"}:

        class ReservingDriver(PartlyDeadDriver):
            async def reserve_session(self):
                session_id = f"reservation-{len(reservations)}"
                reservations.append((self._endpoint, session_id))
                return session_id

            async def start_reserved_session(self, session_id, profile, path):
                if self._endpoint == DEAD_ENDPOINT:
                    await _activate(session_id, failure_point)
                assert (self._endpoint, session_id) == (
                    LIVE_ENDPOINT,
                    "reservation-1",
                )
                self.started_on.append(self._endpoint)

            async def delete_session(self, _runtime_session_id: str) -> None:
                deleted.append(_runtime_session_id)
                if self._endpoint == DEAD_ENDPOINT:
                    raise RuntimeUnreachableError("cleanup unavailable")

        monkeypatch.setattr(
            "executor_service.infrastructure.runtime_adapters.JupyterRuntimeDriver",
            ReservingDriver,
        )

    await worker._runner.run(execution.id)

    async with session_factory() as session:
        row = await session.get(ExecutionORM, execution.id)
        attempt = await session.scalar(
            select(ExecutionAttemptORM).where(
                ExecutionAttemptORM.execution_id == execution.id
            )
        )
        operation = await session.get(
            ExecutionOperationORM, execution.active_operation_id
        )
        dead = await session.scalar(
            select(RuntimeTargetORM).where(RuntimeTargetORM.name == "dead")
        )
    assert row is not None and attempt is not None
    assert operation is not None and dead is not None
    assert row.status == ExecutionStatus.QUEUED
    assert row.runtime_target_id is None
    assert row.runtime_session_id is None
    assert row.lease_owner is None
    assert row.error_message == START_REQUEUE_MESSAGE
    assert attempt.runtime_session_id is None
    assert attempt.status == AttemptStatus.FAILED
    assert attempt.failure_type == FailureType.RUNTIME_UNAVAILABLE
    assert operation.status == OperationStatus.QUEUED
    assert operation.execution_attempt_id is None
    assert dead.status == RuntimeTargetStatus.OFFLINE
    assert dead.last_health_error is not None

    # The dead Target is out of selection; a live one takes the Execution.
    async with session_factory() as session, session.begin():
        session.add(_target("live", LIVE_ENDPOINT))
    await worker._runner.run(execution.id)

    assert PartlyDeadDriver.started_on == [LIVE_ENDPOINT]
    if failure_point in {"refused", "expired"}:
        assert reservations == [
            (DEAD_ENDPOINT, "reservation-0"),
            (LIVE_ENDPOINT, "reservation-1"),
        ]
        assert deleted.count("reservation-0") == 1
    finished = await execution_service.get(execution.id)
    assert finished.failure_type is None
    async with session_factory() as session:
        step = await session.scalar(
            select(ExecutionStepORM).where(
                ExecutionStepORM.execution_id == execution.id
            )
        )
    assert step is not None
    assert step.status == StepStatus.SUCCEEDED
    if mode == OperationMode.SINGLE:
        assert finished.status == ExecutionStatus.SUCCEEDED
    else:
        assert finished.status == ExecutionStatus.WAITING_FOR_OPERATION


async def test_requeue_stops_at_the_limit_and_fails_the_execution(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(_target("dead", DEAD_ENDPOINT))
    execution = await execution_service.submit(
        _command("requeue-limit", OperationMode.SINGLE)
    )
    worker = _worker(engine, tmp_path, monkeypatch)

    for _ in range(MAX_START_REQUEUES):
        await worker._runner.run(execution.id)
        assert (
            await execution_service.get(execution.id)
        ).status == ExecutionStatus.QUEUED
        # The health probe saw the Target answer again.
        async with session_factory() as session, session.begin():
            dead = await session.scalar(
                select(RuntimeTargetORM).where(RuntimeTargetORM.name == "dead")
            )
            assert dead is not None
            dead.status = RuntimeTargetStatus.ACTIVE

    await worker._runner.run(execution.id)

    failed = await execution_service.get(execution.id)
    assert failed.status == ExecutionStatus.FAILED
    assert failed.failure_type == FailureType.RUNTIME_UNAVAILABLE
    assert failed.retry_strategy == RetryStrategy.FROM_START


async def test_draining_target_is_not_marked_offline(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(_target("dead", DEAD_ENDPOINT))
    execution = await execution_service.submit(
        _command("requeue-draining", OperationMode.SINGLE)
    )
    worker = _worker(engine, tmp_path, monkeypatch)
    claimed = await worker._claimer.claim(execution.id)
    assert claimed is not None
    _, target, lease = claimed
    # The operator drains the Target between the claim and the failure.
    async with session_factory() as session, session.begin():
        row = await session.get(RuntimeTargetORM, target.id)
        assert row is not None
        row.status = RuntimeTargetStatus.DRAINING

    assert await worker._claimer.requeue_unstarted(lease, target.id, "down")

    async with session_factory() as session:
        row = await session.get(RuntimeTargetORM, target.id)
    assert row is not None
    assert row.status == RuntimeTargetStatus.DRAINING


@pytest.mark.parametrize(
    ("status_code", "unreachable"),
    [(502, True), (503, True), (504, True), (500, False), (404, False)],
)
async def test_transport_marks_only_gateway_errors_unreachable(
    status_code: int, unreachable: bool
) -> None:
    transport = JupyterHttpTransport("http://jupyter.invalid", "t", 1, 1)
    await transport.client.aclose()
    transport.client = httpx.AsyncClient(
        base_url=transport.endpoint,
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(status_code)
        ),
    )
    try:
        with pytest.raises(RuntimeDriverError) as error:
            await transport.request("GET", "/api/status")
    finally:
        await transport.close()
    assert isinstance(error.value, RuntimeUnreachableError) is unreachable


async def test_transport_marks_connection_failure_unreachable() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    transport = JupyterHttpTransport("http://jupyter.invalid", "t", 1, 1)
    await transport.client.aclose()
    transport.client = httpx.AsyncClient(
        base_url=transport.endpoint, transport=httpx.MockTransport(refuse)
    )
    try:
        with pytest.raises(RuntimeUnreachableError):
            await transport.request("GET", "/api/status")
    finally:
        await transport.close()


@pytest.mark.parametrize("mode", [OperationMode.SINGLE, OperationMode.MULTI])
@pytest.mark.parametrize(
    "outcome",
    ["lost", "worker_lost", "unknown_404", "500", "502", "503", "504"],
)
async def test_activation_failure_cleans_previously_recorded_session(
    execution_service, engine, tmp_path, monkeypatch, mode, outcome
) -> None:
    factory = create_session_factory(engine)
    async with factory() as session, session.begin():
        session.add(_target("live", LIVE_ENDPOINT))
    execution = await execution_service.submit(_command("lost-response", mode))
    worker = _worker(engine, tmp_path, monkeypatch)
    deleted = []

    class WorkerTerminated(BaseException):
        pass

    class ReservingDriver(PartlyDeadDriver):
        async def reserve_session(self):
            return "reserved-kernel"

        async def start_reserved_session(self, session_id, profile, path):
            async with factory() as session:
                row = await session.get(ExecutionORM, execution.id)
                assert row is not None and row.runtime_session_id == session_id
                attempt = await session.scalar(
                    select(ExecutionAttemptORM).where(
                        ExecutionAttemptORM.execution_id == execution.id
                    )
                )
                assert (
                    attempt is not None
                    and attempt.runtime_session_id == session_id
                )
            if outcome == "worker_lost":
                raise WorkerTerminated
            await _activate(session_id, outcome)

        async def delete_session(self, _runtime_session_id: str) -> None:
            deleted.append(_runtime_session_id)

    monkeypatch.setattr(
        "executor_service.infrastructure.runtime_adapters.JupyterRuntimeDriver",
        ReservingDriver,
    )
    if outcome == "worker_lost":
        with pytest.raises(WorkerTerminated):
            await worker._runner.run(execution.id)
        async with factory() as session, session.begin():
            await session.execute(
                update(ExecutionORM)
                .where(ExecutionORM.id == execution.id)
                .values(lease_expires_at=utc_now() - timedelta(seconds=1))
            )
        assert await worker._lease_recovery.recover() == 1
    else:
        await worker._runner.run(execution.id)
    assert deleted == ["reserved-kernel"]
    assert (
        await execution_service.get(execution.id)
    ).status == ExecutionStatus.FAILED

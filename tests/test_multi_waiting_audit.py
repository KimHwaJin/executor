"""The waiting MULTI audit reaches every session and asks each Target once."""

from pathlib import Path
from typing import Any, ClassVar
from uuid import UUID

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from executor_service.application.services import ExecutionService
from executor_service.domain.enums import ExecutionStatus, FailureType
from executor_service.domain.runtime import RuntimeDriverError
from executor_service.infrastructure.db.models import ExecutionORM
from executor_service.infrastructure.db.session import create_session_factory
from executor_service.infrastructure.diagnostic_store import (
    SQLAlchemyDiagnosticQueryService,
)
from executor_service.infrastructure.execution_worker import multi_lifecycle
from tests.test_multi_lifecycle import (
    _make_waiting,
    _patch_runtime_driver,
    _worker,
)


class KernelListDriver:
    """Each endpoint answers with its own kernel list, or fails."""

    live: ClassVar[dict[str, set[str]]] = {}
    unreachable: ClassVar[set[str]] = set()
    calls: ClassVar[list[str]] = []
    deleted: ClassVar[list[str]] = []

    def __init__(self, endpoint: str, *_args: Any, **_kwargs: Any) -> None:
        self._endpoint = endpoint

    async def list_session_ids(self) -> frozenset[str]:
        self.calls.append(self._endpoint)
        if self._endpoint in self.unreachable:
            raise RuntimeDriverError("Runtime Target is unreachable.")
        return frozenset(self.live.get(self._endpoint, set()))

    async def session_exists(self, session_id: str) -> bool:
        raise AssertionError("The audit asks for the kernel list instead.")

    async def delete_session(self, session_id: str) -> None:
        self.deleted.append(session_id)

    async def interrupt_session(self, session_id: str) -> None:
        del session_id

    async def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _reset() -> None:
    KernelListDriver.live = {}
    KernelListDriver.unreachable = set()
    KernelListDriver.calls = []
    KernelListDriver.deleted = []


async def _waiting_on_two_targets(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    count: int,
    *,
    expired: frozenset[int] = frozenset(),
) -> tuple[list[UUID], str, str]:
    """``count`` waiting MULTIs, the first half on Target A, the rest on B."""

    executions = []
    for index in range(count):
        execution, _ = await _make_waiting(
            execution_service,
            engine,
            f"audit-{index}",
            wait_expired=index in expired,
        )
        executions.append(execution)
    split = count // 2
    async with create_session_factory(engine)() as session, session.begin():
        targets = [
            await session.scalar(
                select(ExecutionORM.runtime_target_id).where(
                    ExecutionORM.id == executions[i].id
                )
            )
            for i in (0, split)
        ]
        for index, execution in enumerate(executions):
            await session.execute(
                update(ExecutionORM)
                .where(ExecutionORM.id == execution.id)
                .values(
                    runtime_target_id=targets[index >= split],
                    # Diagnostics are kept only for a fenced Execution.
                    fencing_token=1,
                )
            )
    return (
        [execution.id for execution in executions],
        "audit-0",
        f"audit-{split}",
    )


def _endpoint(key: str) -> str:
    return f"http://fake-jupyter-{key}"


async def _statuses(
    engine: AsyncEngine, ids: list[UUID]
) -> list[tuple[ExecutionStatus, FailureType | None]]:
    async with create_session_factory(engine)() as session:
        rows = [await session.get(ExecutionORM, item) for item in ids]
    return [(row.status, row.failure_type) for row in rows if row is not None]


async def test_audit_reaches_every_page_and_lists_kernels_once_per_target(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(multi_lifecycle, "WAITING_PAGE_SIZE", 3)
    ids, a, b = await _waiting_on_two_targets(
        execution_service, engine, 8, expired=frozenset({0, 1})
    )
    KernelListDriver.live = {
        # kernel-audit-3 is gone from Target A.
        _endpoint(a): {"kernel-audit-2"},
        _endpoint(b): {f"kernel-audit-{index}" for index in range(4, 8)},
    }
    _patch_runtime_driver(monkeypatch, KernelListDriver)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._multi_lifecycle.audit()
    finally:
        await redis.aclose()

    statuses = await _statuses(engine, ids)
    waiting = (ExecutionStatus.WAITING_FOR_OPERATION, None)
    assert statuses[:2] == [(ExecutionStatus.FINALIZING, None)] * 2
    assert statuses[2] == waiting
    assert statuses[3] == (
        ExecutionStatus.FAILED,
        FailureType.RUNTIME_SESSION_LOST,
    )
    assert statuses[4:] == [waiting] * 4
    assert sorted(KernelListDriver.calls) == sorted(
        [_endpoint(a), _endpoint(b)]
    )


async def test_unreachable_target_holds_only_its_own_sessions(
    execution_service: ExecutionService,
    engine: AsyncEngine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids, a, b = await _waiting_on_two_targets(execution_service, engine, 4)
    KernelListDriver.unreachable = {_endpoint(a)}
    KernelListDriver.live = {_endpoint(b): {"kernel-audit-2"}}
    _patch_runtime_driver(monkeypatch, KernelListDriver)
    worker, redis = _worker(engine, tmp_path)
    try:
        await worker._multi_lifecycle.audit()
    finally:
        await redis.aclose()

    statuses = await _statuses(engine, ids)
    waiting = (ExecutionStatus.WAITING_FOR_OPERATION, None)
    assert statuses[:3] == [waiting] * 3
    assert statuses[3] == (
        ExecutionStatus.FAILED,
        FailureType.RUNTIME_SESSION_LOST,
    )
    diagnostics = SQLAlchemyDiagnosticQueryService(
        create_session_factory(engine)
    )
    for execution_id in ids[:2]:
        items = (await diagnostics.list(execution_id)).items
        assert [item.diagnostic.phase for item in items] == [
            "MULTI_SESSION_PROBE"
        ]
    assert (await diagnostics.list(ids[2])).items == []

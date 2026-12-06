"""SQLAlchemy readers for Execution history queries."""

from datetime import datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from executor_service.application.execution_queries import (
    ExecutionArtifactView,
    ExecutionAttemptView,
    ExecutionDetailView,
    ExecutionEventView,
    ExecutionOperationView,
    ExecutionResultSnapshot,
    ExecutionStepAttemptView,
    ExecutionSummaryView,
    OperationResultSnapshot,
)
from executor_service.application.pagination import Page
from executor_service.domain.enums import (
    ArtifactStatus,
    ExecutionStatus,
    TriggerType,
)
from executor_service.domain.models import ExecutionStep
from executor_service.infrastructure.execution_queries.artifacts import (
    SQLAlchemyArtifactReader,
)
from executor_service.infrastructure.execution_queries.attempts import (
    SQLAlchemyAttemptReader,
)
from executor_service.infrastructure.execution_queries.events import (
    SQLAlchemyEventReader,
)
from executor_service.infrastructure.execution_queries.executions import (
    SQLAlchemyExecutionReader,
)
from executor_service.infrastructure.execution_queries.operations import (
    SQLAlchemyOperationReader,
)
from executor_service.infrastructure.execution_queries.results import (
    SQLAlchemyResultSnapshotReader,
)
from executor_service.infrastructure.execution_queries.status_reasons import (
    StatusReasonResolver,
)
from executor_service.settings import Settings


class SQLAlchemyExecutionQueryService:
    """Entry point composed from responsibility-specific readers."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
    ) -> None:
        reasons = StatusReasonResolver(settings)
        self._executions = SQLAlchemyExecutionReader(session_factory, reasons)
        self._attempts = SQLAlchemyAttemptReader(session_factory)
        self._operations = SQLAlchemyOperationReader(session_factory)
        self._events = SQLAlchemyEventReader(session_factory)
        self._artifacts = SQLAlchemyArtifactReader(session_factory)
        self._results = SQLAlchemyResultSnapshotReader(
            session_factory, reasons
        )

    async def executions(
        self,
        *,
        user_id: str | None = None,
        project_id: str | None = None,
        session_id: str | None = None,
        tenant_id: str | None = None,
        trigger_type: TriggerType | None = None,
        status: ExecutionStatus | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionSummaryView]:
        return await self._executions.executions(
            user_id=user_id,
            project_id=project_id,
            session_id=session_id,
            tenant_id=tenant_id,
            trigger_type=trigger_type,
            status=status,
            cursor=cursor,
            limit=limit,
        )

    async def execution(self, execution_id: UUID) -> ExecutionDetailView:
        return await self._executions.execution(execution_id)

    async def wait_until_settled(
        self, execution_id: UUID, seconds: float
    ) -> None:
        await self._executions.wait_until_settled(execution_id, seconds)

    async def steps(
        self,
        execution_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionStep]:
        return await self._executions.steps(
            execution_id,
            cursor=cursor,
            limit=limit,
        )

    async def step(self, execution_id: UUID, step_id: UUID) -> ExecutionStep:
        return await self._executions.step(execution_id, step_id)

    async def attempts(
        self,
        execution_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionAttemptView]:
        return await self._attempts.attempts(
            execution_id,
            cursor=cursor,
            limit=limit,
        )

    async def attempt(
        self, execution_id: UUID, attempt_id: UUID
    ) -> ExecutionAttemptView:
        return await self._attempts.attempt(execution_id, attempt_id)

    async def operations(
        self,
        execution_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionOperationView]:
        return await self._operations.operations(
            execution_id,
            cursor=cursor,
            limit=limit,
        )

    async def operation(
        self, execution_id: UUID, operation_id: UUID
    ) -> ExecutionOperationView:
        return await self._operations.operation(execution_id, operation_id)

    async def operation_steps(
        self,
        execution_id: UUID,
        operation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionStep]:
        return await self._operations.operation_steps(
            execution_id,
            operation_id,
            cursor=cursor,
            limit=limit,
        )

    async def attempt_steps(
        self,
        execution_id: UUID,
        attempt_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionStepAttemptView]:
        return await self._attempts.attempt_steps(
            execution_id,
            attempt_id,
            cursor=cursor,
            limit=limit,
        )

    async def events(
        self,
        execution_id: UUID,
        *,
        after_sequence: int = 0,
        cursor: str | None = None,
        limit: int = 200,
    ) -> Page[ExecutionEventView]:
        return await self._events.events(
            execution_id,
            after_sequence=after_sequence,
            cursor=cursor,
            limit=limit,
        )

    async def artifacts(
        self,
        execution_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionArtifactView]:
        return await self._artifacts.artifacts(
            execution_id,
            cursor=cursor,
            limit=limit,
        )

    async def search_artifacts(
        self,
        *,
        tenant_id: str,
        user_id: str | None = None,
        project_id: str | None = None,
        session_id: str | None = None,
        execution_id: UUID | None = None,
        status: ArtifactStatus | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionArtifactView]:
        return await self._artifacts.search_artifacts(
            tenant_id=tenant_id,
            user_id=user_id,
            project_id=project_id,
            session_id=session_id,
            execution_id=execution_id,
            status=status,
            created_after=created_after,
            created_before=created_before,
            cursor=cursor,
            limit=limit,
        )

    async def artifact(self, artifact_id: UUID) -> ExecutionArtifactView:
        return await self._artifacts.artifact(artifact_id)

    async def operation_result_snapshot(
        self, execution_id: UUID, operation_id: UUID
    ) -> OperationResultSnapshot:
        return await self._results.operation_result_snapshot(
            execution_id, operation_id
        )

    async def execution_result_snapshot(
        self, execution_id: UUID
    ) -> ExecutionResultSnapshot:
        return await self._results.execution_result_snapshot(execution_id)


__all__ = [
    "SQLAlchemyArtifactReader",
    "SQLAlchemyAttemptReader",
    "SQLAlchemyEventReader",
    "SQLAlchemyExecutionReader",
    "SQLAlchemyOperationReader",
    "SQLAlchemyResultSnapshotReader",
]

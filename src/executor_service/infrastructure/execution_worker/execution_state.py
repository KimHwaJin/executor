"""Shared durable state transitions used by Worker processors."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from executor_service.domain.enums import (
    FailureType,
    OperationStatus,
    StepStatus,
)
from executor_service.infrastructure.db.models import (
    ExecutionOperationORM,
    ExecutionORM,
    ExecutionStepORM,
)
from executor_service.infrastructure.execution_worker.event_writer import (
    add_operation_completed_event,
)


async def fail_active_operation_without_attempt(
    session: AsyncSession,
    execution: ExecutionORM,
    now: datetime,
    error_message: str,
    failure_type: FailureType | None = None,
) -> None:
    """Fail a queued/running Operation when no live Attempt can own it."""
    if execution.active_operation_id is None:
        return
    operation = await session.scalar(
        select(ExecutionOperationORM)
        .where(
            ExecutionOperationORM.id == execution.active_operation_id,
            ExecutionOperationORM.status.in_(
                [OperationStatus.QUEUED, OperationStatus.RUNNING]
            ),
        )
        .with_for_update()
    )
    if operation is None:
        return
    operation.status = OperationStatus.FAILED
    operation.execution_attempt_id = None
    operation.error_message = error_message[:2000]
    operation.failure_type = failure_type
    operation.finished_at = now
    operation.updated_at = now
    await add_operation_completed_event(session, execution.id, operation.id)


async def skip_pending_steps(
    session: AsyncSession, execution_id: UUID, now: datetime
) -> None:
    """Mark every Step that never started as SKIPPED. No event is written."""
    await session.execute(
        update(ExecutionStepORM)
        .where(
            ExecutionStepORM.execution_id == execution_id,
            ExecutionStepORM.status == StepStatus.PENDING,
        )
        .values(status=StepStatus.SKIPPED, finished_at=now, updated_at=now)
    )

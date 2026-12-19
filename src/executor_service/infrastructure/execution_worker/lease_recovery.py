"""Expired Execution lease fencing and recovery."""

import logging
from dataclasses import asdict
from datetime import datetime
from uuid import UUID

from sqlalchemy import Row, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from executor_service.domain.diagnostics import DiagnosticCategory
from executor_service.domain.enums import (
    AttemptStatus,
    ExecutionStatus,
    FailureType,
    HandoverReason,
    OperationMode,
    OperationStatus,
    RetryStrategy,
    RuntimeAbortStatus,
    RuntimeSessionCleanupStatus,
    StepStatus,
)
from executor_service.domain.models import utc_now
from executor_service.domain.runtime import NotebookProjectionInterruptedError
from executor_service.domain.transitions import require_execution_transition
from executor_service.infrastructure.background_diagnostics import (
    RuntimeObservation,
)
from executor_service.infrastructure.db.models import (
    ExecutionAttemptORM,
    ExecutionDiagnosticORM,
    ExecutionHandoverORM,
    ExecutionOperationORM,
    ExecutionORM,
    ExecutionStepAttemptORM,
    ExecutionStepORM,
    RuntimeTargetORM,
)
from executor_service.infrastructure.diagnostic_mapping import diagnostic_for
from executor_service.infrastructure.execution_leases import (
    ExecutionLeaseLostError,
    RecoveredExecution,
)
from executor_service.infrastructure.execution_worker.event_writer import (
    add_execution_completed_event,
    add_operation_completed_event,
    add_step_history_completed_event,
)
from executor_service.infrastructure.execution_worker.execution_state import (
    skip_pending_steps,
)
from executor_service.infrastructure.execution_worker.handover import (
    begin_handover,
    running_step_attempt,
)
from executor_service.infrastructure.execution_worker.notebook_projector import (
    NotebookProjector,
)
from executor_service.infrastructure.execution_worker.session_recovery import (
    RuntimeSessionRecovery,
)
from executor_service.infrastructure.execution_worker.types import (
    ExpiredLeaseRecovery,
)
from executor_service.infrastructure.runtime_adapters import (
    runtime_capabilities,
)
from executor_service.infrastructure.runtime_diagnostics import (
    log_runtime_failure,
)
from executor_service.infrastructure.runtime_drivers import (
    RuntimeDriverProvider,
)

logger = logging.getLogger(__name__)


class LeaseRecoveryProcessor:
    """Fences expired Workers and cleans their abandoned Runtime sessions."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        session_recovery: RuntimeSessionRecovery,
        notebook_projector: NotebookProjector,
        driver_provider: RuntimeDriverProvider,
    ) -> None:
        self._session_factory = session_factory
        self._session_recovery = session_recovery
        self._notebook_projector = notebook_projector
        self._driver_provider = driver_provider

    async def recover(self) -> int:
        recovery = await self.fence_expired_leases()
        await self.finish(recovery)
        return recovery.execution_count

    async def finish(self, recovery: ExpiredLeaseRecovery) -> None:
        """Do what fencing left for after its transaction committed."""
        # Kernels first: they hold slots that waiting Executions need.
        await self.cleanup_targets(recovery.cleanup_targets)
        await self.keep_notebooks(recovery.notebooks)

    async def keep_notebooks(
        self, notebooks: tuple[RuntimeObservation, ...]
    ) -> None:
        """Save what each failed run had recorded into its notebook.

        The Worker that ran it never reached its own notebook. Only
        sealed results the Steps refer to are read; an unfinished Step's
        private files are left alone.
        """
        for observation in notebooks:
            try:
                await self._notebook_projector.project_stopped(
                    self._driver_provider,
                    RecoveredExecution(
                        observation.execution_id, observation.fencing_token
                    ),
                )
            except ExecutionLeaseLostError:
                # Retried since: that run writes the notebook itself.
                continue
            except Exception as exc:
                log_runtime_failure(
                    logger,
                    exc,
                    phase="NOTEBOOK_LEASE_EXPIRED_SAVE",
                    execution_id=observation.execution_id,
                    fencing_token=observation.fencing_token,
                    target_id=observation.target_id,
                )

    async def fence_expired_leases(self) -> ExpiredLeaseRecovery:
        """Fail every RUNNING Execution whose Worker stopped renewing its lease.

        A Step still running on its kernel is handed over instead. Kernels
        to delete and notebooks to save are returned; ``finish`` sees to
        them after the transaction commits.
        """
        now = utc_now()
        cleanup_targets: list[RuntimeObservation] = []
        stale_notebooks: list[RuntimeObservation] = []
        notebooks: list[RuntimeObservation] = []
        recovered_count = 0
        async with self._session_factory() as session, session.begin():
            expired = list(
                await session.scalars(
                    select(ExecutionORM)
                    .where(
                        ExecutionORM.status == ExecutionStatus.RUNNING,
                        or_(
                            ExecutionORM.lease_owner.is_(None),
                            ExecutionORM.lease_expires_at.is_(None),
                            ExecutionORM.lease_expires_at < now,
                        ),
                    )
                    .with_for_update(skip_locked=True)
                )
            )
            for execution in expired:
                if await session.get(ExecutionHandoverORM, execution.id):
                    # Released for another Worker; claim_handover owns it.
                    continue
                recovered_count += 1
                if await self._hand_over(session, execution, now):
                    continue
                if await self._fail_expired(session, execution, now):
                    stale_notebooks.append(
                        RuntimeObservation.capture(execution)
                    )
                if (
                    execution.workspace_path is not None
                    and execution.runtime_target_id is not None
                ):
                    notebooks.append(RuntimeObservation.capture(execution))
                if execution.runtime_session_id is not None:
                    cleanup_targets.append(
                        RuntimeObservation.capture(execution)
                    )
        for observation in stale_notebooks:
            log_runtime_failure(
                logger,
                NotebookProjectionInterruptedError("Worker lease expiry"),
                phase="NOTEBOOK_LEASE_EXPIRED",
                execution_id=observation.execution_id,
                fencing_token=observation.fencing_token,
                operation_id=observation.operation_id,
                target_id=observation.target_id,
                runtime_session_id=observation.session_id,
            )
        return ExpiredLeaseRecovery(
            execution_count=recovered_count,
            cleanup_targets=tuple(cleanup_targets),
            notebooks=tuple(notebooks),
        )

    async def _fail_expired(
        self, session: AsyncSession, execution: ExecutionORM, now: datetime
    ) -> bool:
        """Fail one abandoned Execution and everything it had running.

        True when its notebook was marked stale.
        """
        # Read before the Step Attempts are failed below.
        running_step_attempts = list(
            await session.execute(
                select(
                    ExecutionStepAttemptORM.execution_step_id,
                    ExecutionStepAttemptORM.execution_attempt_id,
                ).where(
                    ExecutionStepAttemptORM.execution_id == execution.id,
                    ExecutionStepAttemptORM.status == StepStatus.RUNNING,
                )
            )
        )
        failure_type = _recovery_failure_type(execution)
        retry_strategy = (
            RetryStrategy.NOT_RETRYABLE
            if execution.operation_mode == OperationMode.MULTI
            else RetryStrategy.FROM_START
        )
        attempt = await session.scalar(
            select(ExecutionAttemptORM)
            .where(
                ExecutionAttemptORM.execution_id == execution.id,
                ExecutionAttemptORM.status == AttemptStatus.RUNNING,
            )
            .with_for_update()
        )
        require_execution_transition(execution.status, ExecutionStatus.FAILED)
        execution.status = ExecutionStatus.FAILED
        execution.error_message = (
            "Worker lease expired while Runtime abort was pending; "
            "the abandoned session requires cleanup."
            if failure_type in _ABORT_FAILURE_TYPES
            else "Worker lease expired; execution requires retry."
        )
        execution.failure_type = failure_type
        execution.finished_at = now
        execution.updated_at = now
        execution.lease_owner = None
        execution.lease_expires_at = None
        execution.heartbeat_at = None
        execution.fencing_token += 1
        execution.retry_strategy = retry_strategy
        execution.retry_from_sequence = (
            0 if retry_strategy == RetryStrategy.FROM_START else None
        )
        execution.retained_runtime_session_until = None
        execution.recovery_count += 1
        execution.runtime_session_cleanup_status = (
            RuntimeSessionCleanupStatus.PENDING
            if execution.runtime_session_id is not None
            else RuntimeSessionCleanupStatus.NOT_REQUIRED
        )
        execution.version += 1
        notebook_stale = _invalidate_notebook(session, execution, attempt, now)
        await session.execute(
            update(ExecutionAttemptORM)
            .where(
                ExecutionAttemptORM.execution_id == execution.id,
                ExecutionAttemptORM.status == AttemptStatus.RUNNING,
            )
            .values(
                status=AttemptStatus.FAILED,
                lease_owner=None,
                lease_expires_at=None,
                error_message=execution.error_message,
                failure_type=failure_type,
                retry_strategy=retry_strategy,
                runtime_session_cleanup_status=execution.runtime_session_cleanup_status,
                finished_at=now,
            )
        )
        await _fail_running_steps(
            session,
            execution,
            running_step_attempts,
            retryable=retry_strategy != RetryStrategy.NOT_RETRYABLE,
            now=now,
        )
        await skip_pending_steps(session, execution.id, now)
        await _fail_operation_of_attempt(session, execution, attempt, now)
        await add_execution_completed_event(session, execution.id)
        return notebook_stale

    @staticmethod
    async def _hand_over(
        session: AsyncSession, execution: ExecutionORM, now: datetime
    ) -> bool:
        """Leave a Step that is still running on its kernel to another Worker.

        The Runtime's execution journal holds its output, so nothing is lost
        and the code is not run again. A Runtime without a journal, or a
        pending abort, keeps the failure path.
        """

        if (
            not runtime_capabilities(execution.runtime_type).execution_journal
            or execution.runtime_session_id is None
            or execution.runtime_target_id is None
            or execution.runtime_abort_status == RuntimeAbortStatus.PENDING
            or await session.get(RuntimeTargetORM, execution.runtime_target_id)
            is None
        ):
            return False
        step_attempt = await running_step_attempt(session, execution.id)
        attempt = await session.scalar(
            select(ExecutionAttemptORM)
            .where(
                ExecutionAttemptORM.execution_id == execution.id,
                ExecutionAttemptORM.status == AttemptStatus.RUNNING,
            )
            .with_for_update()
        )
        if (
            step_attempt is None
            or attempt is None
            or step_attempt.execution_attempt_id != attempt.id
        ):
            return False
        await begin_handover(
            session,
            execution,
            attempt,
            step_attempt,
            HandoverReason.EXECUTOR_UNRESPONSIVE,
            now=now,
            paused_since=execution.heartbeat_at or now,
        )
        return True

    async def cleanup_targets(
        self,
        cleanup_targets: tuple[RuntimeObservation, ...],
    ) -> None:
        for observation in cleanup_targets:
            await self._session_recovery.cleanup(observation)


_ABORT_FAILURE_TYPES = frozenset(
    {FailureType.STEP_TIMEOUT, FailureType.OPERATION_TIMEOUT}
)


def _recovery_failure_type(execution: ExecutionORM) -> FailureType:
    """Keep a pending timeout abort's reason; otherwise the lease expired."""
    if (
        execution.runtime_abort_status == RuntimeAbortStatus.PENDING
        and execution.failure_type in _ABORT_FAILURE_TYPES
    ):
        return execution.failure_type
    return FailureType.LEASE_EXPIRED


def _invalidate_notebook(
    session: AsyncSession,
    execution: ExecutionORM,
    attempt: ExecutionAttemptORM | None,
    now: datetime,
) -> bool:
    """Mark the notebook stale; True if it was not already.

    A dead/frozen Worker cannot run its interruption handler. A previous
    successful projection says nothing about the latest Step or an
    interrupted projection. Invalidate it in the same fenced transaction as
    the failed state/events. Nothing is read or written here: the notebook
    is saved again after the commit, from sealed results only.
    """
    if (
        execution.notebook_path is None
        or execution.notebook_projection_status == "FAILED"
    ):
        return False
    error = NotebookProjectionInterruptedError("Worker lease expiry")
    execution.notebook_projection_status = "FAILED"
    execution.notebook_projection_error = str(error)
    execution.notebook_projected_at = None
    session.add(
        ExecutionDiagnosticORM(
            execution_id=execution.id,
            attempt_id=attempt.id if attempt else None,
            operation_id=execution.active_operation_id,
            fencing_token=execution.fencing_token,
            detail=asdict(
                diagnostic_for(
                    error,
                    phase="NOTEBOOK_LEASE_EXPIRED",
                    category=DiagnosticCategory.NOTEBOOK,
                )
            ),
            occurred_at=now,
            created_at=now,
            updated_at=now,
            created_by_client=execution.updated_by_client,
            created_by=execution.updated_by,
            updated_by_client=execution.updated_by_client,
            updated_by=execution.updated_by,
        )
    )
    return True


async def _fail_running_steps(
    session: AsyncSession,
    execution: ExecutionORM,
    running_step_attempts: list[Row[tuple[UUID, UUID]]],
    *,
    retryable: bool,
    now: datetime,
) -> None:
    """Fail the Steps the Worker was running and publish their events."""
    await session.execute(
        update(ExecutionStepORM)
        .where(
            ExecutionStepORM.execution_id == execution.id,
            ExecutionStepORM.status == StepStatus.RUNNING,
        )
        .values(
            status=StepStatus.FAILED,
            error_message=execution.error_message,
            finished_at=now,
            updated_at=now,
        )
    )
    await session.execute(
        update(ExecutionStepAttemptORM)
        .where(
            ExecutionStepAttemptORM.execution_id == execution.id,
            ExecutionStepAttemptORM.status == StepStatus.RUNNING,
        )
        .values(
            status=StepStatus.FAILED,
            error_message=execution.error_message,
            finished_at=now,
        )
    )
    for step_id, step_attempt_id in running_step_attempts:
        await add_step_history_completed_event(
            session,
            execution.id,
            step_id,
            step_attempt_id,
            StepStatus.FAILED,
            error_message=(
                execution.error_message
                or "Worker lease expired during Step execution."
            ),
            retryable=retryable,
        )


async def _fail_operation_of_attempt(
    session: AsyncSession,
    execution: ExecutionORM,
    attempt: ExecutionAttemptORM | None,
    now: datetime,
) -> None:
    """Fail the active Operation, tied to the Attempt that was running it."""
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
    if attempt is not None:
        operation.execution_attempt_id = attempt.id
    operation.error_message = execution.error_message
    operation.finished_at = now
    operation.updated_at = now
    await add_operation_completed_event(session, execution.id, operation.id)

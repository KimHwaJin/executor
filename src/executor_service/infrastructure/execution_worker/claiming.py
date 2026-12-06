"""Transactional claiming of Execution and cancellation work."""

from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import set_committed_value

from executor_service.domain.enums import (
    AttemptStatus,
    ExecutionStatus,
    FailureType,
    OperationMode,
    OperationStatus,
    RetryStrategy,
    RuntimeAbortStatus,
    RuntimeSessionCleanupStatus,
    RuntimeTargetStatus,
)
from executor_service.domain.models import Execution, utc_now
from executor_service.domain.transitions import require_execution_transition
from executor_service.infrastructure.db.models import (
    ExecutionAttemptORM,
    ExecutionHandoverORM,
    ExecutionOperationORM,
    ExecutionORM,
    ExecutionStepORM,
    RuntimeTargetORM,
)
from executor_service.infrastructure.execution_leases import (
    CancellationLease,
    ExecutionLease,
    require_active_lease,
)
from executor_service.infrastructure.execution_worker.event_writer import (
    add_execution_completed_event,
)
from executor_service.infrastructure.execution_worker.execution_state import (
    fail_active_operation_without_attempt,
    skip_pending_steps,
)
from executor_service.infrastructure.execution_worker.handover import (
    StepHandover,
)
from executor_service.infrastructure.execution_worker.types import (
    CancellationWork,
)
from executor_service.infrastructure.maintenance import (
    ExecutorMaintenanceService,
)
from executor_service.infrastructure.runtime_target_selector import (
    RuntimeTargetSelector,
)
from executor_service.settings import Settings

# Tries on other Targets before a start failure is taken as the Execution's own.
MAX_START_REQUEUES = 2
START_REQUEUE_MESSAGE = (
    "The Runtime Target was unreachable before the Execution started; "
    "waiting for another Target."
)


class ExecutionClaimer:
    """Acquires fenced execution/cancellation ownership transactionally."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        worker_id: str,
        target_selector: RuntimeTargetSelector,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._worker_id = worker_id
        self._target_selector = target_selector

    async def claim_cancellation(
        self, execution_id: UUID
    ) -> CancellationWork | None:
        now = utc_now()
        lease_expires = now + timedelta(
            seconds=self._settings.execution_lease_seconds
        )
        async with self._session_factory() as session, session.begin():
            # Another Worker holding the row is already claiming it.
            execution = await session.scalar(
                select(ExecutionORM)
                .where(ExecutionORM.id == execution_id)
                .with_for_update(skip_locked=True)
            )
            if (
                execution is None
                or execution.status != ExecutionStatus.CANCEL_REQUESTED
            ):
                return None
            execution_lease_expiry = execution.lease_expires_at
            if (
                execution.lease_owner is not None
                and execution_lease_expiry is not None
                and execution_lease_expiry > now
            ):
                return None
            active_expiry = execution.cancellation_lease_expires_at
            has_active_owner = (
                execution.cancellation_lease_owner is not None
                and active_expiry is not None
                and active_expiry > now
            )
            if (
                has_active_owner
                and execution.cancellation_lease_owner != self._worker_id
            ):
                return None
            if not has_active_owner:
                execution.fencing_token += 1
                execution.lease_owner = None
                execution.lease_expires_at = None
                execution.heartbeat_at = None
                # Cancellation now owns a Step released for handover.
                await session.execute(
                    delete(ExecutionHandoverORM).where(
                        ExecutionHandoverORM.execution_id == execution.id
                    )
                )
            execution.cancellation_lease_owner = self._worker_id
            execution.cancellation_lease_expires_at = lease_expires
            execution.updated_at = now
            return CancellationWork(
                lease=CancellationLease(
                    execution_id=execution.id,
                    owner=self._worker_id,
                    fencing_token=execution.fencing_token,
                ),
                runtime_target_id=execution.runtime_target_id,
                runtime_session_id=execution.runtime_session_id,
            )

    async def claim(
        self, execution_id: UUID
    ) -> tuple[Execution, RuntimeTargetORM, ExecutionLease] | None:
        """Take a QUEUED or FINALIZING Execution and start an Attempt on it.

        None when another Worker holds the row, there is no work, admission
        is closed, or no Target can take it now.
        """
        now = utc_now()
        async with self._session_factory() as session, session.begin():
            # Another Worker holding the row is already claiming it. Steps
            # load only once a Target is chosen: most claims of a backlog
            # find no capacity and should not read any Step rows.
            execution_row = await session.scalar(
                select(ExecutionORM)
                .where(ExecutionORM.id == execution_id)
                .with_for_update(skip_locked=True)
            )
            if execution_row is None or execution_row.status not in {
                ExecutionStatus.QUEUED,
                ExecutionStatus.FINALIZING,
            }:
                return None
            if (
                execution_row.runtime_session_id is None
                and not await ExecutorMaintenanceService.admission_is_active(
                    session, lock=True
                )
            ):
                return None
            operation: ExecutionOperationORM | None = None
            if not execution_row.finalization_requested:
                if execution_row.active_operation_id is not None:
                    operation = await self._lock_queued_operation(
                        session, execution_row
                    )
                    if operation is None:
                        return None
                elif execution_row.retry_count == 0:
                    return None
            if _continues_waiting_multi(execution_row):
                return await self._resume_waiting_multi(
                    session, execution_row, operation, now
                )
            is_resume = _resumes_retained_session(execution_row)
            if is_resume:
                target = await self._retained_target(
                    session, execution_row, now
                )
            else:
                target = await self._target_selector.select(
                    session, execution_row
                )
            if target is None:
                return None
            return await self._start_attempt(
                session, execution_row, operation, target, now, is_resume
            )

    @staticmethod
    async def _lock_queued_operation(
        session: AsyncSession, execution_row: ExecutionORM
    ) -> ExecutionOperationORM | None:
        return await session.scalar(
            select(ExecutionOperationORM)
            .where(
                ExecutionOperationORM.id == execution_row.active_operation_id,
                ExecutionOperationORM.execution_id == execution_row.id,
                ExecutionOperationORM.status == OperationStatus.QUEUED,
            )
            .with_for_update()
        )

    async def _resume_waiting_multi(
        self,
        session: AsyncSession,
        execution_row: ExecutionORM,
        operation: ExecutionOperationORM | None,
        now: datetime,
    ) -> tuple[Execution, RuntimeTargetORM, ExecutionLease] | None:
        """Run the next Operation on the MULTI kernel's WAITING Attempt.

        The kernel lives on one Target, so the Operation waits while that
        Target cannot take it.
        """
        waiting_attempt = await session.scalar(
            select(ExecutionAttemptORM)
            .where(
                ExecutionAttemptORM.execution_id == execution_row.id,
                ExecutionAttemptORM.status == AttemptStatus.WAITING,
            )
            .with_for_update()
        )
        target = await session.scalar(
            select(RuntimeTargetORM)
            .where(RuntimeTargetORM.id == execution_row.runtime_target_id)
            .with_for_update()
        )
        if (
            waiting_attempt is None
            or target is None
            or not target.enabled
            or target.status == RuntimeTargetStatus.OFFLINE
            or target.runtime_type != execution_row.runtime_type
            or target.pool != execution_row.runtime_pool
            or waiting_attempt.runtime_type != execution_row.runtime_type
            or waiting_attempt.runtime_profile != execution_row.runtime_profile
            or execution_row.runtime_profile not in target.supported_profiles
        ):
            return None
        fencing_token = execution_row.fencing_token + 1
        lease_expires = self._lease_expiry(now)
        waiting_attempt.status = AttemptStatus.RUNNING
        waiting_attempt.lease_owner = self._worker_id
        waiting_attempt.lease_expires_at = lease_expires
        waiting_attempt.heartbeat_at = now
        waiting_attempt.fencing_token = fencing_token
        waiting_attempt.error_message = None
        waiting_attempt.failure_type = None
        waiting_attempt.retry_strategy = RetryStrategy.NOT_RETRYABLE
        waiting_attempt.runtime_session_cleanup_status = (
            RuntimeSessionCleanupStatus.NOT_REQUIRED
        )
        waiting_attempt.runtime_abort_status = RuntimeAbortStatus.NOT_REQUIRED
        self._take_lease(
            execution_row,
            fencing_token,
            now,
            execution_row.started_at or now,
        )
        if operation is not None:
            _start_operation(operation, waiting_attempt.id, now)
        await _attach_run_steps(session, execution_row)
        return (
            execution_row.to_domain(),
            target,
            ExecutionLease(
                execution_id=execution_row.id,
                attempt_id=waiting_attempt.id,
                owner=self._worker_id,
                fencing_token=fencing_token,
            ),
        )

    async def _retained_target(
        self,
        session: AsyncSession,
        execution_row: ExecutionORM,
        now: datetime,
    ) -> RuntimeTargetORM | None:
        """The Target holding the kept kernel, if a retry can use it now.

        A Target that is gone or no longer fits fails the retry; one that is
        only OFFLINE keeps it waiting.
        """
        if (
            execution_row.retained_runtime_session_until is None
            or execution_row.retained_runtime_session_until <= now
        ):
            # The retained-session cleanup loop owns expiry finalization and cleanup.
            return None
        target = await session.scalar(
            select(RuntimeTargetORM)
            .where(RuntimeTargetORM.id == execution_row.runtime_target_id)
            .with_for_update()
        )
        if (
            target is None
            or not target.enabled
            or target.runtime_type != execution_row.runtime_type
            or target.pool != execution_row.runtime_pool
            or execution_row.runtime_profile not in target.supported_profiles
        ):
            await self._fail_unavailable_retained_retry(
                session,
                execution_row,
                now,
                "The retained Runtime Target is missing or disabled before retry.",
            )
            return None
        if target.status == RuntimeTargetStatus.OFFLINE:
            # OFFLINE can be temporary. Keep the retry pinned to the original target and
            # session until health monitoring recovers it or the retention window expires.
            return None
        return target

    async def _start_attempt(
        self,
        session: AsyncSession,
        execution_row: ExecutionORM,
        operation: ExecutionOperationORM | None,
        target: RuntimeTargetORM,
        now: datetime,
        is_resume: bool,
    ) -> tuple[Execution, RuntimeTargetORM, ExecutionLease]:
        """Open a new Attempt on the chosen Target and lease it to us."""
        execution_id = execution_row.id
        attempt_number = (
            await session.scalar(
                select(func.count(ExecutionAttemptORM.id)).where(
                    ExecutionAttemptORM.execution_id == execution_id
                )
            )
            or 0
        ) + 1
        attempt_id = uuid4()
        fencing_token = execution_row.fencing_token + 1
        requested_by_client = (
            execution_row.updated_by_client or execution_row.created_by_client
        )
        requested_by = execution_row.updated_by or execution_row.created_by
        session.add(
            ExecutionAttemptORM(
                id=attempt_id,
                execution_id=execution_id,
                attempt_number=attempt_number,
                runtime_type=execution_row.runtime_type,
                runtime_profile=execution_row.runtime_profile,
                runtime_target_id=target.id,
                status=AttemptStatus.RUNNING,
                lease_owner=self._worker_id,
                lease_expires_at=self._lease_expiry(now),
                heartbeat_at=now,
                fencing_token=fencing_token,
                created_by_client=requested_by_client,
                created_by=requested_by,
                updated_by_client=requested_by_client,
                updated_by=requested_by,
                started_at=now,
            )
        )
        if operation is not None:
            _start_operation(operation, attempt_id, now)
        started_at = execution_row.started_at or now
        execution_row.runtime_target_id = target.id
        execution_row.started_at = started_at
        self._take_lease(execution_row, fencing_token, now, started_at)
        if not is_resume:
            execution_row.retained_runtime_session_until = None
        await _attach_run_steps(session, execution_row)
        return (
            execution_row.to_domain(),
            target,
            ExecutionLease(
                execution_id=execution_id,
                attempt_id=attempt_id,
                owner=self._worker_id,
                fencing_token=fencing_token,
            ),
        )

    def _lease_expiry(self, now: datetime) -> datetime:
        return now + timedelta(seconds=self._settings.execution_lease_seconds)

    def _take_lease(
        self,
        execution_row: ExecutionORM,
        fencing_token: int,
        now: datetime,
        started_at: datetime,
    ) -> None:
        """Move the Execution to RUNNING under this Worker's new lease."""
        require_execution_transition(
            execution_row.status, ExecutionStatus.RUNNING
        )
        execution_row.status = ExecutionStatus.RUNNING
        execution_row.lease_owner = self._worker_id
        execution_row.lease_expires_at = self._lease_expiry(now)
        execution_row.heartbeat_at = now
        execution_row.fencing_token = fencing_token
        # Set once, on the first run: a retry keeps the original deadline.
        execution_row.execution_expires_at = (
            execution_row.execution_expires_at
            or started_at
            + timedelta(seconds=self._settings.execution_max_runtime_seconds)
        )
        execution_row.error_message = None
        execution_row.failure_type = None
        execution_row.runtime_session_cleanup_status = (
            RuntimeSessionCleanupStatus.NOT_REQUIRED
        )
        execution_row.runtime_abort_status = RuntimeAbortStatus.NOT_REQUIRED
        execution_row.updated_at = now
        execution_row.version += 1

    async def claim_handover(
        self, execution_id: UUID
    ) -> (
        tuple[Execution, RuntimeTargetORM, ExecutionLease, StepHandover] | None
    ):
        """Take over a running Step released or abandoned by another Worker.

        The Attempt continues under a new fence. Admission, Target health and
        capacity are not consulted: the Step already runs on its kernel.
        """

        now = utc_now()
        async with self._session_factory() as session, session.begin():
            # Another Worker holding the row is already claiming it.
            execution_row = await session.scalar(
                select(ExecutionORM)
                .where(ExecutionORM.id == execution_id)
                .options(selectinload(ExecutionORM.steps))
                .with_for_update(skip_locked=True)
            )
            if (
                execution_row is None
                or execution_row.status != ExecutionStatus.RUNNING
                or (
                    execution_row.lease_owner is not None
                    and execution_row.lease_expires_at is not None
                    and execution_row.lease_expires_at > now
                )
            ):
                return None
            attempt = await session.scalar(
                select(ExecutionAttemptORM)
                .where(
                    ExecutionAttemptORM.execution_id == execution_id,
                    ExecutionAttemptORM.status == AttemptStatus.RUNNING,
                )
                .with_for_update()
            )
            target = (
                await session.get(
                    RuntimeTargetORM, execution_row.runtime_target_id
                )
                if execution_row.runtime_target_id is not None
                else None
            )
            released = await session.get(ExecutionHandoverORM, execution_id)
            if released is None:
                return None
            if attempt is None or target is None:
                # Nothing to follow: lease recovery fails the Execution.
                await session.delete(released)
                return None
            handover = StepHandover(
                reason=released.reason, paused_since=released.paused_since
            )
            await session.delete(released)
            lease_expires = now + timedelta(
                seconds=self._settings.execution_lease_seconds
            )
            fencing_token = execution_row.fencing_token + 1
            for row in (execution_row, attempt):
                row.lease_owner = self._worker_id
                row.lease_expires_at = lease_expires
                row.heartbeat_at = now
                row.fencing_token = fencing_token
            execution_row.updated_at = now
            execution_row.version += 1
            return (
                execution_row.to_domain(),
                target,
                ExecutionLease(
                    execution_id=execution_id,
                    attempt_id=attempt.id,
                    owner=self._worker_id,
                    fencing_token=fencing_token,
                ),
                handover,
            )

    async def defer_retained_retry(
        self,
        lease: ExecutionLease,
        target_id: UUID,
        diagnostic: str,
    ) -> None:
        now = utc_now()
        async with self._session_factory() as session, session.begin():
            execution, attempt = await require_active_lease(session, lease)
            target = await session.scalar(
                select(RuntimeTargetORM)
                .where(RuntimeTargetORM.id == target_id)
                .with_for_update()
            )
            if execution.retry_strategy != RetryStrategy.FROM_FAILED_STEP:
                return
            require_execution_transition(
                execution.status, ExecutionStatus.QUEUED
            )
            execution.status = ExecutionStatus.QUEUED
            execution.error_message = "The retained Runtime Target is temporarily unavailable; waiting for recovery."
            execution.failure_type = FailureType.RUNTIME_UNAVAILABLE
            execution.lease_owner = None
            execution.lease_expires_at = None
            execution.heartbeat_at = None
            execution.updated_at = now
            execution.version += 1
            attempt.status = AttemptStatus.FAILED
            attempt.lease_owner = None
            attempt.lease_expires_at = None
            attempt.error_message = execution.error_message
            attempt.failure_type = FailureType.RUNTIME_UNAVAILABLE
            attempt.retry_strategy = RetryStrategy.FROM_FAILED_STEP
            attempt.runtime_session_cleanup_status = (
                RuntimeSessionCleanupStatus.NOT_REQUIRED
            )
            attempt.finished_at = now
            if execution.active_operation_id is not None:
                await session.execute(
                    update(ExecutionOperationORM)
                    .where(
                        ExecutionOperationORM.id
                        == execution.active_operation_id,
                        ExecutionOperationORM.status
                        == OperationStatus.RUNNING,
                    )
                    .values(
                        status=OperationStatus.QUEUED,
                        execution_attempt_id=None,
                        error_message=None,
                        started_at=None,
                        finished_at=None,
                        updated_at=now,
                    )
                )
            if target is not None:
                target.status = RuntimeTargetStatus.OFFLINE
                target.last_health_check_at = now
                target.last_health_error = diagnostic[:500]
                target.updated_at = now

    async def requeue_unstarted(
        self,
        lease: ExecutionLease,
        target_id: UUID,
        diagnostic: str,
        *,
        reserved_id: str | None = None,
    ) -> bool:
        """Queue again an Execution whose Target was unreachable at start.

        No code ran and no session exists, so another Target can take it.
        The Target goes OFFLINE now instead of at the next health probe,
        which also brings it back. False once the Execution was requeued
        ``MAX_START_REQUEUES`` times: the caller then fails it.
        """
        now = utc_now()
        async with self._session_factory() as session, session.begin():
            execution, attempt = await require_active_lease(session, lease)
            if (
                execution.runtime_session_id != reserved_id
                or attempt.runtime_session_id != reserved_id
            ):
                return False
            target = await session.scalar(
                select(RuntimeTargetORM)
                .where(RuntimeTargetORM.id == target_id)
                .with_for_update()
            )
            # DRAINING is operator intent; the probe never undoes it either.
            if (
                target is not None
                and target.status == RuntimeTargetStatus.ACTIVE
            ):
                target.status = RuntimeTargetStatus.OFFLINE
                target.last_health_check_at = now
                target.last_health_error = diagnostic[:500]
                target.updated_at = now
            requeued = await session.scalar(
                select(func.count(ExecutionAttemptORM.id)).where(
                    ExecutionAttemptORM.execution_id == execution.id,
                    ExecutionAttemptORM.error_message == START_REQUEUE_MESSAGE,
                )
            )
            if (requeued or 0) >= MAX_START_REQUEUES:
                return False
            require_execution_transition(
                execution.status, ExecutionStatus.QUEUED
            )
            execution.status = ExecutionStatus.QUEUED
            execution.error_message = START_REQUEUE_MESSAGE
            execution.failure_type = FailureType.RUNTIME_UNAVAILABLE
            execution.runtime_session_id = None
            attempt.runtime_session_id = None
            execution.runtime_target_id = None
            execution.lease_owner = None
            execution.lease_expires_at = None
            execution.heartbeat_at = None
            execution.updated_at = now
            execution.version += 1
            attempt.status = AttemptStatus.FAILED
            attempt.lease_owner = None
            attempt.lease_expires_at = None
            attempt.error_message = START_REQUEUE_MESSAGE
            attempt.failure_type = FailureType.RUNTIME_UNAVAILABLE
            attempt.retry_strategy = RetryStrategy.FROM_START
            attempt.runtime_session_cleanup_status = (
                RuntimeSessionCleanupStatus.NOT_REQUIRED
            )
            attempt.finished_at = now
            if execution.active_operation_id is not None:
                await session.execute(
                    update(ExecutionOperationORM)
                    .where(
                        ExecutionOperationORM.id
                        == execution.active_operation_id,
                        ExecutionOperationORM.status
                        == OperationStatus.RUNNING,
                    )
                    .values(
                        status=OperationStatus.QUEUED,
                        execution_attempt_id=None,
                        error_message=None,
                        started_at=None,
                        finished_at=None,
                        updated_at=now,
                    )
                )
            return True

    async def _fail_unavailable_retained_retry(
        self,
        session: AsyncSession,
        execution: ExecutionORM,
        now: datetime,
        error_message: str,
    ) -> None:
        require_execution_transition(execution.status, ExecutionStatus.FAILED)
        execution.status = ExecutionStatus.FAILED
        execution.error_message = error_message
        execution.failure_type = FailureType.RUNTIME_UNAVAILABLE
        execution.finished_at = now
        execution.updated_at = now
        execution.lease_owner = None
        execution.lease_expires_at = None
        execution.heartbeat_at = None
        execution.retry_strategy = RetryStrategy.FROM_START
        execution.retry_from_sequence = 0
        execution.retained_runtime_session_until = None
        execution.runtime_session_cleanup_status = (
            RuntimeSessionCleanupStatus.FAILED
        )
        execution.version += 1
        await skip_pending_steps(session, execution.id, now)
        await fail_active_operation_without_attempt(
            session,
            execution,
            now,
            error_message,
        )
        await add_execution_completed_event(session, execution.id)


async def _attach_run_steps(
    session: AsyncSession, execution: ExecutionORM
) -> None:
    """Give the claimed Execution the Steps its run reads, not its history.

    A MULTI run only executes its active Operation's Steps, and a session
    can hold up to 1000 earlier ones. Other runs get every Step.
    """
    statement = (
        select(ExecutionStepORM)
        .where(ExecutionStepORM.execution_id == execution.id)
        .order_by(ExecutionStepORM.sequence)
    )
    if (
        execution.operation_mode == OperationMode.MULTI
        and execution.active_operation_id is not None
        and not execution.finalization_requested
    ):
        statement = statement.where(
            ExecutionStepORM.operation_id == execution.active_operation_id
        )
    set_committed_value(
        execution, "steps", list(await session.scalars(statement))
    )


def _continues_waiting_multi(execution_row: ExecutionORM) -> bool:
    """A MULTI Execution whose kernel is kept for its next Operation."""
    return (
        execution_row.operation_mode == OperationMode.MULTI
        and execution_row.runtime_session_id is not None
        and execution_row.runtime_target_id is not None
    )


def _resumes_retained_session(execution_row: ExecutionORM) -> bool:
    """A FROM_FAILED_STEP retry that continues on the kernel it kept."""
    return (
        execution_row.retry_count > 0
        and execution_row.retry_strategy == RetryStrategy.FROM_FAILED_STEP
        and execution_row.retry_from_sequence is not None
        and execution_row.runtime_session_id is not None
        and execution_row.runtime_target_id is not None
    )


def _start_operation(
    operation: ExecutionOperationORM, attempt_id: UUID, now: datetime
) -> None:
    operation.status = OperationStatus.RUNNING
    operation.execution_attempt_id = attempt_id
    operation.started_at = now
    operation.updated_at = now

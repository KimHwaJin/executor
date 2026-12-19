"""Step and Runtime session handling shared by the SINGLE and MULTI runners."""

import asyncio
import logging
from uuid import UUID

from executor_service.domain.enums import (
    ArtifactStatus,
    ExecutionStatus,
    FailureType,
    RuntimeSessionCleanupStatus,
)
from executor_service.domain.models import Execution, ExecutionStep
from executor_service.domain.results import (
    ExecutionSourceReference,
    StepResultDescriptor,
)
from executor_service.domain.runtime import (
    ExecutionCompletionError,
    ReservableKernelDriver,
    RuntimeDriver,
    RuntimeKernelNotStartedError,
    RuntimeStorageSnapshot,
    RuntimeUnreachableError,
)
from executor_service.infrastructure.artifacts import ExecutionArtifactManager
from executor_service.infrastructure.execution_leases import (
    ExecutionLease,
    ExecutionLeaseLostError,
)
from executor_service.infrastructure.execution_worker.claiming import (
    ExecutionClaimer,
)
from executor_service.infrastructure.execution_worker.handover import (
    StepHandover,
    StepRun,
)
from executor_service.infrastructure.execution_worker.lease_heartbeat import (
    ExecutionLeaseWatch,
    LeaseHeartbeatManager,
)
from executor_service.infrastructure.execution_worker.notebook_projector import (
    NotebookProjector,
)
from executor_service.infrastructure.execution_worker.run_finalizer import (
    ExecutionRunFinalizer,
)
from executor_service.infrastructure.execution_worker.runtime_calls import (
    run_runtime_operation,
)
from executor_service.infrastructure.execution_worker.runtime_cleanup import (
    best_effort_session_stop,
)
from executor_service.infrastructure.execution_worker.step_executor import (
    ExecutionStepExecutor,
)
from executor_service.infrastructure.execution_worker.timings import phase
from executor_service.infrastructure.execution_worker.types import (
    RuntimeAbortResolution,
    StoredRuntimeExecutionTimeoutError,
    StoredRuntimeOutputLimitExceededError,
)
from executor_service.infrastructure.runtime_user_ids import RuntimeUserIds
from executor_service.infrastructure.workspace import ExecutionWorkspace
from executor_service.settings import Settings

logger = logging.getLogger(__name__)


class StepFlow:
    """Runs, records and cleans up Steps on one Runtime session."""

    def __init__(
        self,
        settings: Settings,
        artifacts: ExecutionArtifactManager,
        lease_heartbeat: LeaseHeartbeatManager,
        notebook_projector: NotebookProjector,
        step_executor: ExecutionStepExecutor,
        finalizer: ExecutionRunFinalizer,
        user_ids: RuntimeUserIds,
        claimer: ExecutionClaimer,
    ) -> None:
        self._settings = settings
        self._user_ids = user_ids
        self._claimer = claimer
        self._artifacts = artifacts
        self._lease_heartbeat = lease_heartbeat
        self._notebook_projector = notebook_projector
        self._step_executor = step_executor
        self._finalizer = finalizer

    async def prepare_workspace(
        self,
        driver: RuntimeDriver,
        execution: Execution,
        workspace: ExecutionWorkspace,
        target_id: UUID,
    ) -> None:
        """Create the Execution's folder on the Target, owned by its user."""
        owner_uid = await self._user_ids.resolve(
            execution.tenant_id, execution.user_id
        )
        await run_runtime_operation(
            "executor.runtime.workspace.prepare",
            driver.prepare_workspace(
                workspace.runtime_relative_path,
                workspace.owner_path,
                owner_uid,
            ),
            execution_id=execution.id,
            target_id=target_id,
        )

    async def reserve_session(
        self, driver: RuntimeDriver, lease: ExecutionLease
    ) -> str | None:
        if isinstance(driver, ReservableKernelDriver):
            session_id = await driver.reserve_session()
            await self._step_executor.reserve_runtime_session(
                lease, session_id
            )
            return session_id
        return None

    async def start_session(
        self,
        driver: RuntimeDriver,
        execution: Execution,
        workspace: ExecutionWorkspace,
        target_id: UUID,
        reserved_id: str | None,
    ) -> str:
        """Start a new kernel and return its runtime session ID."""
        if reserved_id is not None and isinstance(
            driver, ReservableKernelDriver
        ):
            await run_runtime_operation(
                "executor.runtime.session.start",
                driver.start_reserved_session(
                    reserved_id,
                    execution.runtime_profile,
                    workspace.runtime_relative_path,
                ),
                execution_id=execution.id,
                target_id=target_id,
            )
            return reserved_id
        return await run_runtime_operation(
            "executor.runtime.session.start",
            driver.start_session(
                execution.runtime_profile,
                workspace.runtime_relative_path,
            ),
            execution_id=execution.id,
            target_id=target_id,
        )

    async def requeue_unstarted(
        self,
        lease: ExecutionLease,
        target_id: UUID,
        driver: RuntimeDriver,
        session_id: str | None,
        error: Exception,
    ) -> bool:
        """Give an Execution whose kernel never started back to the queue.

        True when this job is done with it: requeued, or the lease is gone.
        """
        if session_id is None:
            if not isinstance(error, RuntimeUnreachableError):
                return False
        elif not isinstance(error, RuntimeKernelNotStartedError):
            return False
        try:
            requeued = await self._claimer.requeue_unstarted(
                lease,
                target_id,
                f"{type(error).__name__}: Runtime session start failed",
                reserved_id=session_id,
            )
        except ExecutionLeaseLostError:
            self.log_lease_lost(lease)
            return True
        if requeued and session_id is not None:
            # This ID is unique to the old attempt. An abandoned reservation
            # expires without launching a kernel if deletion cannot finish.
            try:
                async with asyncio.timeout(
                    self._settings.execution_shutdown_cleanup_seconds
                ):
                    await driver.delete_session(session_id)
            except Exception as exc:
                logger.warning(
                    "Could not release unused reservation execution_id=%s error_type=%s",
                    lease.execution_id,
                    type(exc).__name__,
                )
        return requeued

    async def start(
        self,
        driver: RuntimeDriver,
        workspace: ExecutionWorkspace,
        lease: ExecutionLease,
        sequence: int,
        left_by_previous: RuntimeStorageSnapshot | None = None,
    ) -> StepRun:
        """Record a Step's start and the storage it starts from.

        ``left_by_previous`` is the storage as the Step before it left it;
        nothing runs between the two, so it is not read again.
        """
        with phase("step_start"):
            return await self._step_executor.mark_started(
                lease,
                sequence,
                await self._artifacts.snapshot(driver, workspace)
                if left_by_previous is None
                else left_by_previous,
            )

    async def execute(
        self,
        driver: RuntimeDriver,
        runtime_session_id: str,
        code: str,
        *,
        step: ExecutionStep,
        run: StepRun,
        lease: ExecutionLease,
        source_reference: ExecutionSourceReference,
        handover: StepHandover | None,
        target_id: UUID,
        workspace: ExecutionWorkspace,
        heartbeat: ExecutionLeaseWatch,
    ) -> StepResultDescriptor:
        """Run one cell and wait for its stored result."""
        try:
            return await run_runtime_operation(
                "executor.runtime.code.execute",
                self._step_executor.execute(
                    driver,
                    runtime_session_id,
                    code,
                    run=run,
                    result_identity=self._step_executor.result_identity(
                        step, lease
                    ),
                    lease=lease,
                    source_reference=source_reference,
                    handover=handover,
                ),
                execution_id=lease.execution_id,
                target_id=target_id,
                sequence=step.sequence,
            )
        except asyncio.CancelledError:
            if not (self._step_executor.shutting_down or heartbeat.lost):
                # Keep files the interrupted cell wrote before the
                # cancellation path tears down the session. On shutdown the
                # next Worker registers them instead.
                await self.register_incomplete(
                    driver,
                    workspace,
                    lease,
                    step.sequence,
                    run.artifact_baseline,
                    allow_cancel_requested=True,
                )
            raise

    async def publish_success(
        self,
        driver: RuntimeDriver,
        runtime_session_id: str,
        workspace: ExecutionWorkspace,
        profile: str,
        lease: ExecutionLease,
        run: StepRun,
        *,
        last_in_operation: bool,
    ) -> RuntimeStorageSnapshot:
        """Release and register a Step whose success is committed.

        The notebook is rebuilt from the whole Execution, so it is written
        once, after the Operation's last Step. A failed, cancelled or
        interrupted Operation refreshes or invalidates it on its own path.

        Returns the storage as the Step left it, for the next Step to
        start from.
        """
        await self._step_executor.release(driver, runtime_session_id, run)
        if last_in_operation:
            await self._notebook_projector.project_required(
                driver, lease, profile, workspace
            )
        try:
            with phase("artifacts"):
                (
                    _registered,
                    left,
                ) = await self._artifacts.discover_and_register(
                    driver=driver,
                    workspace=workspace,
                    before=run.artifact_baseline,
                    lease=lease,
                    sequence=run.sequence,
                    status=ArtifactStatus.AVAILABLE,
                )
        except ExecutionLeaseLostError:
            raise
        except Exception as artifact_exc:
            await self._finalizer.record_artifact_failure(
                lease, run.sequence, artifact_exc
            )
            raise ExecutionCompletionError(
                "ARTIFACT_REGISTER"
            ) from artifact_exc
        return left

    async def abort(
        self,
        driver: RuntimeDriver,
        runtime_session_id: str,
        lease: ExecutionLease,
        sequence: int,
        exc: StoredRuntimeExecutionTimeoutError
        | StoredRuntimeOutputLimitExceededError,
    ) -> tuple[FailureType, RuntimeAbortResolution]:
        """Interrupt a Step that hit a limit and record its failure."""
        if isinstance(exc, StoredRuntimeOutputLimitExceededError):
            failure_type = FailureType.OUTPUT_LIMIT_EXCEEDED
        elif exc.scope == "Step":
            failure_type = FailureType.STEP_TIMEOUT
        else:
            failure_type = FailureType.OPERATION_TIMEOUT
        resolution = await self._finalizer.resolve_runtime_abort(
            lease, driver, runtime_session_id, failure_type
        )
        await self._step_executor.mark_failed(
            lease, sequence, exc.stored_result, str(exc)
        )
        return failure_type, resolution

    async def record_failure_evidence(
        self,
        driver: RuntimeDriver,
        workspace: ExecutionWorkspace,
        profile: str,
        lease: ExecutionLease,
        sequence: int,
        before: RuntimeStorageSnapshot,
    ) -> None:
        await self._notebook_projector.project_after_failure(
            driver, lease, profile, workspace
        )
        await self.register_incomplete(
            driver, workspace, lease, sequence, before
        )

    async def keep_failure_notebook(
        self,
        driver: RuntimeDriver,
        workspace: ExecutionWorkspace,
        profile: str,
        lease: ExecutionLease,
        failure: Exception,
    ) -> None:
        """Save what ran so far before a failure outside a cell ends the run.

        Without this the Steps that did succeed would leave no notebook:
        it is otherwise written only when an Operation ends.
        """
        if isinstance(
            failure, ExecutionCompletionError
        ) and failure.phase.startswith("NOTEBOOK_"):
            # Saving the notebook is what failed; its error is recorded.
            return
        await self._notebook_projector.project_after_failure(
            driver, lease, profile, workspace
        )

    async def register_incomplete(
        self,
        driver: RuntimeDriver,
        workspace: ExecutionWorkspace,
        lease: ExecutionLease,
        sequence: int,
        before: RuntimeStorageSnapshot,
        *,
        allow_cancel_requested: bool = False,
    ) -> None:
        """Keep files an interrupted or failed cell wrote, best effort."""
        try:
            await self._artifacts.discover_and_register(
                driver=driver,
                workspace=workspace,
                before=before,
                lease=lease,
                sequence=sequence,
                status=ArtifactStatus.INCOMPLETE,
                allow_cancel_requested=allow_cancel_requested,
            )
        except Exception as artifact_exc:
            await self._finalizer.record_artifact_failure(
                lease, sequence, artifact_exc
            )
            logger.warning(
                "Incomplete Artifact registration failed execution_id=%s"
                " sequence=%s",
                lease.execution_id,
                sequence,
            )

    async def complete_session(
        self,
        driver: RuntimeDriver,
        runtime_session_id: str,
        lease: ExecutionLease,
        target_id: UUID,
    ) -> None:
        await self._lease_heartbeat.assert_execution(lease)
        await run_runtime_operation(
            "executor.runtime.session.delete",
            self._finalizer.release_completed_session(
                lease, driver, runtime_session_id
            ),
            execution_id=lease.execution_id,
            target_id=target_id,
        )
        await self._finalizer.finalize(
            lease,
            ExecutionStatus.SUCCEEDED,
            runtime_session_cleanup_status=RuntimeSessionCleanupStatus.SUCCEEDED,
        )

    async def hand_off_cancelled(
        self, lease: ExecutionLease, run_in_flight: StepRun | None
    ) -> bool:
        """Leave a cancelled job to its new owner; True if one took it."""
        if await self._finalizer.cancellation_owns_terminal(
            lease.execution_id
        ):
            # The cancellation job exclusively owns Runtime cleanup and the
            # CANCELLED transition; this job only preserved cell evidence.
            await self._finalizer.release_for_cancellation(lease)
            return True
        # On shutdown the kernel keeps running and another Worker follows it.
        return (
            self._step_executor.shutting_down
            and run_in_flight is not None
            and await self._finalizer.release_for_handover(lease)
        )

    async def stop_session(
        self,
        driver: RuntimeDriver,
        runtime_session_id: str | None,
        lease: ExecutionLease,
    ) -> RuntimeSessionCleanupStatus:
        """Stop the session if this Worker still owns the Execution."""
        if runtime_session_id is None or not (
            await self._lease_heartbeat.owns_execution(lease)
        ):
            return RuntimeSessionCleanupStatus.NOT_REQUIRED
        try:
            async with asyncio.timeout(
                self._settings.execution_shutdown_cleanup_seconds
            ):
                return await best_effort_session_stop(
                    driver,
                    runtime_session_id,
                    lease=lease,
                    diagnostics=self._finalizer.diagnostics,
                )
        except TimeoutError:
            logger.warning(
                "Runtime session cleanup exceeded the Worker shutdown deadline"
                " execution_id=%s",
                lease.execution_id,
            )
            return RuntimeSessionCleanupStatus.FAILED

    @staticmethod
    def log_lease_lost(lease: ExecutionLease) -> None:
        logger.warning(
            "Execution Worker lost its lease fence; stale results were discarded"
            " execution_id=%s execution_attempt_id=%s fencing_token=%s",
            lease.execution_id,
            lease.attempt_id,
            lease.fencing_token,
        )

    def release_lost_lease(
        self, lease: ExecutionLease, heartbeat: ExecutionLeaseWatch
    ) -> bool:
        """Leave a run whose lease another Worker took.

        That Worker owns the Execution, its session and its outcome, so
        this job touches neither. True when the job can end quietly.
        """
        self.log_lease_lost(lease)
        return heartbeat.release()

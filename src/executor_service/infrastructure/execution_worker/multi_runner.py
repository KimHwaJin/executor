"""MULTI Execution Runtime runner."""

import asyncio
import logging
from dataclasses import dataclass
from uuid import UUID

from executor_service.domain.enums import (
    ExecutionStatus,
    FailureType,
    OperationStatus,
    RetryStrategy,
    StepStatus,
)
from executor_service.domain.models import Execution, ExecutionStep
from executor_service.domain.results import (
    ExecutionResultStore,
    ExecutionSourceReference,
)
from executor_service.domain.runtime import (
    RuntimeDriver,
    RuntimeStorageSnapshot,
)
from executor_service.infrastructure.db.models import RuntimeTargetORM
from executor_service.infrastructure.execution_leases import (
    ExecutionLease,
    ExecutionLeaseLostError,
)
from executor_service.infrastructure.execution_worker.failure_policy import (
    failure_policy,
    safe_error,
)
from executor_service.infrastructure.execution_worker.handover import (
    StepHandover,
    StepRun,
)
from executor_service.infrastructure.execution_worker.lease_heartbeat import (
    ExecutionLeaseWatch,
    LeaseHeartbeatManager,
)
from executor_service.infrastructure.execution_worker.multi_operation_state import (
    MultiOperationState,
)
from executor_service.infrastructure.execution_worker.notebook_projector import (
    NotebookProjector,
)
from executor_service.infrastructure.execution_worker.run_finalizer import (
    ExecutionRunFinalizer,
)
from executor_service.infrastructure.execution_worker.step_executor import (
    ExecutionStepExecutor,
)
from executor_service.infrastructure.execution_worker.step_flow import (
    StepFlow,
)
from executor_service.infrastructure.execution_worker.types import (
    StoredRuntimeExecutionError,
    StoredRuntimeExecutionTimeoutError,
    StoredRuntimeOutputLimitExceededError,
    StoredStepFailure,
)
from executor_service.infrastructure.runtime_diagnostics import (
    log_runtime_failure,
)
from executor_service.infrastructure.runtime_drivers import (
    RuntimeDriverProvider,
)
from executor_service.infrastructure.workspace import (
    ExecutionWorkspace,
    WorkspaceManager,
)

logger = logging.getLogger(__name__)


@dataclass
class _MultiJob:
    """One claimed MULTI Operation and how far its run has got."""

    execution: Execution
    target: RuntimeTargetORM
    lease: ExecutionLease
    driver: RuntimeDriver
    heartbeat: ExecutionLeaseWatch
    runtime_session_id: str | None
    # Set once the folder exists on the Target, so a notebook can be
    # saved there.
    workspace: ExecutionWorkspace | None = None
    # The Step whose result is not yet committed; another Worker can take
    # it over when this one stops.
    run_in_flight: StepRun | None = None


@dataclass(frozen=True)
class _OperationStep:
    """One Step of the active Operation, ready to run."""

    step: ExecutionStep
    code: str
    source_reference: ExecutionSourceReference
    run: StepRun
    handover: StepHandover | None
    last: bool


class MultiExecutionRunner:
    """Runs one appended MULTI Operation on a retained Runtime session.

    ``run`` holds the failure policy for the whole Execution;
    ``_run_operation`` is the success path. A failing Step ends only its
    Operation, so the kernel stays for the next one.
    """

    def __init__(
        self,
        result_store: ExecutionResultStore,
        workspace: WorkspaceManager,
        lease_heartbeat: LeaseHeartbeatManager,
        notebook_projector: NotebookProjector,
        step_executor: ExecutionStepExecutor,
        finalizer: ExecutionRunFinalizer,
        operation_state: MultiOperationState,
        driver_provider: RuntimeDriverProvider,
        steps: StepFlow,
    ) -> None:
        self._result_store = result_store
        self._workspace = workspace
        self._lease_heartbeat = lease_heartbeat
        self._notebook_projector = notebook_projector
        self._step_executor = step_executor
        self._finalizer = finalizer
        self._multi_operation_state = operation_state
        self._driver_provider = driver_provider
        self._steps = steps

    async def run(
        self,
        execution: Execution,
        target: RuntimeTargetORM,
        lease: ExecutionLease,
        handover: StepHandover | None = None,
    ) -> bool:
        """Run the Operation; False if it went back to the queue instead."""
        driver = self._driver_provider.create(target)
        job = _MultiJob(
            execution,
            target,
            lease,
            driver,
            self._lease_heartbeat.watch_execution(lease),
            execution.runtime_session_id,
        )
        try:
            await self._run_operation(job, handover)
        except asyncio.CancelledError:
            if job.heartbeat.lost:
                if self._steps.release_lost_lease(lease, job.heartbeat):
                    return False
                raise
            if not await self._steps.hand_off_cancelled(
                lease, job.run_in_flight
            ):
                await self._finalizer.finalize(
                    lease,
                    ExecutionStatus.FAILED,
                    "Executor worker stopped while a MULTI Operation Step was running.",
                    failure_type=FailureType.WORKER_SHUTDOWN,
                    retry_strategy=RetryStrategy.NOT_RETRYABLE,
                    runtime_session_cleanup_status=(
                        await self._steps.stop_session(
                            driver, job.runtime_session_id, lease
                        )
                    ),
                )
            raise
        except ExecutionLeaseLostError:
            self._steps.log_lease_lost(lease)
            return False
        except Exception as exc:
            if (
                not execution.finalization_requested
                and await self._steps.requeue_unstarted(
                    lease, target.id, driver, job.runtime_session_id, exc
                )
            ):
                # Nothing ran yet: another Target can start the Execution.
                return False
            await self._finish_failed(job, exc)
        finally:
            await job.heartbeat.stop()
            await driver.close()
        return True

    async def _run_operation(
        self, job: _MultiJob, handover: StepHandover | None
    ) -> None:
        execution, lease, driver = job.execution, job.lease, job.driver
        workspace = self._workspace.plan(execution)
        taken_over: StepRun | None = None
        if handover is not None:
            job.workspace = workspace
            taken_over = await self._step_executor.load_run(lease)
        else:
            await self._open_session(job, workspace)
        runtime_session_id = job.runtime_session_id
        if runtime_session_id is None:
            raise ValueError("MULTI Execution has no Runtime session.")
        profile = execution.runtime_profile
        if taken_over is None and execution.finalization_requested:
            # Finalize succeeds only if shared storage still holds every
            # result, so nothing is taken from memory here.
            await self._notebook_projector.project_required(
                driver, lease, profile, workspace, reread=True
            )
            await self._steps.complete_session(
                driver, runtime_session_id, lease, job.target.id
            )
            return

        operation_id = execution.active_operation_id
        if operation_id is None:
            raise ValueError("Queued MULTI execution has no active Operation.")
        pending_steps = self._steps_to_run(execution, operation_id, taken_over)
        source_references = {
            step.sequence: self._step_executor.source_reference(step)
            for step in pending_steps
        }
        left: RuntimeStorageSnapshot | None = None
        for pending in pending_steps:
            source_reference = source_references[pending.sequence]
            code = await self._result_store.read_source(source_reference)
            if taken_over is not None:
                step_run, step_handover = taken_over, handover
                taken_over = None
            else:
                step_run = await self._steps.start(
                    driver, workspace, lease, pending.sequence, left
                )
                step_handover = None
            left = await self._run_step(
                job,
                runtime_session_id,
                workspace,
                operation_id,
                _OperationStep(
                    pending,
                    code,
                    source_reference,
                    step_run,
                    step_handover,
                    last=pending is pending_steps[-1],
                ),
            )
            if left is None:
                return
        await self._multi_operation_state.complete(
            lease,
            operation_id,
            OperationStatus.SUCCEEDED,
        )

    async def _open_session(
        self, job: _MultiJob, workspace: ExecutionWorkspace
    ) -> None:
        """Prepare the workspace and start the kernel on the first Operation."""
        await self._steps.prepare_workspace(
            job.driver, job.execution, workspace, job.target.id
        )
        job.workspace = workspace
        if job.runtime_session_id is None:
            job.runtime_session_id = await self._steps.reserve_session(
                job.driver, job.lease
            )
            job.runtime_session_id = await self._steps.start_session(
                job.driver,
                job.execution,
                workspace,
                job.target.id,
                job.runtime_session_id,
            )
        await self._step_executor.record_runtime_session(
            job.lease,
            job.runtime_session_id,
            workspace.runtime_relative_path,
            workspace.notebook_path,
        )

    @staticmethod
    def _steps_to_run(
        execution: Execution,
        operation_id: UUID,
        taken_over: StepRun | None,
    ) -> list[ExecutionStep]:
        """The active Operation's PENDING Steps, plus one taken over."""
        pending_steps = sorted(
            (
                step
                for step in execution.steps
                if step.operation_id == operation_id
                and (
                    step.status == StepStatus.PENDING
                    or (
                        taken_over is not None
                        and step.sequence == taken_over.sequence
                    )
                )
            ),
            key=lambda step: step.sequence,
        )
        if not pending_steps:
            raise ValueError("Queued MULTI Operation has no pending Step.")
        return pending_steps

    async def _run_step(
        self,
        job: _MultiJob,
        runtime_session_id: str,
        workspace: ExecutionWorkspace,
        operation_id: UUID,
        current: _OperationStep,
    ) -> RuntimeStorageSnapshot | None:
        """Run one Step and return the storage as it left it.

        None when its failure already ended the Operation.
        """
        lease, driver = job.lease, job.driver
        sequence = current.step.sequence
        job.run_in_flight = current.run
        try:
            result = await self._steps.execute(
                driver,
                runtime_session_id,
                current.code,
                step=current.step,
                run=current.run,
                lease=lease,
                source_reference=current.source_reference,
                handover=current.handover,
                target_id=job.target.id,
                workspace=workspace,
                heartbeat=job.heartbeat,
            )
        except (
            StoredRuntimeExecutionTimeoutError,
            StoredRuntimeOutputLimitExceededError,
        ) as exc:
            await self._abort_operation(
                job, runtime_session_id, workspace, operation_id, current, exc
            )
            return None
        except StoredRuntimeExecutionError as exc:
            await self._step_executor.mark_failed(
                lease, sequence, exc.stored_result, str(exc)
            )
            job.run_in_flight = None
            await self._step_executor.release(
                driver, runtime_session_id, current.run
            )
            await self._end_operation_after_failure(
                job, workspace, operation_id, current
            )
            await self._multi_operation_state.complete(
                lease,
                operation_id,
                OperationStatus.FAILED,
                error_message=str(exc),
                failure_type=FailureType.TOOL_ERROR,
            )
            return None
        except StoredStepFailure as exc:
            if exc.stored_result is not None:
                await self._step_executor.mark_failed(
                    lease,
                    sequence,
                    exc.stored_result,
                    safe_error(exc),
                    retryable=False,
                )
            raise
        await self._step_executor.mark_succeeded(lease, sequence, result)
        job.run_in_flight = None
        return await self._steps.publish_success(
            driver,
            runtime_session_id,
            workspace,
            job.execution.runtime_profile,
            lease,
            current.run,
            last_in_operation=current.last,
        )

    async def _abort_operation(
        self,
        job: _MultiJob,
        runtime_session_id: str,
        workspace: ExecutionWorkspace,
        operation_id: UUID,
        current: _OperationStep,
        exc: StoredRuntimeExecutionTimeoutError
        | StoredRuntimeOutputLimitExceededError,
    ) -> None:
        """Stop a Step that timed out or wrote too much output.

        If the kernel survives the abort only the Operation fails;
        otherwise the whole Execution does.
        """
        failure_type, resolution = await self._steps.abort(
            job.driver,
            runtime_session_id,
            job.lease,
            current.step.sequence,
            exc,
        )
        await self._end_operation_after_failure(
            job, workspace, operation_id, current
        )
        if resolution.retain_session:
            await self._multi_operation_state.complete(
                job.lease,
                operation_id,
                OperationStatus.FAILED,
                error_message=str(exc),
                failure_type=failure_type,
            )
            return
        await self._finalizer.finalize(
            job.lease,
            ExecutionStatus.FAILED,
            str(exc),
            failure_type=failure_type,
            retry_strategy=RetryStrategy.NOT_RETRYABLE,
            runtime_session_cleanup_status=resolution.cleanup_status,
        )

    async def _end_operation_after_failure(
        self,
        job: _MultiJob,
        workspace: ExecutionWorkspace,
        operation_id: UUID,
        current: _OperationStep,
    ) -> None:
        """Skip the Operation's remaining Steps and keep failure evidence."""
        sequence = current.step.sequence
        await self._multi_operation_state.skip_steps_after(
            job.lease, operation_id, sequence
        )
        await self._steps.record_failure_evidence(
            job.driver,
            workspace,
            job.execution.runtime_profile,
            job.lease,
            sequence,
            current.run.artifact_baseline,
        )

    async def _finish_failed(self, job: _MultiJob, exc: Exception) -> None:
        """End the Execution after a failure outside any one Step."""
        await self._finalizer.record_execution_failure(job.lease, exc)
        log_runtime_failure(
            logger,
            exc,
            phase="EXECUTION_RUN",
            execution_id=job.execution.id,
            attempt_id=job.lease.attempt_id,
            operation_id=job.execution.active_operation_id,
            target_id=job.target.id,
            runtime_session_id=job.runtime_session_id,
        )
        if job.workspace is not None:
            await self._steps.keep_failure_notebook(
                job.driver,
                job.workspace,
                job.execution.runtime_profile,
                job.lease,
                exc,
            )
        await self._finalizer.finalize(
            job.lease,
            ExecutionStatus.FAILED,
            safe_error(exc),
            failure_type=failure_policy(exc, False)[0],
            retry_strategy=RetryStrategy.NOT_RETRYABLE,
            runtime_session_cleanup_status=await self._steps.stop_session(
                job.driver, job.runtime_session_id, job.lease
            ),
        )

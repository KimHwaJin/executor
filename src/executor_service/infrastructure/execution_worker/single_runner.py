"""SINGLE Execution Runtime runner."""

import asyncio
import logging
from dataclasses import dataclass

from executor_service.domain.enums import (
    ExecutionStatus,
    FailureType,
    RetryStrategy,
    RuntimeSessionCleanupStatus,
)
from executor_service.domain.models import Execution, ExecutionStep
from executor_service.domain.results import (
    ExecutionResultStore,
    ExecutionSourceReference,
)
from executor_service.domain.runtime import (
    RuntimeDriver,
    RuntimeDriverError,
    RuntimeExecutionError,
    RuntimeStorageSnapshot,
)
from executor_service.infrastructure.db.models import RuntimeTargetORM
from executor_service.infrastructure.execution_leases import (
    ExecutionLease,
    ExecutionLeaseLostError,
)
from executor_service.infrastructure.execution_worker.claiming import (
    ExecutionClaimer,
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
from executor_service.infrastructure.execution_worker.notebook_projector import (
    NotebookProjector,
)
from executor_service.infrastructure.execution_worker.run_finalizer import (
    ExecutionRunFinalizer,
)
from executor_service.infrastructure.execution_worker.runtime_calls import (
    run_runtime_operation,
)
from executor_service.infrastructure.execution_worker.step_executor import (
    ExecutionStepExecutor,
)
from executor_service.infrastructure.execution_worker.step_flow import (
    StepFlow,
)
from executor_service.infrastructure.execution_worker.types import (
    RetainedRuntimeSessionLostError,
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
class _SingleJob:
    """One claimed SINGLE Execution and how far its run has got.

    The failure handlers in ``run`` read the progress fields to decide
    whether to keep the kernel and where a retry should resume.
    """

    execution: Execution
    target: RuntimeTargetORM
    lease: ExecutionLease
    driver: RuntimeDriver
    heartbeat: ExecutionLeaseWatch
    runtime_session_id: str | None = None
    workspace: ExecutionWorkspace | None = None
    # The folder exists on the Target, so a notebook can be saved there.
    workspace_ready: bool = False
    # The notebook already holds the failure that is ending this run.
    notebook_kept: bool = False
    # The Step whose result is not yet committed; another Worker can take
    # it over when this one stops.
    run_in_flight: StepRun | None = None
    failed_sequence: int | None = None
    failed_run: StepRun | None = None


@dataclass(frozen=True)
class _Cells:
    """The planned Steps of a SINGLE Execution, read once before running."""

    steps: dict[int, ExecutionStep]
    sources: dict[int, ExecutionSourceReference]
    code: list[str]


class SingleExecutionRunner:
    """Runs a claimed SINGLE Execution from source through finalization.

    ``run`` holds the failure policy; ``_run_steps`` is the success path.
    """

    def __init__(
        self,
        result_store: ExecutionResultStore,
        workspace: WorkspaceManager,
        claimer: ExecutionClaimer,
        lease_heartbeat: LeaseHeartbeatManager,
        notebook_projector: NotebookProjector,
        step_executor: ExecutionStepExecutor,
        finalizer: ExecutionRunFinalizer,
        driver_provider: RuntimeDriverProvider,
        steps: StepFlow,
    ) -> None:
        self._result_store = result_store
        self._workspace = workspace
        self._claimer = claimer
        self._lease_heartbeat = lease_heartbeat
        self._notebook_projector = notebook_projector
        self._step_executor = step_executor
        self._finalizer = finalizer
        self._driver_provider = driver_provider
        self._steps = steps

    async def run(
        self,
        execution: Execution,
        target: RuntimeTargetORM,
        lease: ExecutionLease,
        handover: StepHandover | None = None,
    ) -> bool:
        """Run the Execution; False if it went back to the queue instead."""
        driver = self._driver_provider.create(target)
        job = _SingleJob(
            execution,
            target,
            lease,
            driver,
            self._lease_heartbeat.watch_execution(lease),
        )
        try:
            return await self._run_steps(job, handover)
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
                    "Executor worker stopped while the execution was running.",
                    failure_type=FailureType.WORKER_SHUTDOWN,
                    retry_strategy=RetryStrategy.FROM_START,
                    runtime_session_cleanup_status=(
                        await self._steps.stop_session(
                            driver, job.runtime_session_id, lease
                        )
                    ),
                )
            raise
        except (
            StoredRuntimeExecutionTimeoutError,
            StoredRuntimeOutputLimitExceededError,
        ) as exc:
            await self._finish_aborted(job, exc)
        except ExecutionLeaseLostError:
            self._steps.log_lease_lost(lease)
            return False
        except Exception as exc:
            if await self._steps.requeue_unstarted(
                lease, target.id, driver, job.runtime_session_id, exc
            ):
                # Nothing ran yet: another Target can start the Execution.
                return False
            await self._finish_failed(job, exc)
        finally:
            await job.heartbeat.stop()
            await driver.close()
        return True

    async def _run_steps(
        self, job: _SingleJob, handover: StepHandover | None
    ) -> bool:
        """Run every remaining Step; False if the retry was deferred."""
        execution, lease = job.execution, job.lease
        resume = handover is None and self._resumes_retained_session(execution)
        if resume:
            job.runtime_session_id = execution.runtime_session_id
            if not await self._retained_session_ready(job):
                return False
        workspace = job.workspace = self._workspace.plan(execution)
        cells = await self._read_cells(execution)
        taken_over: StepRun | None = None
        if handover is not None:
            job.runtime_session_id = execution.runtime_session_id
            job.workspace_ready = True
            taken_over = await self._step_executor.load_run(lease)
            start_sequence: int | None = taken_over.sequence
        else:
            start_sequence = await self._open_session(job, cells, resume)
        runtime_session_id = job.runtime_session_id
        if runtime_session_id is None or start_sequence is None:
            raise RuntimeError("Runtime session ID was not established.")
        left: RuntimeStorageSnapshot | None = None
        for sequence in range(start_sequence, len(cells.code)):
            if taken_over is not None:
                step_run, step_handover = taken_over, handover
                taken_over = None
            else:
                step_run = await self._steps.start(
                    job.driver, workspace, lease, sequence, left
                )
                step_handover = None
            left = await self._run_step(
                job,
                runtime_session_id,
                cells,
                sequence,
                step_run,
                step_handover,
            )
        await self._steps.complete_session(
            job.driver, runtime_session_id, lease, job.target.id
        )
        return True

    @staticmethod
    def _resumes_retained_session(execution: Execution) -> bool:
        """A FROM_FAILED_STEP retry continues on the kernel it kept."""
        return (
            execution.retry_count > 0
            and execution.retry_strategy == RetryStrategy.FROM_FAILED_STEP
            and execution.retry_from_sequence is not None
            and execution.runtime_session_id is not None
        )

    async def _retained_session_ready(self, job: _SingleJob) -> bool:
        """Check the kept kernel still exists before resuming on it.

        False when the Target could not answer and the retry was deferred.
        A kernel that is gone fails the retry.
        """
        runtime_session_id = job.runtime_session_id
        if runtime_session_id is None:
            raise RuntimeError("Retained retry has no Runtime session.")
        try:
            session_exists = await run_runtime_operation(
                "executor.runtime.session.exists",
                job.driver.session_exists(runtime_session_id),
                execution_id=job.execution.id,
                target_id=job.target.id,
            )
        except RuntimeDriverError as exc:
            await self._claimer.defer_retained_retry(
                job.lease,
                job.target.id,
                f"{type(exc).__name__}: retained runtime session preflight failed",
            )
            return False
        if not session_exists:
            raise RetainedRuntimeSessionLostError(
                "The retained Runtime session no longer exists."
            )
        return True

    async def _read_cells(self, execution: Execution) -> _Cells:
        steps = {step.sequence: step for step in execution.steps}
        sources = {
            sequence: self._step_executor.source_reference(step)
            for sequence, step in steps.items()
        }
        code = [
            await self._result_store.read_source(sources[sequence])
            for sequence in range(len(steps))
        ]
        return _Cells(steps, sources, code)

    async def _open_session(
        self, job: _SingleJob, cells: _Cells, resume: bool
    ) -> int | None:
        """Prepare the workspace, then start or reuse a kernel.

        Returns the sequence of the first Step to run.
        """
        execution, lease, driver = job.execution, job.lease, job.driver
        workspace = job.workspace
        if workspace is None:
            raise RuntimeError("Workspace was not planned.")
        await self._steps.prepare_workspace(
            driver, execution, workspace, job.target.id
        )
        job.workspace_ready = True
        await self._step_executor.ensure_count(lease, len(cells.code))
        if not resume:
            job.runtime_session_id = await self._steps.reserve_session(
                driver, lease
            )
            job.runtime_session_id = await self._steps.start_session(
                driver,
                execution,
                workspace,
                job.target.id,
                job.runtime_session_id,
            )
        if job.runtime_session_id is None:
            raise RuntimeError("Runtime session ID was not established.")
        await self._step_executor.record_runtime_session(
            lease,
            job.runtime_session_id,
            workspace.runtime_relative_path,
            workspace.notebook_path,
        )
        return execution.retry_from_sequence if resume else 0

    async def _run_step(
        self,
        job: _SingleJob,
        runtime_session_id: str,
        cells: _Cells,
        sequence: int,
        step_run: StepRun,
        handover: StepHandover | None,
    ) -> RuntimeStorageSnapshot:
        """Run one Step, record its result and return the storage it left.

        A failing Step is recorded here and re-raised for ``run`` to end the
        Execution; ``job`` remembers which Step failed.
        """
        lease, driver = job.lease, job.driver
        workspace = job.workspace
        if workspace is None:
            raise RuntimeError("Workspace was not planned.")
        profile = job.execution.runtime_profile
        job.run_in_flight = step_run
        try:
            result = await self._steps.execute(
                driver,
                runtime_session_id,
                cells.code[sequence],
                step=cells.steps[sequence],
                run=step_run,
                lease=lease,
                source_reference=cells.sources[sequence],
                handover=handover,
                target_id=job.target.id,
                workspace=workspace,
                heartbeat=job.heartbeat,
            )
        except (
            StoredRuntimeExecutionTimeoutError,
            StoredRuntimeOutputLimitExceededError,
        ):
            job.failed_sequence = sequence
            job.failed_run = step_run
            raise
        except StoredRuntimeExecutionError as exc:
            job.failed_sequence = sequence
            await self._step_executor.mark_failed(
                lease, sequence, exc.stored_result, str(exc)
            )
            job.run_in_flight = None
            await self._step_executor.release(
                driver, runtime_session_id, step_run
            )
            await self._steps.record_failure_evidence(
                driver,
                workspace,
                profile,
                lease,
                sequence,
                step_run.artifact_baseline,
            )
            job.notebook_kept = True
            raise
        except StoredStepFailure as exc:
            job.failed_sequence = sequence
            if exc.stored_result is not None:
                await self._step_executor.mark_failed(
                    lease,
                    sequence,
                    exc.stored_result,
                    safe_error(exc),
                    retryable=(
                        failure_policy(exc, False)[1]
                        != RetryStrategy.NOT_RETRYABLE
                    ),
                )
            raise
        await self._step_executor.mark_succeeded(lease, sequence, result)
        job.run_in_flight = None
        return await self._steps.publish_success(
            driver,
            runtime_session_id,
            workspace,
            profile,
            lease,
            step_run,
            last_in_operation=sequence == len(cells.code) - 1,
        )

    async def _finish_aborted(
        self,
        job: _SingleJob,
        exc: StoredRuntimeExecutionTimeoutError
        | StoredRuntimeOutputLimitExceededError,
    ) -> None:
        """End an Execution whose Step timed out or wrote too much output."""
        if (
            job.runtime_session_id is None
            or job.failed_sequence is None
            or job.failed_run is None
            or job.workspace is None
        ):
            raise RuntimeError(
                "Runtime abort workflow has no active session or Step."
            ) from exc
        failure_type, resolution = await self._steps.abort(
            job.driver,
            job.runtime_session_id,
            job.lease,
            job.failed_sequence,
            exc,
        )
        await self._steps.record_failure_evidence(
            job.driver,
            job.workspace,
            job.execution.runtime_profile,
            job.lease,
            job.failed_sequence,
            job.failed_run.artifact_baseline,
        )
        await self._finalizer.finalize(
            job.lease,
            ExecutionStatus.FAILED,
            str(exc),
            retain_session=resolution.retain_session,
            retry_from_sequence=job.failed_sequence,
            failure_type=failure_type,
            retry_strategy=resolution.retry_strategy,
            runtime_session_cleanup_status=resolution.cleanup_status,
        )

    async def _finish_failed(self, job: _SingleJob, exc: Exception) -> None:
        """End a failed Execution, keeping the kernel when a cell failed."""
        await self._finalizer.record_execution_failure(job.lease, exc)
        log_runtime_failure(
            logger,
            exc,
            phase="EXECUTION_RUN",
            execution_id=job.execution.id,
            attempt_id=job.lease.attempt_id,
            target_id=job.target.id,
            runtime_session_id=job.runtime_session_id,
            sequence=job.failed_sequence,
        )
        # A cell error leaves the kernel usable: keep it for a
        # FROM_FAILED_STEP retry.
        retain_session = (
            isinstance(exc, RuntimeExecutionError)
            and job.runtime_session_id is not None
            and job.failed_sequence is not None
        )
        failure_type, retry_strategy = failure_policy(exc, retain_session)
        if (
            job.workspace is not None
            and job.workspace_ready
            and not job.notebook_kept
        ):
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
            retain_session=retain_session,
            retry_from_sequence=job.failed_sequence,
            failure_type=failure_type,
            retry_strategy=retry_strategy,
            runtime_session_cleanup_status=(
                RuntimeSessionCleanupStatus.NOT_REQUIRED
                if retain_session
                else await self._steps.stop_session(
                    job.driver, job.runtime_session_id, job.lease
                )
            ),
        )

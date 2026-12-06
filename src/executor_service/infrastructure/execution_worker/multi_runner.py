"""MULTI Execution Runtime runner."""

import asyncio
import logging

from executor_service.domain.enums import (
    ExecutionStatus,
    FailureType,
    OperationStatus,
    RetryStrategy,
    StepStatus,
)
from executor_service.domain.models import Execution
from executor_service.domain.results import ExecutionResultStore
from executor_service.domain.runtime import RuntimeUnreachableError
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
from executor_service.infrastructure.runtime_user_ids import RuntimeUserIds
from executor_service.infrastructure.workspace import WorkspaceManager

logger = logging.getLogger(__name__)


class MultiExecutionRunner:
    """Runs one appended MULTI Operation on a retained Runtime session."""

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
        user_ids: RuntimeUserIds,
        claimer: ExecutionClaimer,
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
        self._user_ids = user_ids
        self._claimer = claimer

    async def run(
        self,
        execution: Execution,
        target: RuntimeTargetORM,
        lease: ExecutionLease,
        handover: StepHandover | None = None,
    ) -> None:
        driver = self._driver_provider.create(target)
        heartbeat = self._lease_heartbeat.watch_execution(lease)
        runtime_session_id = execution.runtime_session_id
        # The Step whose result is not yet committed; another Worker can
        # take it over when this one stops.
        run_in_flight: StepRun | None = None
        try:
            workspace = self._workspace.plan(execution)
            taken_over: StepRun | None = None
            if handover is not None:
                taken_over = await self._step_executor.load_run(lease)
            else:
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
                    target_id=target.id,
                )
                if runtime_session_id is None:
                    runtime_session_id = await run_runtime_operation(
                        "executor.runtime.session.start",
                        driver.start_session(
                            execution.runtime_profile,
                            workspace.runtime_relative_path,
                        ),
                        execution_id=execution.id,
                        target_id=target.id,
                    )
                await self._step_executor.record_runtime_session(
                    lease,
                    runtime_session_id,
                    workspace.runtime_relative_path,
                    workspace.notebook_path,
                )
            if runtime_session_id is None:
                raise ValueError("MULTI Execution has no Runtime session.")
            profile = execution.runtime_profile
            if taken_over is None and execution.finalization_requested:
                # Finalize succeeds only if shared storage still holds
                # every result, so nothing is taken from memory here.
                await self._notebook_projector.project_required(
                    driver, lease, profile, workspace, reread=True
                )
                await self._steps.complete_session(
                    driver, runtime_session_id, lease, target.id
                )
                return

            operation_id = execution.active_operation_id
            if operation_id is None:
                raise ValueError(
                    "Queued MULTI execution has no active Operation."
                )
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
            source_references = {
                step.sequence: self._step_executor.source_reference(step)
                for step in pending_steps
            }
            if taken_over is None:
                await self._notebook_projector.prepare(
                    driver,
                    lease,
                    execution.id,
                    profile,
                    workspace,
                    pending_steps,
                    target.id,
                    source_references,
                )
            for pending in pending_steps:
                sequence = pending.sequence
                source_reference = source_references[sequence]
                code = await self._result_store.read_source(source_reference)
                if taken_over is not None:
                    step_run, step_handover = taken_over, handover
                    taken_over = None
                else:
                    step_run = await self._steps.start(
                        driver, workspace, lease, sequence
                    )
                    step_handover = None
                run_in_flight = step_run
                try:
                    result = await self._steps.execute(
                        driver,
                        runtime_session_id,
                        code,
                        step=pending,
                        run=step_run,
                        lease=lease,
                        source_reference=source_reference,
                        handover=step_handover,
                        target_id=target.id,
                    )
                except asyncio.CancelledError:
                    if not (
                        self._step_executor.shutting_down or heartbeat.lost
                    ):
                        # On shutdown the next Worker registers these.
                        await self._steps.register_incomplete(
                            driver,
                            workspace,
                            lease,
                            sequence,
                            step_run.artifact_baseline,
                            allow_cancel_requested=True,
                        )
                    raise
                except (
                    StoredRuntimeExecutionTimeoutError,
                    StoredRuntimeOutputLimitExceededError,
                ) as exc:
                    failure_type, resolution = await self._steps.abort(
                        driver, runtime_session_id, lease, sequence, exc
                    )
                    await self._multi_operation_state.skip_steps_after(
                        lease, operation_id, sequence
                    )
                    await self._steps.record_failure_evidence(
                        driver,
                        workspace,
                        profile,
                        lease,
                        sequence,
                        step_run.artifact_baseline,
                    )
                    if resolution.retain_session:
                        await self._multi_operation_state.complete(
                            lease,
                            operation_id,
                            OperationStatus.FAILED,
                            error_message=str(exc),
                            failure_type=failure_type,
                        )
                    else:
                        await self._finalizer.finalize(
                            lease,
                            ExecutionStatus.FAILED,
                            str(exc),
                            failure_type=failure_type,
                            retry_strategy=RetryStrategy.NOT_RETRYABLE,
                            runtime_session_cleanup_status=(
                                resolution.cleanup_status
                            ),
                        )
                    return
                except StoredRuntimeExecutionError as exc:
                    await self._step_executor.mark_failed(
                        lease, sequence, exc.stored_result, str(exc)
                    )
                    run_in_flight = None
                    await self._step_executor.release(
                        driver, runtime_session_id, step_run
                    )
                    await self._multi_operation_state.skip_steps_after(
                        lease, operation_id, sequence
                    )
                    await self._steps.record_failure_evidence(
                        driver,
                        workspace,
                        profile,
                        lease,
                        sequence,
                        step_run.artifact_baseline,
                    )
                    await self._multi_operation_state.complete(
                        lease,
                        operation_id,
                        OperationStatus.FAILED,
                        error_message=str(exc),
                        failure_type=FailureType.TOOL_ERROR,
                    )
                    return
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
                await self._step_executor.mark_succeeded(
                    lease, sequence, result
                )
                run_in_flight = None
                await self._steps.publish_success(
                    driver,
                    runtime_session_id,
                    workspace,
                    profile,
                    lease,
                    step_run,
                    last_in_operation=pending is pending_steps[-1],
                )
            await self._multi_operation_state.complete(
                lease,
                operation_id,
                OperationStatus.SUCCEEDED,
            )
        except asyncio.CancelledError:
            if heartbeat.lost:
                # Another Worker owns the Execution, its session and its
                # outcome: leave both alone and free this slot.
                self._steps.log_lease_lost(lease)
                if heartbeat.release():
                    return
                raise
            if await self._steps.hand_off_cancelled(lease, run_in_flight):
                raise
            await self._finalizer.finalize(
                lease,
                ExecutionStatus.FAILED,
                "Executor worker stopped while a MULTI Operation Step was running.",
                failure_type=FailureType.WORKER_SHUTDOWN,
                retry_strategy=RetryStrategy.NOT_RETRYABLE,
                runtime_session_cleanup_status=await self._steps.stop_session(
                    driver, runtime_session_id, lease
                ),
            )
            raise
        except ExecutionLeaseLostError:
            self._steps.log_lease_lost(lease)
        except Exception as exc:
            if (
                isinstance(exc, RuntimeUnreachableError)
                and runtime_session_id is None
                and not execution.finalization_requested
            ):
                # Nothing ran yet: another Target can start the Execution.
                try:
                    if await self._claimer.requeue_unstarted(
                        lease,
                        target.id,
                        f"{type(exc).__name__}: Runtime session start failed",
                    ):
                        return
                except ExecutionLeaseLostError:
                    self._steps.log_lease_lost(lease)
                    return
            await self._finalizer.record_execution_failure(lease, exc)
            log_runtime_failure(
                logger,
                exc,
                phase="EXECUTION_RUN",
                execution_id=execution.id,
                attempt_id=lease.attempt_id,
                operation_id=execution.active_operation_id,
                target_id=target.id,
                runtime_session_id=runtime_session_id,
            )
            await self._finalizer.finalize(
                lease,
                ExecutionStatus.FAILED,
                safe_error(exc),
                failure_type=failure_policy(exc, False)[0],
                retry_strategy=RetryStrategy.NOT_RETRYABLE,
                runtime_session_cleanup_status=await self._steps.stop_session(
                    driver, runtime_session_id, lease
                ),
            )
        finally:
            await heartbeat.stop()
            await driver.close()

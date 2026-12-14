"""Execution Step state transitions and durable output delivery."""

import asyncio
import logging
from dataclasses import replace
from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from executor_service.domain.diagnostics import DiagnosticCategory
from executor_service.domain.enums import ExecutionStatus, StepStatus
from executor_service.domain.models import (
    ExecutionStep,
    empty_output_summary,
    utc_now,
)
from executor_service.domain.results import (
    ExecutionResultStore,
    ExecutionSourceReference,
    StepResultDescriptor,
    StepResultIdentity,
)
from executor_service.domain.runtime import (
    ExecutionCompletionError,
    NotebookProjectionInterruptedError,
    RuntimeDriver,
    RuntimeDriverError,
    RuntimeExecutionError,
    RuntimeExecutionTimeoutError,
    RuntimeOutputLimitExceededError,
    RuntimeOutputRecord,
    RuntimeStorageSnapshot,
)
from executor_service.infrastructure.db.models import (
    ExecutionOperationORM,
    ExecutionStepAttemptORM,
    ExecutionStepORM,
    ExecutionStepRunORM,
)
from executor_service.infrastructure.diagnostic_store import DiagnosticRecorder
from executor_service.infrastructure.execution_leases import (
    ExecutionLease,
    ExecutionLeaseLostError,
    require_active_lease,
)
from executor_service.infrastructure.execution_worker.event_writer import (
    add_start_events,
    add_step_completed_event,
    add_step_started_event,
)
from executor_service.infrastructure.execution_worker.failure_policy import (
    safe_error,
)
from executor_service.infrastructure.execution_worker.handover import (
    StepHandover,
    StepRun,
    StepTiming,
    add_handover_completed_event,
    snapshot_from_json,
    snapshot_to_json,
)
from executor_service.infrastructure.execution_worker.lease_heartbeat import (
    cancelled_by_lost_lease,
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

logger = logging.getLogger(__name__)


class ExecutionStepExecutor:
    """Executes a Step and persists its state and output references."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        result_store: ExecutionResultStore,
    ) -> None:
        self._session_factory = session_factory
        self._result_store = result_store
        self._diagnostics = DiagnosticRecorder(session_factory)
        self._shutting_down = False

    @property
    def shutting_down(self) -> bool:
        """True once the Worker stops; running Steps are handed over."""

        return self._shutting_down

    def set_shutting_down(self, value: bool) -> None:
        self._shutting_down = value

    async def ensure_count(
        self, lease: ExecutionLease, cell_count: int
    ) -> None:
        async with self._session_factory() as session, session.begin():
            await require_active_lease(session, lease)
            steps = list(
                await session.scalars(
                    select(ExecutionStepORM)
                    .where(ExecutionStepORM.execution_id == lease.execution_id)
                    .order_by(ExecutionStepORM.sequence)
                )
            )
            if len(steps) != cell_count:
                raise ValueError(
                    f"Execution has {len(steps)} planned steps but source has "
                    f"{cell_count} cells."
                )

    async def reserve_runtime_session(
        self, lease: ExecutionLease, session_id: str
    ) -> None:
        async with self._session_factory() as session, session.begin():
            execution, attempt = await require_active_lease(session, lease)
            execution.runtime_session_id = session_id
            # A new kernel: the first Step records its process.
            execution.runtime_instance_id = None
            attempt.runtime_session_id = session_id

    async def record_runtime_session(
        self,
        lease: ExecutionLease,
        runtime_session_id: str,
        workspace_path: str,
        notebook_path: str,
    ) -> None:
        async with self._session_factory() as session, session.begin():
            execution, attempt = await require_active_lease(session, lease)
            if execution.runtime_session_id != runtime_session_id:
                execution.runtime_instance_id = None
            execution.runtime_session_id = runtime_session_id
            execution.workspace_path = workspace_path
            execution.notebook_path = notebook_path
            execution.updated_at = utc_now()
            attempt.runtime_session_id = runtime_session_id
            await add_start_events(session, lease.execution_id)

    async def mark_started(
        self,
        lease: ExecutionLease,
        sequence: int,
        artifact_baseline: RuntimeStorageSnapshot,
    ) -> StepRun:
        now = utc_now()
        # A fresh request ID per Step run: the Runtime never replays a
        # journal recorded for an earlier run of the same Step.
        request_id = uuid4()
        baseline = snapshot_to_json(artifact_baseline)
        async with self._session_factory() as session, session.begin():
            execution, _attempt = await require_active_lease(session, lease)
            kernel_instance_id = execution.runtime_instance_id
            # The attempt/sequence pair is unique. Keep the history optional
            # so the first run and a retry share one read of the Step.
            row = (
                await session.execute(
                    select(
                        ExecutionStepORM,
                        ExecutionStepAttemptORM,
                        ExecutionOperationORM.operation_timeout_seconds,
                        ExecutionOperationORM.started_at,
                    )
                    .join_from(
                        ExecutionStepORM,
                        ExecutionOperationORM,
                        ExecutionOperationORM.id
                        == ExecutionStepORM.operation_id,
                    )
                    .outerjoin(
                        ExecutionStepAttemptORM,
                        and_(
                            ExecutionStepAttemptORM.execution_attempt_id
                            == lease.attempt_id,
                            ExecutionStepAttemptORM.sequence
                            == ExecutionStepORM.sequence,
                        ),
                    )
                    .where(
                        ExecutionStepORM.execution_id == lease.execution_id,
                        ExecutionStepORM.sequence == sequence,
                    )
                )
            ).one_or_none()
            if row is None:
                raise ValueError(f"Execution Step {sequence} was not found.")
            step, history, operation_timeout, operation_start = row
            timing = StepTiming(
                step.step_timeout_seconds,
                now,
                operation_timeout,
                operation_start,
            )
            step.status = StepStatus.RUNNING
            step.output_summary = empty_output_summary()
            step.result_execution_attempt_id = None
            step.result_manifest_path = None
            step.result_manifest_checksum_sha256 = None
            step.result_manifest_size_bytes = None
            step.result_fencing_token = None
            step.result_complete = None
            step.result_representation_count = 0
            step.result_total_size_bytes = 0
            step.started_at = now
            step.updated_at = now
            first_run = history is None
            if history is None:
                history = ExecutionStepAttemptORM(
                    id=uuid4(),
                    execution_id=lease.execution_id,
                    execution_attempt_id=lease.attempt_id,
                    execution_step_id=step.id,
                    sequence=sequence,
                    skill_name=step.skill_name,
                    tool_name=step.tool_name,
                    input_parameters=step.input_parameters,
                    status=StepStatus.RUNNING,
                    output_summary=empty_output_summary(),
                    created_by_client=(
                        step.updated_by_client or step.created_by_client
                    ),
                    created_by=step.updated_by or step.created_by,
                    updated_by_client=(
                        step.updated_by_client or step.created_by_client
                    ),
                    updated_by=step.updated_by or step.created_by,
                    started_at=now,
                )
                session.add(history)
            else:
                history.status = StepStatus.RUNNING
                history.started_at = now
                history.finished_at = None
                history.error_message = None
                history.output_summary = empty_output_summary()
                history.result_manifest_path = None
                history.result_manifest_checksum_sha256 = None
                history.result_manifest_size_bytes = None
                history.result_fencing_token = None
                history.result_complete = None
                history.result_representation_count = 0
                history.result_total_size_bytes = 0
            step_run = ExecutionStepRunORM(
                execution_step_attempt_id=history.id,
                execution_id=lease.execution_id,
                request_id=request_id,
                artifact_baseline=baseline,
                submitted_at=None,
            )
            if first_run:
                # No run can exist for a Step attempt created just now.
                session.add(step_run)
            else:
                await session.merge(step_run)
            if step.operation_id is None:
                raise ValueError(
                    f"Execution Step {sequence} has no Operation."
                )
            await add_step_started_event(session, lease, step)
        return StepRun(
            sequence=sequence,
            request_id=request_id,
            submitted=False,
            artifact_baseline=artifact_baseline,
            kernel_instance_id=kernel_instance_id,
            timing=timing,
        )

    async def load_run(self, lease: ExecutionLease) -> StepRun:
        """Return the Step run a replacement Worker must follow."""

        async with self._session_factory() as session, session.begin():
            execution, _attempt = await require_active_lease(session, lease)
            row = (
                await session.execute(
                    select(
                        ExecutionStepAttemptORM.sequence, ExecutionStepRunORM
                    )
                    .join(
                        ExecutionStepRunORM,
                        ExecutionStepRunORM.execution_step_attempt_id
                        == ExecutionStepAttemptORM.id,
                    )
                    .where(
                        ExecutionStepAttemptORM.execution_attempt_id
                        == lease.attempt_id,
                        ExecutionStepAttemptORM.status == StepStatus.RUNNING,
                    )
                )
            ).first()
            if row is None:
                raise ValueError("Handed-over Execution has no running Step.")
            sequence, step_run = row
            return StepRun(
                sequence=sequence,
                request_id=step_run.request_id,
                submitted=step_run.submitted_at is not None,
                artifact_baseline=snapshot_from_json(
                    step_run.artifact_baseline
                ),
                kernel_instance_id=execution.runtime_instance_id,
            )

    async def _mark_submitted(
        self, lease: ExecutionLease, run: StepRun, instance_id: str
    ) -> None:
        async with self._session_factory() as session, session.begin():
            execution, _attempt = await require_active_lease(session, lease)
            await session.execute(
                update(ExecutionStepRunORM)
                .where(ExecutionStepRunORM.request_id == run.request_id)
                .values(submitted_at=utc_now())
            )
            # The first Step's process is the one every later Step must
            # run on.
            if execution.runtime_instance_id is None:
                execution.runtime_instance_id = instance_id

    async def _record_handover_completed(
        self,
        lease: ExecutionLease,
        run: StepRun,
        handover: StepHandover,
        finished: bool,
    ) -> None:
        async with self._session_factory() as session, session.begin():
            await require_active_lease(session, lease)
            step = await session.scalar(
                select(ExecutionStepORM).where(
                    ExecutionStepORM.execution_id == lease.execution_id,
                    ExecutionStepORM.sequence == run.sequence,
                )
            )
            if step is None:
                raise ValueError(
                    f"Execution Step {run.sequence} was not found."
                )
            await add_handover_completed_event(
                session,
                lease.execution_id,
                lease.attempt_id,
                step,
                paused_seconds=(
                    utc_now() - handover.paused_since
                ).total_seconds(),
                finished_during_handover=finished,
            )

    async def release(
        self, driver: RuntimeDriver, runtime_session_id: str, run: StepRun
    ) -> None:
        """Delete a committed Step's journal; retention removes leftovers."""

        try:
            await driver.release_execution(runtime_session_id, run.request_id)
        except RuntimeDriverError:
            logger.warning(
                "Runtime execution journal release failed request_id=%s",
                run.request_id,
            )

    async def mark_succeeded(
        self,
        lease: ExecutionLease,
        sequence: int,
        stored_result: StepResultDescriptor,
    ) -> None:
        now = utc_now()
        try:
            async with self._session_factory() as session, session.begin():
                await require_active_lease(session, lease)
                values = dict(
                    status=StepStatus.SUCCEEDED,
                    output_summary=stored_result.output_summary,
                    result_manifest_path=stored_result.reference.relative_path,
                    result_manifest_checksum_sha256=stored_result.reference.checksum_sha256,
                    result_manifest_size_bytes=stored_result.reference.size_bytes,
                    result_fencing_token=stored_result.reference.fencing_token,
                    result_complete=stored_result.complete,
                    result_representation_count=stored_result.representation_count,
                    result_total_size_bytes=stored_result.total_size_bytes,
                    finished_at=now,
                )
                step = await session.scalar(
                    update(ExecutionStepORM)
                    .where(
                        ExecutionStepORM.execution_id == lease.execution_id,
                        ExecutionStepORM.sequence == sequence,
                    )
                    .values(
                        **values,
                        result_execution_attempt_id=lease.attempt_id,
                        updated_at=now,
                    )
                    .returning(ExecutionStepORM)
                    .options(
                        load_only(
                            ExecutionStepORM.id,
                            ExecutionStepORM.operation_id,
                            ExecutionStepORM.sequence,
                        )
                    )
                )
                if step is None or step.operation_id is None:
                    raise ValueError(
                        f"Execution Step {sequence} or its Operation was not found."
                    )
                await session.execute(
                    update(ExecutionStepAttemptORM)
                    .where(
                        ExecutionStepAttemptORM.execution_attempt_id
                        == lease.attempt_id,
                        ExecutionStepAttemptORM.sequence == sequence,
                    )
                    .values(**values, **_usage_values(stored_result))
                )
                await add_step_completed_event(
                    session,
                    lease,
                    step,
                    StepStatus.SUCCEEDED,
                    stored_result=stored_result,
                )
        except ExecutionLeaseLostError:
            raise
        except Exception as exc:
            # Code and result sealing already succeeded. Replaying the code is
            # not a safe repair for a failed DB reference/event transaction.
            raise ExecutionCompletionError("RESULT_REFERENCE_PERSIST") from exc

    async def mark_failed(
        self,
        lease: ExecutionLease,
        sequence: int,
        stored_result: StepResultDescriptor,
        error_message: str,
        *,
        retryable: bool = True,
    ) -> None:
        now = utc_now()
        async with self._session_factory() as session, session.begin():
            await require_active_lease(session, lease)
            step = await session.scalar(
                select(ExecutionStepORM).where(
                    ExecutionStepORM.execution_id == lease.execution_id,
                    ExecutionStepORM.sequence == sequence,
                )
            )
            if step is None or step.operation_id is None:
                raise ValueError(
                    f"Execution Step {sequence} or its Operation was not "
                    "found."
                )
            safe_message = error_message[:2000]
            output_summary = stored_result.output_summary
            step.status = StepStatus.FAILED
            step.output_summary = output_summary
            step.result_execution_attempt_id = lease.attempt_id
            _assign_step_result(step, stored_result)
            step.error_message = safe_message
            step.finished_at = now
            step.updated_at = now
            await session.execute(
                update(ExecutionStepAttemptORM)
                .where(
                    ExecutionStepAttemptORM.execution_attempt_id
                    == lease.attempt_id,
                    ExecutionStepAttemptORM.sequence == sequence,
                )
                .values(
                    status=StepStatus.FAILED,
                    output_summary=output_summary,
                    result_manifest_path=stored_result.reference.relative_path,
                    result_manifest_checksum_sha256=(
                        stored_result.reference.checksum_sha256
                    ),
                    result_manifest_size_bytes=(
                        stored_result.reference.size_bytes
                    ),
                    result_fencing_token=stored_result.reference.fencing_token,
                    result_complete=stored_result.complete,
                    result_representation_count=(
                        stored_result.representation_count
                    ),
                    result_total_size_bytes=stored_result.total_size_bytes,
                    **_usage_values(stored_result),
                    error_message=safe_message,
                    finished_at=now,
                )
            )
            await add_step_completed_event(
                session,
                lease,
                step,
                StepStatus.FAILED,
                stored_result=stored_result,
                error_message=safe_message,
                retryable=retryable,
            )

    async def _load_timing(
        self, lease: ExecutionLease, sequence: int
    ) -> StepTiming:
        """After a handover reuse the persisted start times, never reset them."""
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(
                        ExecutionStepORM.step_timeout_seconds,
                        ExecutionStepORM.started_at.label("step_started_at"),
                        ExecutionOperationORM.operation_timeout_seconds,
                        ExecutionOperationORM.started_at,
                    )
                    .join(
                        ExecutionOperationORM,
                        ExecutionOperationORM.id
                        == ExecutionStepORM.operation_id,
                    )
                    .where(
                        ExecutionStepORM.execution_id == lease.execution_id,
                        ExecutionStepORM.sequence == sequence,
                    )
                )
            ).one()
        return StepTiming(
            row.step_timeout_seconds,
            row.step_started_at,
            row.operation_timeout_seconds,
            row.started_at,
        )

    async def execute(
        self,
        driver: RuntimeDriver,
        runtime_session_id: str,
        code: str,
        *,
        run: StepRun,
        result_identity: StepResultIdentity,
        source_reference: ExecutionSourceReference,
        lease: ExecutionLease,
        handover: StepHandover | None = None,
    ) -> Any:
        timing = run.timing or await self._load_timing(lease, run.sequence)
        # Deadlines are absolute, so a Worker that takes over a Step only
        # waits for the time that remains.
        now = utc_now()
        timeouts: list[tuple[float, float, str]] = []
        for limit, started_at, scope in (
            (timing.step_timeout_seconds, timing.step_started_at, "Step"),
            (
                timing.operation_timeout_seconds,
                timing.operation_started_at,
                "Operation",
            ),
        ):
            if limit is None:
                continue
            remaining = limit - (now - (started_at or now)).total_seconds()
            if remaining <= 0 and not run.submitted:
                raise RuntimeExecutionTimeoutError(scope, float(limit))
            timeouts.append((max(remaining, 0.0), float(limit), scope))
        observations: list[tuple[BaseException, str, datetime]] = []
        execution_call = self._execute_with_result_store(
            observations,
            driver,
            runtime_session_id,
            code,
            result_identity,
            source_reference,
            lease,
            run,
            handover,
        )
        try:
            if not timeouts:
                return await execution_call
            remaining, timeout_seconds, scope = min(timeouts)
            async with asyncio.timeout(remaining):
                return await execution_call
        except TimeoutError as exc:
            if not timeouts:
                raise
            failure = RuntimeExecutionTimeoutError(scope, timeout_seconds)
            self._log_failure(
                observations, result_identity, failure, "RUNTIME_TIMEOUT"
            )
            stored = await self._preserve_failure_result(
                observations, result_identity, failure
            )
            if stored is None:
                raise StoredStepFailure(failure, None) from exc
            raise StoredRuntimeExecutionTimeoutError(
                scope, timeout_seconds, stored
            ) from exc
        except asyncio.CancelledError as exc:
            if self._shutting_down or cancelled_by_lost_lease(exc):
                # The kernel keeps running. The next Worker replays the
                # journal into its own fence and owns the Step's evidence.
                raise
            stored = await self._preserve_failure_result(
                observations, result_identity, exc
            )
            try:
                async with asyncio.timeout(2):
                    notebook_stale = await self._record_interrupted_result(
                        lease, run.sequence, stored
                    )
                if notebook_stale:
                    self._log_failure(
                        observations,
                        result_identity,
                        NotebookProjectionInterruptedError(),
                        "NOTEBOOK_INTERRUPTED",
                    )
            except ExecutionLeaseLostError:
                # The new owner alone may decide the terminal outcome.
                # Never attach this file to a later Attempt or fence.
                pass
            except Exception as persist_error:
                self._log_failure(
                    observations,
                    result_identity,
                    persist_error,
                    "RESULT_REFERENCE_PERSIST",
                )
            raise
        finally:
            # Diagnostic I/O is outside the execution deadline. A slow DB must
            # not transform a code/storage failure into a Step timeout.
            for error, phase, occurred_at in observations:
                await self._diagnostics.record(
                    lease,
                    error,
                    phase=phase,
                    sequence=result_identity.sequence,
                    occurred_at=occurred_at,
                    category=DiagnosticCategory.NOTEBOOK
                    if phase.startswith("NOTEBOOK_")
                    else DiagnosticCategory.OUTPUT
                    if phase.startswith("RESULT_")
                    or isinstance(error, RuntimeOutputLimitExceededError)
                    else DiagnosticCategory.EXECUTION,
                )

    async def _record_interrupted_result(
        self,
        lease: ExecutionLease,
        sequence: int,
        stored: StepResultDescriptor | None,
    ) -> bool:
        """Attach evidence before releasing ownership, without a transition."""

        async with self._session_factory() as session, session.begin():
            execution, _attempt = await require_active_lease(
                session,
                lease,
                allowed_statuses=(
                    ExecutionStatus.RUNNING,
                    ExecutionStatus.CANCEL_REQUESTED,
                ),
            )
            if stored is not None and (
                stored.reference.execution_attempt_id != lease.attempt_id
                or stored.reference.fencing_token != lease.fencing_token
            ):
                raise ValueError("Interrupted result ownership conflicts.")
            rows = (
                await session.execute(
                    select(ExecutionStepORM, ExecutionStepAttemptORM)
                    .join(
                        ExecutionStepAttemptORM,
                        ExecutionStepAttemptORM.execution_step_id
                        == ExecutionStepORM.id,
                    )
                    .where(
                        ExecutionStepORM.execution_id == lease.execution_id,
                        ExecutionStepORM.sequence == sequence,
                        ExecutionStepORM.status == StepStatus.RUNNING,
                        ExecutionStepAttemptORM.execution_attempt_id
                        == lease.attempt_id,
                        ExecutionStepAttemptORM.status == StepStatus.RUNNING,
                    )
                )
            ).one()
            step, history = rows
            if stored is not None:
                step.result_execution_attempt_id = lease.attempt_id
                step.updated_at = utc_now()
                for row in (step, history):
                    row.output_summary = stored.output_summary
                    _assign_step_result(row, stored)
            # Cancellation skips normal projection. Never present an older
            # successful notebook snapshot as covering this interrupted Step.
            # Keep any earlier, more specific projection failure intact.
            stale = (
                execution.notebook_path is not None
                and execution.notebook_projection_status != "FAILED"
            )
            if stale:
                execution.notebook_projection_status = "FAILED"
                execution.notebook_projection_error = str(
                    NotebookProjectionInterruptedError()
                )
                execution.notebook_projected_at = None
                execution.updated_at = utc_now()
            return stale

    @staticmethod
    def result_identity(
        step: ExecutionStep,
        lease: ExecutionLease,
    ) -> StepResultIdentity:
        if step.operation_id is None:
            raise ValueError(
                f"Execution Step {step.sequence} has no Operation."
            )
        return StepResultIdentity(
            execution_id=lease.execution_id,
            operation_id=step.operation_id,
            step_id=step.id,
            sequence=step.sequence,
            execution_attempt_id=lease.attempt_id,
            fencing_token=lease.fencing_token,
        )

    @staticmethod
    def source_reference(step: ExecutionStep) -> ExecutionSourceReference:
        if (
            step.source_snapshot_path is None
            or step.source_size_bytes is None
            or not step.source_sha256
        ):
            raise RuntimeDriverError(
                f"Execution Step {step.sequence} has no immutable source "
                "snapshot."
            )
        return ExecutionSourceReference(
            relative_path=step.source_snapshot_path,
            checksum_sha256=step.source_sha256,
            size_bytes=step.source_size_bytes,
        )

    async def _execute_with_result_store(
        self,
        observations: list[tuple[BaseException, str, datetime]],
        driver: RuntimeDriver,
        runtime_session_id: str,
        code: str,
        identity: StepResultIdentity,
        source_reference: ExecutionSourceReference,
        lease: ExecutionLease,
        run: StepRun,
        handover: StepHandover | None,
    ) -> StepResultDescriptor:
        committed_offset = 0
        phase = "RESULT_PREPARE"

        async def append_output(record: RuntimeOutputRecord) -> None:
            nonlocal committed_offset, phase
            phase = "RESULT_APPEND"
            result = await self._result_store.append_step_outputs(
                identity,
                expected_offset=committed_offset,
                records=(record,),
            )
            expected_committed_offset = committed_offset + 1
            if result.committed_offset != expected_committed_offset:
                raise RuntimeDriverError(
                    "Shared result append acknowledgement is invalid."
                )
            committed_offset = result.committed_offset
            phase = "RUNTIME_EXECUTE"

        async def handover_completed(finished: bool) -> None:
            if handover is not None:
                await self._record_handover_completed(
                    lease, run, handover, finished
                )

        try:
            await self._result_store.begin_step_result(
                identity, source_reference
            )
            phase = "RUNTIME_EXECUTE"
            if not run.submitted:
                instance_id = await driver.start_execution(
                    runtime_session_id,
                    run.request_id,
                    code,
                    run.kernel_instance_id,
                )
                await self._mark_submitted(lease, run, instance_id)
            execution_result = await driver.follow_execution(
                runtime_session_id,
                run.request_id,
                append_output,
                handover_completed if handover is not None else None,
            )
            phase = "RESULT_FINALIZE"
            stored = await self._result_store.finalize_step_result(
                identity,
                execution_count=execution_result.execution_count,
            )
            return replace(stored, usage=execution_result.usage)
        except RuntimeOutputLimitExceededError as exc:
            self._log_failure(observations, identity, exc, phase)
            stored = await self._preserve_failure_result(
                observations, identity, exc
            )
            if stored is None:
                raise StoredStepFailure(exc, None) from exc
            raise StoredRuntimeOutputLimitExceededError(
                exc,
                stored,
            ) from exc
        except RuntimeExecutionError as exc:
            self._log_failure(observations, identity, exc, phase)
            try:
                stored = replace(
                    await self._result_store.finalize_step_result(
                        identity,
                        execution_count=None,
                        error_message=safe_error(exc),
                    ),
                    usage=exc.usage,
                )
            except Exception as storage_error:
                self._log_failure(
                    observations,
                    identity,
                    storage_error,
                    "RESULT_FAILURE_SAVE",
                )
                stored = await self._preserve_failure_result(
                    observations, identity, storage_error
                )
                raise StoredStepFailure(exc, stored) from exc
            raise StoredRuntimeExecutionError(str(exc), stored) from exc
        except Exception as exc:
            self._log_failure(observations, identity, exc, phase)
            stored = await self._preserve_failure_result(
                observations, identity, exc
            )
            raise StoredStepFailure(exc, stored) from exc

    async def _preserve_failure_result(
        self,
        observations: list[tuple[BaseException, str, datetime]],
        identity: StepResultIdentity,
        error: BaseException,
    ) -> StepResultDescriptor | None:
        try:
            return await self._result_store.abort_step_result(
                identity,
                reason=(
                    "Runtime execution was cancelled before output delivery completed."
                    if isinstance(error, asyncio.CancelledError)
                    else safe_error(error)
                    if isinstance(error, Exception)
                    else type(error).__name__
                ),
            )
        except Exception as storage_error:
            # A full/unwritable filesystem cannot save a manifest. Preserve the
            # initiating error and log the secondary failure independently.
            self._log_failure(
                observations, identity, storage_error, "RESULT_FAILURE_SAVE"
            )
            return None

    def _log_failure(
        self,
        observations: list[tuple[BaseException, str, datetime]],
        identity: StepResultIdentity,
        error: BaseException,
        phase: str,
    ) -> None:
        log_runtime_failure(
            logger,
            error,
            phase=phase,
            execution_id=identity.execution_id,
            operation_id=identity.operation_id,
            step_id=identity.step_id,
            sequence=identity.sequence,
            attempt_id=identity.execution_attempt_id,
            fencing_token=identity.fencing_token,
        )
        observations.append((error, phase, utc_now()))


def _assign_step_result(
    step: ExecutionStepORM | ExecutionStepAttemptORM,
    stored_result: StepResultDescriptor,
) -> None:
    step.result_manifest_path = stored_result.reference.relative_path
    step.result_manifest_checksum_sha256 = (
        stored_result.reference.checksum_sha256
    )
    step.result_manifest_size_bytes = stored_result.reference.size_bytes
    step.result_fencing_token = stored_result.reference.fencing_token
    step.result_complete = stored_result.complete
    step.result_representation_count = stored_result.representation_count
    step.result_total_size_bytes = stored_result.total_size_bytes


def _usage_values(stored_result: StepResultDescriptor) -> dict[str, object]:
    usage = stored_result.usage
    return {
        "peak_memory_bytes": usage.peak_memory_bytes if usage else None,
        "cpu_seconds": usage.cpu_seconds if usage else None,
    }

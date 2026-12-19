"""Projection of durable execution results into Runtime notebooks.

The notebook is never written before or while code runs. It is written
when an Operation ends, however it ends, from the Steps recorded so far.
"""

import asyncio
import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from executor_service.domain.diagnostics import DiagnosticCategory
from executor_service.domain.enums import StepStatus
from executor_service.domain.models import (
    NotebookProjectionStatus,
    utc_now,
)
from executor_service.domain.results import (
    ExecutionResultStore,
    ExecutionSourceReference,
    StepResultReference,
)
from executor_service.domain.runtime import (
    ExecutionCompletionError,
    RuntimeDriver,
    RuntimeFileMetadata,
)
from executor_service.infrastructure.artifacts import ExecutionArtifactManager
from executor_service.infrastructure.db.models import (
    ExecutionORM,
    ExecutionStepORM,
    RuntimeTargetORM,
)
from executor_service.infrastructure.diagnostic_store import DiagnosticRecorder
from executor_service.infrastructure.execution_leases import (
    CancellationLease,
    ExecutionLease,
    ExecutionLeaseLostError,
    RecoveredExecution,
    require_owned_execution,
)
from executor_service.infrastructure.execution_worker.failure_policy import (
    safe_error,
)
from executor_service.infrastructure.execution_worker.timings import phase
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

# Whoever ends the Execution writes its notebook: the Worker running it,
# the Worker cancelling it, or the recovery pass that failed it.
type NotebookLease = ExecutionLease | CancellationLease | RecoveredExecution
# A stopped run's notebook is saved by a Worker that has other runs to
# end; a Target that does not answer must not hold it for long.
STOPPED_NOTEBOOK_SECONDS = 30


def interruption_output(reason: str) -> dict[str, object]:
    """Why a cell stopped, when its own code raised no error to show."""
    return {
        "output_type": "error",
        "ename": "ExecutionInterrupted",
        "evalue": reason,
        "traceback": [reason],
    }


def _with_interruption(
    outputs: list[dict[str, object]], reason: str | None
) -> list[dict[str, object]]:
    """The cell's outputs, ending with the reason it was stopped.

    ``outputs`` may be a cached list shared with other readers, so it is
    never changed in place.
    """
    if reason is None or any(
        output.get("output_type") == "error" for output in outputs
    ):
        return outputs
    return [*outputs, interruption_output(reason)]


class NotebookProjector:
    """Writes the latest durable Step results into the Runtime notebook."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        result_store: ExecutionResultStore,
        workspace: WorkspaceManager,
        artifacts: ExecutionArtifactManager,
    ) -> None:
        self._session_factory = session_factory
        self._result_store = result_store
        self._workspace = workspace
        self._artifacts = artifacts
        self._diagnostics = DiagnosticRecorder(session_factory)

    async def project(
        self,
        driver: RuntimeDriver,
        lease: NotebookLease,
        runtime_profile: str,
        workspace: ExecutionWorkspace,
        *,
        reread: bool = False,
    ) -> bool:
        """Rebuild the notebook from every Step's source and result.

        Every Step is a cell, in order: one that did not run keeps its
        code and has no output; one that was stopped ends with the reason.

        Sources and sealed results never change, so Steps this process
        already read are taken from memory unless ``reread`` asks for
        shared storage to be checked again.
        """
        async with self._session_factory() as session, session.begin():
            execution = await require_owned_execution(session, lease)
            execution.notebook_projection_status = "PENDING"
            execution.notebook_projection_error = None
            execution.updated_at = utc_now()
            steps = list(
                await session.scalars(
                    select(ExecutionStepORM)
                    .where(ExecutionStepORM.execution_id == lease.execution_id)
                    .order_by(ExecutionStepORM.sequence)
                )
            )
        try:
            cells: list[str] = []
            outputs: list[list[dict[str, object]]] = []
            execution_counts: list[int | None] = []
            for step in steps:
                cells.append(
                    await self._result_store.read_source(
                        ExecutionSourceReference(
                            relative_path=step.source_snapshot_path,
                            checksum_sha256=step.source_sha256,
                            size_bytes=step.source_size_bytes,
                        ),
                        cached=not reread,
                    )
                )
                if (
                    step.result_manifest_path is not None
                    and step.result_manifest_checksum_sha256 is not None
                    and step.result_execution_attempt_id is not None
                    and step.result_fencing_token is not None
                ):
                    projection = await self._result_store.read_step_projection(
                        StepResultReference(
                            relative_path=step.result_manifest_path,
                            checksum_sha256=step.result_manifest_checksum_sha256,
                            size_bytes=step.result_manifest_size_bytes or 0,
                            execution_attempt_id=step.result_execution_attempt_id,
                            fencing_token=step.result_fencing_token,
                        ),
                        cached=not reread,
                    )
                    outputs.append(
                        _with_interruption(
                            projection.outputs, projection.interruption
                        )
                    )
                    execution_counts.append(projection.execution_count)
                else:
                    # A Step that failed with nothing saved still says why.
                    outputs.append(
                        _with_interruption(
                            [],
                            step.error_message
                            if step.status == StepStatus.FAILED
                            else None,
                        )
                    )
                    execution_counts.append(None)
            # Building and validating a long notebook takes long enough
            # to hold up every other job on the event loop.
            notebook = await asyncio.to_thread(
                self._workspace.notebook_document,
                workspace,
                runtime_profile,
                cells,
                outputs,
                execution_counts,
            )
        except Exception as exc:
            log_runtime_failure(
                logger,
                exc,
                phase="NOTEBOOK_BUILD",
                execution_id=lease.execution_id,
                fencing_token=lease.fencing_token,
            )
            await self._record_projection(
                lease,
                status="FAILED",
                attempt_count=0,
                error_message=safe_error(exc),
                error=exc,
                phase="NOTEBOOK_BUILD",
            )
            raise
        last_error: Exception | None = None
        for attempt in range(1, 4):
            try:
                await self._assert_active_lease(lease)
                saved = await driver.write_notebook(
                    workspace.notebook_path, notebook
                )
            except ExecutionLeaseLostError:
                raise
            except Exception as exc:
                last_error = exc
                if attempt < 3:
                    await asyncio.sleep(0.1 * (2 ** (attempt - 1)))
                    continue
            else:
                await self._record_projection(
                    lease,
                    status="SUCCEEDED",
                    attempt_count=attempt,
                    notebook_path=workspace.notebook_path,
                )
                await self.register_artifact(
                    driver=driver,
                    workspace=workspace,
                    lease=lease,
                    saved=saved,
                )
                return True
            break
        await self._record_projection(
            lease,
            status="FAILED",
            attempt_count=3,
            error=last_error,
            phase="NOTEBOOK_WRITE",
            error_message=(
                safe_error(last_error)
                if last_error is not None
                else "Notebook projection failed."
            ),
        )
        if last_error is not None:
            log_runtime_failure(
                logger,
                last_error,
                phase="NOTEBOOK_WRITE",
                execution_id=lease.execution_id,
                fencing_token=lease.fencing_token,
            )
        return False

    async def project_required(
        self,
        driver: RuntimeDriver,
        lease: ExecutionLease,
        runtime_profile: str,
        workspace: ExecutionWorkspace,
        *,
        reread: bool = False,
    ) -> None:
        """A successful code path cannot ignore failed notebook delivery."""
        try:
            with phase("notebook"):
                projected = await self.project(
                    driver, lease, runtime_profile, workspace, reread=reread
                )
        except (ExecutionLeaseLostError, ExecutionCompletionError):
            raise
        except Exception as exc:
            raise ExecutionCompletionError("NOTEBOOK_BUILD") from exc
        if not projected:
            # project() has already persisted the original write failure.
            raise ExecutionCompletionError("NOTEBOOK_WRITE")

    async def project_after_failure(
        self,
        driver: RuntimeDriver,
        lease: NotebookLease,
        runtime_profile: str,
        workspace: ExecutionWorkspace,
    ) -> bool:
        """Keep what ran in the notebook of a run that is ending badly.

        Never replace the failure or cancellation that ends the run with
        a projection failure.
        """
        try:
            with phase("notebook"):
                return await self.project(
                    driver, lease, runtime_profile, workspace
                )
        except ExecutionLeaseLostError:
            raise
        except Exception as exc:
            log_runtime_failure(
                logger,
                exc,
                phase="NOTEBOOK_AFTER_FAILURE",
                execution_id=lease.execution_id,
                fencing_token=lease.fencing_token,
            )
            return False

    async def project_stopped(
        self,
        drivers: RuntimeDriverProvider,
        lease: CancellationLease | RecoveredExecution,
    ) -> bool:
        """Save the notebook of a run its own Worker could not finish.

        A cancelled run skips its notebook and a Worker that died never
        reached it. The kernel is gone or abandoned by now, so the Steps
        recorded so far are all there will be. Best effort: the run is
        ended whether or not its notebook could be saved.
        """
        async with self._session_factory() as session:
            execution = await session.get(ExecutionORM, lease.execution_id)
            # No workspace: no kernel ever started, so nothing ran.
            if (
                execution is None
                or execution.workspace_path is None
                or execution.runtime_target_id is None
            ):
                return False
            target = await session.get(
                RuntimeTargetORM, execution.runtime_target_id
            )
            if target is None:
                return False
            profile = execution.runtime_profile
            workspace = self._workspace.plan(execution)
        try:
            driver = drivers.create(target)
        except Exception as exc:
            log_runtime_failure(
                logger,
                exc,
                phase="NOTEBOOK_STOPPED_DRIVER",
                execution_id=lease.execution_id,
                fencing_token=lease.fencing_token,
            )
            return False
        try:
            async with asyncio.timeout(STOPPED_NOTEBOOK_SECONDS):
                return await self.project_after_failure(
                    driver, lease, profile, workspace
                )
        except TimeoutError as exc:
            log_runtime_failure(
                logger,
                exc,
                phase="NOTEBOOK_STOPPED_TIMEOUT",
                execution_id=lease.execution_id,
                fencing_token=lease.fencing_token,
            )
            # The attempt was cut off in PENDING; say that it failed.
            await self._record_projection(
                lease,
                status="FAILED",
                attempt_count=1,
                error_message=(
                    "The notebook could not be saved in time after the "
                    "run was stopped."
                ),
            )
            return False
        finally:
            await driver.close()

    async def register_artifact(
        self,
        *,
        driver: RuntimeDriver,
        workspace: ExecutionWorkspace,
        lease: NotebookLease,
        saved: RuntimeFileMetadata | None = None,
    ) -> None:
        # Availability means a saved file exists, not that execution succeeded.
        try:
            await self._artifacts.register_notebook(
                driver=driver,
                workspace=workspace,
                lease=lease,
                saved=saved,
            )
        except ExecutionLeaseLostError:
            raise
        except Exception as exc:
            log_runtime_failure(
                logger,
                exc,
                phase="NOTEBOOK_ARTIFACT_REGISTER",
                execution_id=lease.execution_id,
                fencing_token=lease.fencing_token,
            )
            await self._diagnostics.record(
                lease,
                exc,
                phase="NOTEBOOK_ARTIFACT_REGISTER",
                category=DiagnosticCategory.ARTIFACT,
            )
            raise ExecutionCompletionError(
                "NOTEBOOK_ARTIFACT_REGISTER"
            ) from exc

    async def _record_projection(
        self,
        lease: NotebookLease,
        *,
        status: NotebookProjectionStatus,
        attempt_count: int,
        error_message: str | None = None,
        error: Exception | None = None,
        phase: str = "NOTEBOOK_WRITE",
        notebook_path: str | None = None,
    ) -> None:
        async with self._session_factory() as session, session.begin():
            execution = await require_owned_execution(session, lease)
            if notebook_path is not None:
                # A run that failed before its kernel started has no
                # path yet; the file just saved is its notebook.
                execution.notebook_path = notebook_path
            execution.notebook_projection_status = status
            execution.notebook_projection_attempt_count += attempt_count
            execution.notebook_projection_error = error_message
            execution.notebook_projected_at = (
                utc_now() if status == "SUCCEEDED" else None
            )
            execution.updated_at = utc_now()

        if error is not None:
            await self._diagnostics.record(
                lease, error, phase=phase, category=DiagnosticCategory.NOTEBOOK
            )

    async def _assert_active_lease(self, lease: NotebookLease) -> None:
        async with self._session_factory() as session:
            await require_owned_execution(session, lease)

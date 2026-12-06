"""Remove finished Executions' records, Artifact files, or both.

Nothing here runs by itself: an operator names the Executions with filters
and chooses the scope. A purge takes only what no Worker can still need,
one Execution per transaction, so an interrupted call leaves every
Execution either untouched or purged and the next call goes on.
"""

import asyncio
import logging
import shutil
from pathlib import Path, PurePosixPath
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    SQLColumnExpression,
    and_,
    delete,
    exists,
    func,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from executor_service.application.execution_purge import (
    PurgeCommand,
    PurgeResultView,
)
from executor_service.domain.enums import (
    ArtifactStatus,
    ArtifactStorageType,
    ExecutionStatus,
    OutboxStatus,
    PurgeScope,
    RetryStrategy,
    RuntimePool,
    RuntimeSessionCleanupStatus,
    RuntimeType,
)
from executor_service.domain.models import utc_now
from executor_service.domain.runtime import RuntimeDriverError
from executor_service.domain.tenants import user_storage_path
from executor_service.infrastructure.db.models import (
    ExecutionArtifactORM,
    ExecutionAttemptORM,
    ExecutionDiagnosticORM,
    ExecutionEventORM,
    ExecutionEventSequenceORM,
    ExecutionHandoverORM,
    ExecutionOperationORM,
    ExecutionORM,
    ExecutionRetryORM,
    ExecutionStepAttemptORM,
    ExecutionStepORM,
    ExecutionStepRunORM,
    MaintenanceRunTargetORM,
    OutboxEventORM,
)
from executor_service.infrastructure.db.models.events import (
    PurgedStreamTenantORM,
)
from executor_service.infrastructure.result_storage.paths import (
    RESULT_DIRECTORY,
)
from executor_service.infrastructure.runtime_storage import (
    FleetRuntimeStorageAccess,
    StoragePoolUnavailableError,
)

logger = logging.getLogger(__name__)

_TERMINAL = (
    ExecutionStatus.SUCCEEDED,
    ExecutionStatus.FAILED,
    ExecutionStatus.CANCELLED,
)
# Children of an Execution, each before the rows it refers to. Deleting
# them here does not rely on the database cascading from the Execution.
_RECORD_TABLES = (
    ExecutionStepRunORM,
    ExecutionStepAttemptORM,
    ExecutionStepORM,
    ExecutionDiagnosticORM,
)
_REMAINING_TABLES = (
    MaintenanceRunTargetORM,
    ExecutionArtifactORM,
    ExecutionOperationORM,
    ExecutionRetryORM,
    ExecutionAttemptORM,
    ExecutionHandoverORM,
    ExecutionEventSequenceORM,
)


type StoragePools = set[tuple[RuntimeType, RuntimePool]]


class ExecutionPurger:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        runtime_storage: FleetRuntimeStorageAccess,
        storage_root: Path,
    ) -> None:
        self._session_factory = session_factory
        self._runtime_storage = runtime_storage
        self._results_root = storage_root.resolve() / RESULT_DIRECTORY

    async def purge(self, command: PurgeCommand) -> PurgeResultView:
        matched = _matched(command)
        eligible = and_(matched, *_not_held(command.scope))
        skipped: dict[str, int] = {}
        async with self._session_factory() as session:
            matched_count = await _count(session, matched)
            eligible_count = await _count(session, eligible)
            for reason, held in _held(command.scope).items():
                count = await _count(session, and_(matched, held))
                if count:
                    skipped[reason] = count
            execution_ids = (
                []
                if command.dry_run
                else list(
                    await session.scalars(
                        select(ExecutionORM.id)
                        .where(eligible)
                        .order_by(
                            ExecutionORM.purge_retry_at.asc().nulls_first(),
                            ExecutionORM.finished_at,
                            ExecutionORM.id,
                        )
                        .limit(command.limit)
                    )
                )
            )
        unavailable_pools: StoragePools = set()
        purged = 0
        for execution_id in execution_ids:
            try:
                purged += await self._purge_one(
                    execution_id, command.scope, eligible, unavailable_pools
                )
            except (RuntimeDriverError, OSError) as exc:
                logger.warning(
                    "Execution purge skipped: storage did not delete"
                    " execution_id=%s error_type=%s",
                    execution_id,
                    type(exc).__name__,
                )
                reason = "storage_unavailable"
                skipped[reason] = skipped.get(reason, 0) + 1
                # Put a failed candidate behind untried rows, even for limit=1.
                async with self._session_factory() as session, session.begin():
                    await session.execute(
                        update(ExecutionORM)
                        .where(ExecutionORM.id == execution_id, eligible)
                        .values(purge_retry_at=utc_now())
                    )
        if purged:
            logger.info(
                "Execution purge scope=%s purged=%s matched=%s",
                command.scope,
                purged,
                matched_count,
            )
        return PurgeResultView(
            scope=command.scope,
            dry_run=command.dry_run,
            matched=matched_count,
            eligible=eligible_count,
            purged=purged,
            remaining=max(eligible_count - purged, 0),
            skipped=skipped,
        )

    async def _purge_one(
        self,
        execution_id: UUID,
        scope: PurgeScope,
        eligible: ColumnElement[bool],
        unavailable_pools: StoragePools,
    ) -> int:
        async with self._session_factory() as session, session.begin():
            # Checked again under the lock: a retry or a cleanup may have
            # taken the Execution since it was listed.
            execution = await session.scalar(
                select(ExecutionORM)
                .where(ExecutionORM.id == execution_id, eligible)
                .with_for_update(skip_locked=True)
            )
            if execution is None:
                return 0
            # Files go first. If the transaction then fails, the Execution
            # still matches and the next call finishes it; the other order
            # could leave files that nothing refers to.
            if scope == PurgeScope.ARTIFACTS:
                await self._delete_artifact_files(
                    session, execution, unavailable_pools
                )
                execution.purge_retry_at = None
                return 1
            if scope == PurgeScope.ALL:
                await self._delete_workspace(
                    session, execution, unavailable_pools
                )
            directory = self._results_root / str(execution.id)
            try:
                await asyncio.to_thread(shutil.rmtree, directory)
            except FileNotFoundError as exc:
                if (
                    exc.filename != str(directory)
                    and exc.filename != directory
                ):
                    raise
            await _delete_records(session, execution.id)
            if scope == PurgeScope.RECORDS:
                execution.records_purged_at = utc_now()
                execution.purge_retry_at = None
                # Without its Steps the Execution cannot run again.
                execution.retry_strategy = RetryStrategy.NOT_RETRYABLE
                execution.retry_from_sequence = None
                return 1
            await session.execute(
                insert(PurgedStreamTenantORM)
                .values(tenant_id=execution.tenant_id)
                .on_conflict_do_nothing(index_elements=["tenant_id"])
            )
            for table in _REMAINING_TABLES:
                await session.execute(
                    delete(table).where(table.execution_id == execution.id)
                )
            await session.execute(
                delete(ExecutionORM).where(ExecutionORM.id == execution.id)
            )
            return 1

    async def _delete_artifact_files(
        self,
        session: AsyncSession,
        execution: ExecutionORM,
        unavailable_pools: StoragePools,
    ) -> None:
        artifacts = list(
            await session.scalars(
                select(ExecutionArtifactORM)
                .where(_live_artifact(execution.id))
                .with_for_update()
            )
        )
        owner_path = user_storage_path(execution.tenant_id, execution.user_id)
        paths = [
            artifact.relative_path
            for artifact in artifacts
            if artifact.relative_path is not None
            and _inside(artifact.relative_path, owner_path)
        ]
        if paths:
            await self._delete_from_pool(
                session, execution, unavailable_pools, files=paths
            )
        now = utc_now()
        for artifact in artifacts:
            artifact.status = ArtifactStatus.DELETED
            artifact.updated_at = now

    def _storage_for(self, session: AsyncSession) -> FleetRuntimeStorageAccess:
        storage = self._runtime_storage
        if isinstance(storage, FleetRuntimeStorageAccess):
            return storage.using_session(session)
        return storage

    async def _delete_workspace(
        self,
        session: AsyncSession,
        execution: ExecutionORM,
        unavailable_pools: StoragePools,
    ) -> None:
        workspace = execution.workspace_path
        # A stored path that is not this Execution's own folder is left
        # alone rather than trusted.
        if (
            workspace is None
            or not _inside(
                workspace,
                user_storage_path(execution.tenant_id, execution.user_id),
            )
            or PurePosixPath(workspace).parts[-2:]
            != ("executions", str(execution.id))
        ):
            return
        await self._delete_from_pool(
            session, execution, unavailable_pools, workspace=workspace
        )

    async def _delete_from_pool(
        self,
        session: AsyncSession,
        execution: ExecutionORM,
        unavailable_pools: StoragePools,
        *,
        files: list[str] | None = None,
        workspace: str | None = None,
    ) -> None:
        pool = (execution.runtime_type, execution.runtime_pool)
        if pool in unavailable_pools:
            raise StoragePoolUnavailableError(
                "Pool already unavailable in this purge."
            )
        try:
            await self._storage_for(session).delete(
                execution.runtime_type,
                execution.runtime_target_id,
                execution.runtime_pool,
                files=files,
                workspace=workspace,
            )
        except StoragePoolUnavailableError:
            unavailable_pools.add(pool)
            raise


def _matched(command: PurgeCommand) -> ColumnElement[bool]:
    conditions: list[ColumnElement[bool]] = [
        ExecutionORM.status.in_(command.statuses or _TERMINAL)
    ]
    for column, value in (
        (ExecutionORM.tenant_id, command.tenant_id),
        (ExecutionORM.user_id, command.user_id),
        (ExecutionORM.project_id, command.project_id),
        (ExecutionORM.session_id, command.session_id),
        (ExecutionORM.id, command.execution_id),
    ):
        if value is not None:
            conditions.append(column == value)
    if command.finished_before is not None:
        conditions.append(ExecutionORM.finished_at < command.finished_before)
    if command.finished_after is not None:
        conditions.append(ExecutionORM.finished_at >= command.finished_after)
    if command.scope == PurgeScope.RECORDS:
        conditions.append(ExecutionORM.records_purged_at.is_(None))
    elif command.scope == PurgeScope.ARTIFACTS:
        conditions.append(exists().where(_live_artifact(ExecutionORM.id)))
    return and_(*conditions)


def _held(scope: PurgeScope) -> dict[str, ColumnElement[bool]]:
    """Why a matched Execution must wait, as conditions on its row."""

    held = {
        # Its kernel is still to be deleted, or kept for a retry.
        "runtime_session_held": and_(
            ExecutionORM.runtime_session_id.is_not(None),
            or_(
                ExecutionORM.runtime_session_cleanup_status.in_(
                    [
                        RuntimeSessionCleanupStatus.PENDING,
                        RuntimeSessionCleanupStatus.FAILED,
                    ]
                ),
                and_(
                    ExecutionORM.retry_strategy
                    == RetryStrategy.FROM_FAILED_STEP,
                    ExecutionORM.retained_runtime_session_until > utc_now(),
                ),
            ),
        ),
    }
    if scope != PurgeScope.ARTIFACTS:
        # The Outbox still has to publish events that the purge deletes.
        held["events_unpublished"] = exists().where(
            OutboxEventORM.aggregate_id == ExecutionORM.id,
            OutboxEventORM.status == OutboxStatus.PENDING,
        )
    return held


def _not_held(scope: PurgeScope) -> list[ColumnElement[bool]]:
    return [~condition for condition in _held(scope).values()]


def _live_artifact(
    execution_id: UUID | SQLColumnExpression[UUID],
) -> ColumnElement[bool]:
    return and_(
        ExecutionArtifactORM.execution_id == execution_id,
        ExecutionArtifactORM.status != ArtifactStatus.DELETED,
        ExecutionArtifactORM.storage_type == ArtifactStorageType.PV,
    )


def _inside(path: str, owner_path: str) -> bool:
    parts = PurePosixPath(path)
    return (
        "\\" not in path
        and ".." not in parts.parts
        and parts.is_relative_to(owner_path)
    )


async def _count(session: AsyncSession, condition: ColumnElement[bool]) -> int:
    return int(
        await session.scalar(
            select(func.count()).select_from(ExecutionORM).where(condition)
        )
        or 0
    )


async def _delete_records(session: AsyncSession, execution_id: UUID) -> None:
    # Artifacts outlive the Steps that produced them.
    await session.execute(
        update(ExecutionArtifactORM)
        .where(ExecutionArtifactORM.execution_id == execution_id)
        .values(execution_step_id=None, execution_step_attempt_id=None)
    )
    for table in _RECORD_TABLES:
        await session.execute(
            delete(table).where(table.execution_id == execution_id)
        )
    # The Outbox refers to events and blocks their deletion; what is left
    # of it here is already published.
    await session.execute(
        delete(OutboxEventORM).where(
            OutboxEventORM.aggregate_id == execution_id
        )
    )
    await session.execute(
        delete(ExecutionEventORM).where(
            ExecutionEventORM.execution_id == execution_id
        )
    )

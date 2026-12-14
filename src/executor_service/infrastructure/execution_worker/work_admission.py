"""Admission of durable Execution work into the local job dispatcher."""

import logging
from datetime import datetime
from uuid import UUID

from sqlalchemy import ColumnElement, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from executor_service.domain.enums import ExecutionStatus
from executor_service.domain.models import utc_now
from executor_service.infrastructure.db.models import (
    ExecutionHandoverORM,
    ExecutionORM,
)
from executor_service.infrastructure.execution_worker.cancellation import (
    CancellationProcessor,
)
from executor_service.infrastructure.execution_worker.dispatcher import (
    ExecutionJobDispatcher,
)
from executor_service.infrastructure.execution_worker.runner import (
    ExecutionRunner,
)
from executor_service.infrastructure.runtime_target_selector import (
    RuntimeTargetSelector,
)

logger = logging.getLogger(__name__)


class WorkAdmissionProcessor:
    """Polls PostgreSQL, the source of truth, for work this Worker can take.

    Cancellations use a bounded admission lane. Work under another Worker's lease is
    left to that Worker. Released Steps and then new runs share the
    Worker's free slots, so a backlog or a scale-in costs each Pod a
    bounded number of claims per pass, and work spreads across replicas.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        dispatcher: ExecutionJobDispatcher,
        runner: ExecutionRunner,
        cancellation: CancellationProcessor,
        *,
        target_selector: RuntimeTargetSelector,
        worker_id: str,
        max_active_jobs: int,
        max_cancellations: int = 4,
    ) -> None:
        self._session_factory = session_factory
        self._dispatcher = dispatcher
        self._runner = runner
        self._cancellation = cancellation
        self._target_selector = target_selector
        self._worker_id = worker_id
        self._max_cancellations = max_cancellations
        self._max_active_jobs = max_active_jobs
        self._run_cursor: tuple[datetime, UUID] | None = None
        self._full = False

    async def reconcile(self) -> int:
        cancellations = await self.dispatch_cancellations()
        async with self._session_factory() as session:
            free_slots = (
                self._max_active_jobs - self._dispatcher.active_job_count
            )
            if free_slots <= 0:
                if not self._full:
                    self._full = True
                    logger.warning(
                        "Executor Worker full; new Executions wait "
                        "active_job_count=%s max_active=%s",
                        self._dispatcher.active_job_count,
                        self._max_active_jobs,
                    )
                return len(cancellations)
            if self._full:
                self._full = False
                logger.info(
                    "Executor Worker has free slots again free_slots=%s",
                    free_slots,
                )
            # A released Step keeps running on its kernel and its journal
            # keeps the output, so waiting for a slot loses nothing.
            handovers = await self._oldest_handovers(session, free_slots)
            runs = await self._next_runs(session, free_slots - len(handovers))
        for execution_id in (*handovers, *runs):
            self._dispatcher.dispatch(
                execution_id, self._runner.run(execution_id)
            )
        return len(cancellations) + len(handovers) + len(runs)

    async def dispatch_cancellations(self) -> list[UUID]:
        active = self._dispatcher.cancellation_ids
        available = self._max_cancellations - len(active)
        if available <= 0:
            return []
        async with self._session_factory() as session:
            candidates = await self._claimable_cancellations(
                session, active, available
            )
        dispatched = []
        for execution_id in candidates:
            # A deadline audit may have dispatched while the query awaited I/O.
            active = self._dispatcher.cancellation_ids
            if len(active) >= self._max_cancellations:
                break
            if execution_id not in active:
                self._dispatcher.dispatch(
                    execution_id,
                    self._cancellation.cancel(execution_id),
                    replace=True,
                )
                dispatched.append(execution_id)
        return dispatched

    async def _claimable_cancellations(
        self, session: AsyncSession, active: set[UUID], limit: int
    ) -> list[UUID]:
        now = utc_now()
        return list(
            await session.scalars(
                select(ExecutionORM.id)
                .where(
                    ExecutionORM.status == ExecutionStatus.CANCEL_REQUESTED,
                    ExecutionORM.id.not_in(active),
                    _free_or_mine(
                        ExecutionORM.lease_owner,
                        ExecutionORM.lease_expires_at,
                        self._worker_id,
                        now,
                    ),
                    _free_or_mine(
                        ExecutionORM.cancellation_lease_owner,
                        ExecutionORM.cancellation_lease_expires_at,
                        self._worker_id,
                        now,
                    ),
                )
                .order_by(ExecutionORM.updated_at, ExecutionORM.id)
                .limit(limit)
            )
        )

    async def _oldest_handovers(
        self, session: AsyncSession, limit: int
    ) -> list[UUID]:
        return list(
            await session.scalars(
                select(ExecutionORM.id)
                .join(
                    ExecutionHandoverORM,
                    ExecutionHandoverORM.execution_id == ExecutionORM.id,
                )
                .where(ExecutionORM.status == ExecutionStatus.RUNNING)
                .order_by(
                    ExecutionHandoverORM.paused_since,
                    ExecutionHandoverORM.execution_id,
                )
                .limit(limit)
            )
        )

    async def _next_runs(
        self, session: AsyncSession, limit: int
    ) -> list[UUID]:
        """Oldest waiting runs, rotating so blocked ones cannot starve others."""

        if limit <= 0:
            return []

        query = (
            select(
                ExecutionORM.created_at,
                ExecutionORM.id,
                ExecutionORM.status,
                ExecutionORM.runtime_session_id,
                ExecutionORM.runtime_pool,
                ExecutionORM.runtime_type,
                ExecutionORM.runtime_profile,
            )
            .where(
                ExecutionORM.status.in_(
                    [ExecutionStatus.QUEUED, ExecutionStatus.FINALIZING]
                )
            )
            .order_by(ExecutionORM.created_at, ExecutionORM.id)
            .limit(limit)
        )
        cursor = self._run_cursor
        if cursor is None:
            rows = list(await session.execute(query))
        else:
            # Finish this rotation in the same pass, even when the previous
            # page ended exactly at the last row. The ranges never overlap.
            key = tuple_(ExecutionORM.created_at, ExecutionORM.id)
            rows = list(await session.execute(query.where(key > cursor)))
            if len(rows) < limit:
                rows.extend(
                    await session.execute(
                        query.where(key <= cursor).limit(limit - len(rows))
                    )
                )
        self._run_cursor = (
            (rows[-1].created_at, rows[-1].id) if len(rows) == limit else None
        )
        # A run that needs a new kernel can only be claimed where a Target
        # admits it. Asking once per kind of Target, without locks, spares
        # every such run a claim transaction while the Targets are full.
        admitted: dict[tuple[object, object, str], bool] = {}
        runs: list[UUID] = []
        for row in rows:
            if (
                row.status == ExecutionStatus.QUEUED
                and row.runtime_session_id is None
            ):
                kind = (
                    row.runtime_pool,
                    row.runtime_type,
                    row.runtime_profile,
                )
                if kind not in admitted:
                    execution = await session.get(ExecutionORM, row.id)
                    admitted[kind] = (
                        execution is not None
                        and await self._target_selector.admits(
                            session, execution
                        )
                    )
                if not admitted[kind]:
                    continue
            runs.append(row.id)
        return runs


def _free_or_mine(
    owner: InstrumentedAttribute[str | None],
    expires_at: InstrumentedAttribute[datetime | None],
    worker_id: str,
    now: datetime,
) -> ColumnElement[bool]:
    return or_(
        owner.is_(None),
        owner == worker_id,
        expires_at.is_(None),
        expires_at <= now,
    )

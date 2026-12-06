"""Fenced Execution lease validation and heartbeat renewal."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from executor_service.domain.enums import AttemptStatus, ExecutionStatus
from executor_service.domain.models import utc_now
from executor_service.infrastructure.db.models import (
    ExecutionAttemptORM,
    ExecutionORM,
)
from executor_service.infrastructure.execution_leases import (
    CancellationLease,
    ExecutionLease,
    ExecutionLeaseLostError,
    require_active_cancellation_lease,
    require_active_lease,
)
from executor_service.settings import Settings

logger = logging.getLogger(__name__)

# The message a job is cancelled with once its lease is lost. Cleanup code
# that sees it leaves the database and the Runtime to the new owner.
LEASE_LOST_CANCEL_MESSAGE = "execution lease lost"


def cancelled_by_lost_lease(error: BaseException) -> bool:
    return (
        isinstance(error, asyncio.CancelledError)
        and LEASE_LOST_CANCEL_MESSAGE in error.args
    )


class ExecutionLeaseWatch:
    """Renews a job's lease and stops the job as soon as the lease is lost.

    Without it a job keeps following its Step until it next writes, holding
    a dispatcher slot for as long as the Step runs although another Worker
    already owns the Execution.
    """

    def __init__(
        self, heartbeat: "asyncio.Task[None]", owner: "asyncio.Task[Any]"
    ) -> None:
        self._heartbeat = heartbeat
        self._owner = owner
        self._lost = False
        heartbeat.add_done_callback(self._on_heartbeat_done)

    @property
    def lost(self) -> bool:
        return self._lost

    def _on_heartbeat_done(self, heartbeat: "asyncio.Task[None]") -> None:
        if heartbeat.cancelled() or not isinstance(
            heartbeat.exception(), ExecutionLeaseLostError
        ):
            return
        self._lost = True
        self._owner.cancel(LEASE_LOST_CANCEL_MESSAGE)

    def release(self) -> bool:
        """Withdraw this watch's cancellation of the job.

        True when nothing else cancelled the job, which may then return
        normally; False when, say, a shutdown also cancelled it.
        """
        return self._owner.uncancel() == 0

    async def stop(self) -> None:
        # Detach first: a lease lost from here on must not cancel cleanup.
        self._heartbeat.remove_done_callback(self._on_heartbeat_done)
        self._heartbeat.cancel()
        await asyncio.gather(self._heartbeat, return_exceptions=True)


class LeaseHeartbeatManager:
    """Validates and renews fenced execution and cancellation leases."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
    ) -> None:
        self._session_factory = session_factory
        self._heartbeat_seconds = settings.execution_heartbeat_seconds
        self._lease_seconds = settings.execution_lease_seconds

    async def assert_execution(
        self,
        lease: ExecutionLease,
        *,
        allowed_statuses: tuple[ExecutionStatus, ...] = (
            ExecutionStatus.RUNNING,
        ),
    ) -> None:
        async with self._session_factory() as session, session.begin():
            await require_active_lease(
                session,
                lease,
                allowed_statuses=allowed_statuses,
            )

    async def owns_execution(self, lease: ExecutionLease) -> bool:
        """False once another Worker took over; its kernel must survive."""

        try:
            await self.assert_execution(lease)
        except ExecutionLeaseLostError:
            return False
        return True

    async def assert_cancellation(self, lease: CancellationLease) -> None:
        async with self._session_factory() as session, session.begin():
            await require_active_cancellation_lease(session, lease)

    def watch_execution(self, lease: ExecutionLease) -> ExecutionLeaseWatch:
        """Renew ``lease`` in the background for the calling job."""
        owner = asyncio.current_task()
        if owner is None:
            raise RuntimeError("A lease watch needs a running task.")
        return ExecutionLeaseWatch(
            asyncio.create_task(
                self.run_execution(lease),
                name=f"heartbeat-{lease.execution_id}",
            ),
            owner,
        )

    async def run_execution(self, lease: ExecutionLease) -> None:
        await self._renew_until_lost(
            lambda: self.renew_execution(lease), lease.execution_id
        )

    async def run_cancellation(self, lease: CancellationLease) -> None:
        await self._renew_until_lost(
            lambda: self.renew_cancellation(lease), lease.execution_id
        )

    async def _renew_until_lost(
        self, renew: Callable[[], Awaitable[None]], execution_id: UUID
    ) -> None:
        # Only a lost fence ends the heartbeat. A database blip is retried
        # next interval; the lease outlasts several missed renewals.
        while True:
            await asyncio.sleep(self._heartbeat_seconds)
            try:
                await renew()
            except ExecutionLeaseLostError:
                raise
            except Exception:
                logger.warning(
                    "Lease heartbeat failed; retrying next interval"
                    " execution_id=%s",
                    execution_id,
                    exc_info=True,
                )

    async def renew_cancellation(self, lease: CancellationLease) -> None:
        now = utc_now()
        lease_expires = now + timedelta(seconds=self._lease_seconds)
        async with self._session_factory() as session, session.begin():
            result = await session.execute(
                update(ExecutionORM)
                .where(
                    ExecutionORM.id == lease.execution_id,
                    ExecutionORM.status == ExecutionStatus.CANCEL_REQUESTED,
                    ExecutionORM.cancellation_lease_owner == lease.owner,
                    ExecutionORM.fencing_token == lease.fencing_token,
                    ExecutionORM.cancellation_lease_expires_at.is_not(None),
                    ExecutionORM.cancellation_lease_expires_at > now,
                )
                .values(
                    cancellation_lease_expires_at=lease_expires,
                    updated_at=now,
                )
            )
            if getattr(result, "rowcount", None) != 1:
                raise ExecutionLeaseLostError(
                    f"Execution {lease.execution_id} cancellation heartbeat "
                    f"lost fence {lease.fencing_token}."
                )

    async def renew_execution(self, lease: ExecutionLease) -> None:
        now = utc_now()
        lease_expires = now + timedelta(seconds=self._lease_seconds)
        async with self._session_factory() as session, session.begin():
            execution_update = await session.execute(
                update(ExecutionORM)
                .where(
                    ExecutionORM.id == lease.execution_id,
                    ExecutionORM.status == ExecutionStatus.RUNNING,
                    ExecutionORM.lease_owner == lease.owner,
                    ExecutionORM.fencing_token == lease.fencing_token,
                    ExecutionORM.lease_expires_at.is_not(None),
                    ExecutionORM.lease_expires_at > now,
                )
                .values(
                    heartbeat_at=now,
                    lease_expires_at=lease_expires,
                    updated_at=now,
                )
            )
            if getattr(execution_update, "rowcount", None) != 1:
                raise ExecutionLeaseLostError(
                    f"Execution {lease.execution_id} heartbeat lost fence "
                    f"{lease.fencing_token}."
                )
            attempt_update = await session.execute(
                update(ExecutionAttemptORM)
                .where(
                    ExecutionAttemptORM.id == lease.attempt_id,
                    ExecutionAttemptORM.status == AttemptStatus.RUNNING,
                    ExecutionAttemptORM.lease_owner == lease.owner,
                    ExecutionAttemptORM.fencing_token == lease.fencing_token,
                    ExecutionAttemptORM.lease_expires_at.is_not(None),
                    ExecutionAttemptORM.lease_expires_at > now,
                )
                .values(
                    heartbeat_at=now,
                    lease_expires_at=lease_expires,
                )
            )
            if getattr(attempt_update, "rowcount", None) != 1:
                raise ExecutionLeaseLostError(
                    f"Execution Attempt {lease.attempt_id} heartbeat lost "
                    f"fence {lease.fencing_token}."
                )

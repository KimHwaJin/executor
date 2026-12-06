"""Fleet-aware access to Runtime-owned storage."""

import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from copy import copy
from uuid import UUID

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from executor_service.domain.enums import (
    RuntimePool,
    RuntimeTargetStatus,
    RuntimeType,
)
from executor_service.domain.runtime import (
    RuntimeCommunicationError,
    RuntimeDriver,
    RuntimeDriverError,
    RuntimeDriverFactory,
    RuntimeFileContent,
    RuntimeFileMetadata,
    RuntimeFileRangeError,
    RuntimeFileStreamer,
    RuntimeFileUnavailableError,
)
from executor_service.infrastructure.db.models import RuntimeTargetORM
from executor_service.infrastructure.runtime_drivers import (
    RuntimeDriverProvider,
)
from executor_service.infrastructure.runtime_registry import (
    RuntimeTargetRegistry,
)

logger = logging.getLogger(__name__)


class StoragePoolUnavailableError(RuntimeDriverError):
    """No target in the requested pool can be reached for storage."""


class FleetRuntimeStorageAccess:
    """Access storage only within its originating runtime type and pool.

    Every Target of one type and pool mounts the same storage, so each call
    tries the Execution's own Target first and then the others in name
    order until one succeeds.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        registry: RuntimeTargetRegistry,
        driver_factory: RuntimeDriverFactory,
    ) -> None:
        self._session_factory = session_factory
        self._bound_session: AsyncSession | None = None
        self._drivers = RuntimeDriverProvider(registry, driver_factory)

    def using_session(
        self, session: AsyncSession
    ) -> "FleetRuntimeStorageAccess":
        """Look up fallback targets on the connection already held by the caller."""
        bound = copy(self)
        bound._bound_session = session
        return bound

    async def read_notebook(
        self,
        runtime_type: RuntimeType,
        preferred_target_id: UUID | None,
        path: str,
        *,
        runtime_pool: RuntimePool,
    ) -> dict[str, object]:
        return await self._on_first_working_target(
            (runtime_type, preferred_target_id, runtime_pool),
            "read",
            lambda driver: driver.read_notebook(path),
        )

    async def write_notebook(
        self,
        runtime_type: RuntimeType,
        preferred_target_id: UUID | None,
        path: str,
        notebook: dict[str, object],
        *,
        runtime_pool: RuntimePool,
    ) -> None:
        await self._on_first_working_target(
            (runtime_type, preferred_target_id, runtime_pool),
            "write",
            lambda driver: driver.write_notebook(path, notebook),
        )

    async def write_text(
        self,
        runtime_type: RuntimeType,
        preferred_target_id: UUID | None,
        path: str,
        content: str,
        *,
        runtime_pool: RuntimePool,
    ) -> RuntimeFileMetadata:
        async def write(driver: RuntimeDriver) -> RuntimeFileMetadata:
            await driver.write_text(path, content)
            return await driver.file_metadata(path)

        return await self._on_first_working_target(
            (runtime_type, preferred_target_id, runtime_pool), "write", write
        )

    async def delete(
        self,
        runtime_type: RuntimeType,
        preferred_target_id: UUID | None,
        runtime_pool: RuntimePool,
        *,
        files: list[str] | None = None,
        workspace: str | None = None,
    ) -> None:
        """Remove files, or a whole Execution workspace, from shared storage."""

        async def delete(driver: RuntimeDriver) -> None:
            if workspace is not None:
                await driver.delete_workspace(workspace)
            if files:
                await driver.delete_files(files)

        await self._on_first_working_target(
            (runtime_type, preferred_target_id, runtime_pool), "delete", delete
        )

    @asynccontextmanager
    async def open_file(
        self,
        runtime_type: RuntimeType,
        preferred_target_id: UUID | None,
        path: str,
        range_header: str | None,
        *,
        runtime_pool: RuntimePool,
    ) -> AsyncIterator[RuntimeFileContent]:
        last_error: Exception | None = None
        for target in await self._required_candidates(
            runtime_type, preferred_target_id, runtime_pool
        ):
            driver = self._drivers.create(target)
            if not isinstance(driver, RuntimeFileStreamer):
                await driver.close()
                last_error = RuntimeDriverError(
                    "Runtime Driver does not support Artifact content streaming."
                )
                continue
            async with AsyncExitStack() as stack:
                stack.push_async_callback(driver.close)
                try:
                    opened = await stack.enter_async_context(
                        driver.open_file(path, range_header)
                    )
                except (RuntimeFileRangeError, RuntimeFileUnavailableError):
                    raise
                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        "Runtime download setup failed; trying another target"
                        " runtime_target_id=%s",
                        target.id,
                    )
                    continue
                # Once metadata is handed to HTTP, never switch to another
                # target, even if zero body bytes have been emitted yet.
                yield opened
                return
        raise RuntimeDriverError(
            "All Runtime Targets failed to stream shared storage."
        ) from last_error

    async def _on_first_working_target[T](
        self,
        scope: tuple[RuntimeType, UUID | None, RuntimePool],
        action: str,
        call: Callable[[RuntimeDriver], Awaitable[T]],
    ) -> T:
        """Run one storage call on the first Target that completes it."""
        last_error: Exception | None = None
        all_unreachable = True
        for target in await self._required_candidates(*scope):
            driver = self._drivers.create(target)
            try:
                return await call(driver)
            except Exception as exc:
                last_error = exc
                if not isinstance(exc, RuntimeCommunicationError):
                    all_unreachable = False
                logger.warning(
                    "Runtime storage %s failed; trying another shared-storage"
                    " target runtime_target_id=%s",
                    action,
                    target.id,
                )
            finally:
                await driver.close()
        message = f"All Runtime Targets failed to {action} shared storage."
        if all_unreachable:
            raise StoragePoolUnavailableError(message) from last_error
        raise RuntimeDriverError(message) from last_error

    async def _required_candidates(
        self,
        runtime_type: RuntimeType,
        preferred_target_id: UUID | None,
        runtime_pool: RuntimePool,
    ) -> list[RuntimeTargetORM]:
        targets = await self._candidates(
            runtime_type, preferred_target_id, runtime_pool
        )
        if not targets:
            raise StoragePoolUnavailableError(
                "No healthy Runtime Target can access shared storage."
            )
        return targets

    async def _candidates(
        self,
        runtime_type: RuntimeType,
        preferred_target_id: UUID | None,
        runtime_pool: RuntimePool,
    ) -> list[RuntimeTargetORM]:
        preferred = case(
            (RuntimeTargetORM.id == preferred_target_id, 0), else_=1
        )
        async with (
            nullcontext(self._bound_session)
            if self._bound_session is not None
            else self._session_factory()
        ) as session:
            return list(
                await session.scalars(
                    select(RuntimeTargetORM)
                    .where(
                        RuntimeTargetORM.runtime_type == runtime_type,
                        RuntimeTargetORM.pool == runtime_pool,
                        RuntimeTargetORM.enabled.is_(True),
                        RuntimeTargetORM.status.in_(
                            [
                                RuntimeTargetStatus.ACTIVE,
                                RuntimeTargetStatus.DRAINING,
                            ]
                        ),
                    )
                    .order_by(preferred, RuntimeTargetORM.name)
                )
            )

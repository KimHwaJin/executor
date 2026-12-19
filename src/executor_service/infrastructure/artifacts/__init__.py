"""Runtime-backed Artifact discovery and persistence."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from executor_service.domain.enums import ArtifactStatus, ArtifactType
from executor_service.domain.runtime import (
    RuntimeFileMetadata,
    RuntimeStorage,
    RuntimeStorageSnapshot,
)
from executor_service.infrastructure.artifacts.descriptors import (
    runtime_file_descriptor,
)
from executor_service.infrastructure.artifacts.discovery import (
    ArtifactDiscovery,
)
from executor_service.infrastructure.artifacts.models import (
    ArtifactDescriptor,
    ArtifactManifestEntry,
)
from executor_service.infrastructure.artifacts.persistence import (
    ArtifactPersistence,
)
from executor_service.infrastructure.artifacts.validation import (
    ARTIFACT_DIRECTORY_TYPES,
)
from executor_service.infrastructure.execution_leases import (
    CancellationLease,
    ExecutionLease,
    RecoveredExecution,
)
from executor_service.infrastructure.workspace import ExecutionWorkspace


class ExecutionArtifactManager:
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        self._discovery = ArtifactDiscovery()
        self._persistence = ArtifactPersistence(session_factory)

    async def snapshot(
        self, driver: RuntimeStorage, workspace: ExecutionWorkspace
    ) -> RuntimeStorageSnapshot:
        return await driver.artifact_snapshot(workspace.runtime_relative_path)

    async def discover_and_register(
        self,
        *,
        driver: RuntimeStorage,
        workspace: ExecutionWorkspace,
        before: RuntimeStorageSnapshot,
        lease: ExecutionLease,
        sequence: int,
        status: ArtifactStatus,
        allow_cancel_requested: bool = False,
    ) -> tuple[list[UUID], RuntimeStorageSnapshot]:
        """Register what a cell left; also return the storage it left."""
        descriptors, current = await self._discovery.discover(
            driver, workspace, before, status
        )
        registered = await self._persistence.persist(
            descriptors,
            lease=lease,
            sequence=sequence,
            allow_cancel_requested=allow_cancel_requested,
        )
        return registered, current

    async def register_notebook(
        self,
        *,
        driver: RuntimeStorage,
        workspace: ExecutionWorkspace,
        lease: ExecutionLease | CancellationLease | RecoveredExecution,
        saved: RuntimeFileMetadata | None = None,
    ) -> list[UUID]:
        """Register the notebook file; ``saved`` is what its save reported.

        A Runtime that reported nothing is asked for the file's metadata.
        """
        metadata = saved or await driver.file_metadata(workspace.notebook_path)
        descriptor = runtime_file_descriptor(
            metadata,
            ArtifactType.NOTEBOOK,
            ArtifactStatus.AVAILABLE,
            runtime_type=workspace.runtime_type,
            metadata={"content_semantics": "CURRENT_FILE"},
        )
        return await self._persistence.persist_notebook(
            descriptor, lease=lease
        )


__all__ = [
    "ARTIFACT_DIRECTORY_TYPES",
    "ArtifactDescriptor",
    "ArtifactDiscovery",
    "ArtifactManifestEntry",
    "ArtifactPersistence",
    "ExecutionArtifactManager",
    "runtime_file_descriptor",
]

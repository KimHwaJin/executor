"""Storage-neutral preparation of registered Artifact content downloads."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath
from uuid import UUID

from executor_service.application.execution_queries import (
    ExecutionQueryService,
)
from executor_service.domain.enums import ArtifactStatus, ArtifactStorageType
from executor_service.domain.errors import (
    ArtifactContentUnavailableError,
    ArtifactRangeNotSatisfiableError,
)
from executor_service.domain.runtime import (
    RuntimeArtifactContentAccess,
    RuntimeByteRange,
    RuntimeFileRangeError,
    RuntimeFileUnavailableError,
)
from executor_service.domain.tenants import user_storage_path


@dataclass(frozen=True, slots=True)
class ArtifactContent:
    name: str
    media_type: str
    checksum_sha256: str
    byte_range: RuntimeByteRange
    body: AsyncIterator[bytes]


class ArtifactContentService:
    def __init__(
        self,
        queries: ExecutionQueryService,
        runtime_storage: RuntimeArtifactContentAccess,
    ) -> None:
        self._queries = queries
        self._runtime_storage = runtime_storage

    @asynccontextmanager
    async def open(
        self, artifact_id: UUID, range_header: str | None
    ) -> AsyncIterator[ArtifactContent]:
        artifact = await self._queries.artifact(artifact_id)
        if artifact.status != ArtifactStatus.AVAILABLE:
            raise ArtifactContentUnavailableError(
                "Artifact content is available only for AVAILABLE Artifacts."
            )
        if artifact.storage_type != ArtifactStorageType.PV:
            raise ArtifactContentUnavailableError(
                "Artifact content download is not configured for this storage type."
            )
        if artifact.relative_path is None:
            raise ArtifactContentUnavailableError(
                "Artifact storage path is missing."
            )
        execution = await self._queries.execution(artifact.execution_id)
        _require_owned_path(
            artifact.relative_path,
            user_storage_path(execution.tenant_id, execution.user_id),
        )
        try:
            async with self._runtime_storage.open_file(
                execution.runtime_type,
                execution.runtime_target_id,
                artifact.relative_path,
                range_header,
                runtime_pool=execution.runtime_pool,
            ) as opened:
                # Registration metadata is an observation, not the current
                # file's read boundary or its download checksum.
                yield ArtifactContent(
                    name=artifact.name,
                    media_type=artifact.media_type
                    or "application/octet-stream",
                    checksum_sha256=opened.checksum_sha256,
                    byte_range=opened.byte_range,
                    body=opened.body,
                )
        except RuntimeFileRangeError as exc:
            raise ArtifactRangeNotSatisfiableError(str(exc), exc.size) from exc
        except RuntimeFileUnavailableError as exc:
            raise ArtifactContentUnavailableError(str(exc)) from exc


def _require_owned_path(value: str, owner_path: str) -> None:
    """Refuse a stored path that leaves the Execution user's storage.

    Registration applies the same rule; this covers a row stored before it.
    """

    path = PurePosixPath(value)
    if (
        "\\" in value
        or ".." in path.parts
        or not path.is_relative_to(owner_path)
    ):
        raise ArtifactContentUnavailableError(
            "Artifact storage path is outside the Execution user's storage."
        )

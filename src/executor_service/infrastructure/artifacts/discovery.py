"""Discover manifest-declared and workspace-diff Runtime Artifacts."""

from executor_service.domain.enums import ArtifactStatus
from executor_service.domain.errors import ArtifactRegistrationError
from executor_service.domain.runtime import (
    RuntimeArtifactReader,
    RuntimeStorage,
    RuntimeStorageSnapshot,
)
from executor_service.infrastructure.artifacts.descriptors import (
    manifest_descriptor,
    runtime_file_descriptor,
)
from executor_service.infrastructure.artifacts.models import (
    ArtifactDescriptor,
    ArtifactManifestEntry,
)
from executor_service.infrastructure.artifacts.validation import (
    infer_artifact_type,
)
from executor_service.infrastructure.workspace import ExecutionWorkspace


class ArtifactDiscovery:
    async def discover(
        self,
        driver: RuntimeStorage,
        workspace: ExecutionWorkspace,
        before: RuntimeStorageSnapshot,
        status: ArtifactStatus,
    ) -> list[ArtifactDescriptor]:
        path = workspace.runtime_relative_path
        if isinstance(driver, RuntimeArtifactReader):
            current, manifest = await driver.snapshot_with_manifest(
                path, before.manifest_size
            )
        else:
            manifest = await driver.read_manifest(path, before.manifest_size)
            current = await driver.artifact_snapshot(path)
        manifest_descriptors = await self._manifest_descriptors(
            driver, workspace, manifest, status
        )
        declared_paths = {item.relative_path for item in manifest_descriptors}
        previous = {state.path: state for state in before.files}
        automatic: list[ArtifactDescriptor] = []
        for state in current.files:
            if (
                state.path in declared_paths
                or previous.get(state.path) == state
            ):
                continue
            artifact_type = infer_artifact_type(state, workspace)
            if artifact_type is None:
                continue
            metadata = await driver.file_metadata(state.path)
            descriptor = runtime_file_descriptor(
                metadata,
                artifact_type,
                status,
                runtime_type=workspace.runtime_type,
                metadata={"discovery": "runtime-workspace-diff"},
            )
            automatic.append(descriptor)
        return [*manifest_descriptors, *automatic]

    async def _manifest_descriptors(
        self,
        driver: RuntimeStorage,
        workspace: ExecutionWorkspace,
        content: bytes,
        status: ArtifactStatus,
    ) -> list[ArtifactDescriptor]:
        try:
            lines = content.decode("utf-8").splitlines()
        except UnicodeDecodeError as exc:
            raise ArtifactRegistrationError(
                "Artifact manifest must be UTF-8."
            ) from exc
        descriptors: list[ArtifactDescriptor] = []
        for line_number, raw in enumerate(lines, start=1):
            if not raw.strip():
                continue
            try:
                entry = ArtifactManifestEntry.model_validate_json(raw)
                descriptors.append(
                    await manifest_descriptor(driver, workspace, entry, status)
                )
            except Exception as exc:
                raise ArtifactRegistrationError(
                    "Invalid Artifact manifest entry near appended line "
                    f"{line_number}."
                ) from exc
        return descriptors

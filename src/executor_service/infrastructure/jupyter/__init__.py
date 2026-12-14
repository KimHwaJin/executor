"""Jupyter implementation of the RuntimeDriver contract."""

from contextlib import AbstractAsyncContextManager
from datetime import datetime
from typing import Any
from uuid import UUID

import httpx

from executor_service.domain.runtime import (
    RuntimeAbortResult,
    RuntimeCatchUpHandler,
    RuntimeExecutionResult,
    RuntimeFileContent,
    RuntimeFileMetadata,
    RuntimeKernelUsage,
    RuntimeNotebookPreparationResult,
    RuntimeNotebookSourceCell,
    RuntimeOutputHandler,
    RuntimeResourceObservation,
    RuntimeStorageSnapshot,
)
from executor_service.infrastructure.jupyter.execution import (
    JupyterKernelExecutor,
)
from executor_service.infrastructure.jupyter.observability import (
    JupyterObservabilityClient,
)
from executor_service.infrastructure.jupyter.protocol import (
    as_output_record,
)
from executor_service.infrastructure.jupyter.sessions import (
    JupyterSessionClient,
)
from executor_service.infrastructure.jupyter.storage import (
    JupyterStorageClient,
)
from executor_service.infrastructure.jupyter.transport import (
    JupyterHttpTransport,
)


class JupyterRuntimeDriver:
    def __init__(
        self,
        endpoint: str,
        token: str,
        request_timeout_seconds: float = 30,
        storage_timeout_seconds: float = 300,
        max_output_message_bytes: int = 33554432,
        *,
        stream_reconnect_seconds: float = 30,
    ) -> None:
        self._transport = JupyterHttpTransport(
            endpoint,
            token,
            request_timeout_seconds,
            storage_timeout_seconds,
        )
        self._observability = JupyterObservabilityClient(self._transport)
        self._sessions = JupyterSessionClient(self._transport)
        self._execution = JupyterKernelExecutor(
            self._transport,
            max_output_message_bytes,
            reconnect_seconds=stream_reconnect_seconds,
        )
        self._storage = JupyterStorageClient(self._transport)

    @property
    def _client(self) -> httpx.AsyncClient:
        """Compatibility seam for the existing transport-level tests."""

        return self._transport.client

    @_client.setter
    def _client(self, value: httpx.AsyncClient) -> None:
        self._transport.client = value

    async def close(self) -> None:
        await self._transport.close()

    async def status(self) -> dict[str, Any]:
        return await self._observability.status()

    async def supported_profiles(self) -> list[str]:
        return await self._observability.supported_profiles()

    async def resource_status(self) -> RuntimeResourceObservation:
        return await self._observability.resource_status()

    async def kernel_usage(self) -> tuple[RuntimeKernelUsage, ...]:
        return await self._observability.kernel_usage()

    async def reserve_session(self) -> str:
        return await self._sessions.reserve()

    async def start_reserved_session(
        self, session_id: str, profile: str, working_directory: str
    ) -> None:
        await self._sessions.start_reserved(
            session_id, profile, working_directory
        )

    async def start_session(self, profile: str, working_directory: str) -> str:
        return await self._sessions.start(profile, working_directory)

    async def interrupt_session(self, session_id: str) -> None:
        await self._sessions.interrupt(session_id)

    async def abort_session(
        self, session_id: str, timeout_seconds: float
    ) -> RuntimeAbortResult:
        return await self._sessions.abort(session_id, timeout_seconds)

    async def delete_session(self, session_id: str) -> None:
        await self._sessions.delete(session_id)

    async def session_last_activity(self, session_id: str) -> datetime | None:
        return await self._sessions.last_activity(session_id)

    async def session_exists(self, session_id: str) -> bool:
        return await self._sessions.exists(session_id)

    async def list_session_ids(self) -> frozenset[str]:
        return await self._sessions.list_ids()

    async def start_execution(
        self,
        session_id: str,
        request_id: UUID,
        code: str,
        expected_instance_id: str | None = None,
    ) -> str:
        return await self._execution.start(
            session_id, request_id, code, expected_instance_id
        )

    async def follow_execution(
        self,
        session_id: str,
        request_id: UUID,
        output_handler: RuntimeOutputHandler,
        on_caught_up: RuntimeCatchUpHandler | None = None,
    ) -> RuntimeExecutionResult:
        return await self._execution.follow(
            session_id, request_id, output_handler, on_caught_up
        )

    async def release_execution(
        self, session_id: str, request_id: UUID
    ) -> None:
        await self._execution.release(session_id, request_id)

    async def prepare_notebook(
        self,
        workspace_path: str,
        execution_id: UUID,
        runtime_profile: str,
        cells: tuple[RuntimeNotebookSourceCell, ...],
    ) -> RuntimeNotebookPreparationResult:
        return await self._storage.prepare_notebook(
            workspace_path,
            execution_id,
            runtime_profile,
            cells,
        )

    async def prepare_workspace(
        self, workspace_path: str, owner_path: str, owner_uid: int
    ) -> None:
        await self._storage.prepare_workspace(
            workspace_path, owner_path, owner_uid
        )

    async def artifact_snapshot(
        self, workspace_path: str
    ) -> RuntimeStorageSnapshot:
        return await self._storage.artifact_snapshot(workspace_path)

    async def snapshot_with_manifest(
        self, workspace_path: str, start: int
    ) -> tuple[RuntimeStorageSnapshot, bytes]:
        return await self._storage.snapshot_with_manifest(
            workspace_path, start
        )

    async def file_metadata(self, path: str) -> RuntimeFileMetadata:
        return await self._storage.file_metadata(path)

    async def read_manifest(self, workspace_path: str, start: int) -> bytes:
        return await self._storage.read_manifest(workspace_path, start)

    async def write_notebook(
        self, path: str, notebook: dict[str, Any]
    ) -> RuntimeFileMetadata | None:
        return await self._storage.write_notebook(path, notebook)

    async def read_notebook(self, path: str) -> dict[str, Any]:
        return await self._storage.read_notebook(path)

    async def write_text(self, path: str, content: str) -> None:
        await self._storage.write_text(path, content)

    async def delete_files(self, paths: list[str]) -> None:
        await self._storage.delete_files(paths)

    async def delete_workspace(self, workspace_path: str) -> None:
        await self._storage.delete_workspace(workspace_path)

    def open_file(
        self, path: str, range_header: str | None
    ) -> AbstractAsyncContextManager[RuntimeFileContent]:
        return self._storage.open_file(path, range_header)


_as_output_record = as_output_record


__all__ = [
    "JupyterHttpTransport",
    "JupyterKernelExecutor",
    "JupyterObservabilityClient",
    "JupyterRuntimeDriver",
    "JupyterSessionClient",
    "JupyterStorageClient",
    "as_output_record",
]

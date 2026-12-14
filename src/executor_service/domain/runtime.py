"""Runtime driver contracts shared by the application and infrastructure layers."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from executor_service.domain.enums import (
    RuntimeAbortStatus,
    RuntimePool,
    RuntimeType,
)


@dataclass(frozen=True)
class RuntimeCapabilities:
    """What a Runtime type supports beyond the core RuntimeDriver contract.

    The core contract (sessions, code execution, ordered outputs, workspace
    files while a session lives) is required of every Runtime. Executor
    checks these flags instead of the Runtime type before relying on more.
    """

    # Session state survives between Operations, which MULTI requires.
    stateful_sessions: bool
    # follow_execution can replay a started request from another process,
    # so a running Step can move to another Worker without re-running.
    execution_journal: bool
    # Workspace files outlive the session and are shared by every Target
    # of the type, so notebooks and Artifacts can stay on Runtime storage.
    durable_workspace: bool


@dataclass(frozen=True)
class RuntimeOffering:
    """Profiles and capabilities that one Runtime type offers callers."""

    profiles: tuple[str, ...]
    capabilities: RuntimeCapabilities


class RuntimeDriverError(RuntimeError):
    """An execution runtime could not be reached or used."""


class RuntimeUnreachableError(RuntimeDriverError):
    """The runtime did not answer: no connection, or a gateway error."""


class RuntimeCommunicationError(RuntimeUnreachableError):
    """A transport or gateway failure prevented a usable response."""


class RuntimeConnectionFailedError(RuntimeCommunicationError):
    """The connection failed before the request was sent."""


class RuntimeKernelNotStartedError(RuntimeDriverError):
    """Activation of a reserved kernel definitively did not start it."""


class RuntimeSessionLostError(RuntimeDriverError):
    """The runtime process executing the request disappeared or restarted."""


class RuntimeFileRangeError(RuntimeDriverError):
    def __init__(self, size: int) -> None:
        super().__init__("Requested Runtime file range is not satisfiable.")
        self.size = size


class RuntimeFileUnavailableError(RuntimeDriverError):
    """The registered file is missing or changed during download setup."""


@dataclass(frozen=True, slots=True)
class RuntimeByteRange:
    start: int
    end: int
    size: int
    partial: bool

    @property
    def length(self) -> int:
        return max(self.end - self.start + 1, 0)


@dataclass(frozen=True, slots=True)
class RuntimeFileContent:
    byte_range: RuntimeByteRange
    checksum_sha256: str
    body: AsyncIterator[bytes]


class NotebookProjectionInterruptedError(RuntimeError):
    """Interrupted execution did not project the latest notebook snapshot."""

    def __init__(self, reason: str = "Step interruption") -> None:
        super().__init__(
            f"Notebook projection was not refreshed after {reason}. "
            "The notebook may be stale; inspect the Step result reference "
            "for any preserved output."
        )


class ExecutionCompletionError(RuntimeError):
    """Required post-code delivery failed; replaying code is not a repair."""

    def __init__(self, phase: str) -> None:
        self.phase = phase
        super().__init__(
            f"Required execution completion failed at {phase}; "
            "successful Step results are preserved. Code retry is disabled. "
            "Inspect execution diagnostics for the underlying cause."
        )


class RuntimeExecutionError(RuntimeDriverError):
    """The submitted code itself failed; the session remains usable."""

    # What the failed code used, when the Runtime measured it.
    usage: "RuntimeStepUsage | None" = None


class RuntimeExecutionTimeoutError(RuntimeExecutionError):
    def __init__(self, scope: str, timeout_seconds: float) -> None:
        super().__init__(
            f"{scope} timeout expired after {timeout_seconds:.3f} seconds."
        )
        self.scope = scope
        self.timeout_seconds = timeout_seconds


RuntimeOutputLimitKind = Literal["MESSAGE_SIZE", "JOURNAL_SIZE"]


class RuntimeOutputLimitExceededError(RuntimeExecutionError):
    """A size ceiling prevented complete output delivery."""

    def __init__(
        self,
        max_bytes: int | None = None,
        *,
        kind: RuntimeOutputLimitKind = "MESSAGE_SIZE",
        message: str | None = None,
    ) -> None:
        if kind == "MESSAGE_SIZE":
            if max_bytes is None or max_bytes <= 0:
                raise ValueError("A positive message size limit is required.")
            message = (
                "Runtime output message exceeded the configured "
                f"{max_bytes}-byte safety limit; the Step result is "
                "incomplete."
            )
        elif kind == "JOURNAL_SIZE":
            message = (
                (message or "Runtime output exceeded the journal limit.")
                + " The Step result is incomplete; reduce displayed output "
                "or write large results to artifacts."
            )
        else:
            raise ValueError("Unsupported Runtime output limit kind.")
        super().__init__(message)
        self.kind: RuntimeOutputLimitKind = kind


@dataclass(frozen=True, slots=True)
class RuntimeStepUsage:
    """One Step's kernel peak memory (RSS) and CPU time, as measured."""

    peak_memory_bytes: int | None
    cpu_seconds: float | None


@dataclass(frozen=True, slots=True)
class RuntimeExecutionResult:
    execution_count: int | None
    usage: RuntimeStepUsage | None = None


@dataclass(frozen=True, slots=True)
class RuntimeOutputRepresentation:
    media_type: str
    encoding: str
    content: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RuntimeOutputRecord:
    kind: str
    representations: tuple[RuntimeOutputRepresentation, ...]
    stream_name: str | None = None
    execution_count: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RuntimeNotebookSourceCell:
    sequence: int
    operation_id: UUID
    step_id: UUID
    source: str


@dataclass(frozen=True, slots=True)
class RuntimeNotebookPreparationResult:
    notebook_path: str
    prepared_cell_count: int
    total_cell_count: int
    metadata: "RuntimeFileMetadata | None" = None


RuntimeOutputHandler = Callable[[RuntimeOutputRecord], Awaitable[None]]
# Called once the replay of already-recorded output has been delivered;
# the argument says whether the execution had already finished.
RuntimeCatchUpHandler = Callable[[bool], Awaitable[None]]


@runtime_checkable
class RuntimeNotebookPreparer(Protocol):
    async def prepare_notebook(
        self,
        workspace_path: str,
        execution_id: UUID,
        runtime_profile: str,
        cells: tuple[RuntimeNotebookSourceCell, ...],
    ) -> RuntimeNotebookPreparationResult: ...


@dataclass(frozen=True, slots=True)
class RuntimeAbortResult:
    status: RuntimeAbortStatus
    message: str | None = None


@dataclass(frozen=True, slots=True)
class RuntimeResourceMetric:
    used: float | int | None
    capacity: float | int | None
    utilization: float | None
    source: str | None
    estimated: bool | None
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RuntimeResourceObservation:
    process_count: int | None
    cpu: RuntimeResourceMetric
    memory: RuntimeResourceMetric


@dataclass(frozen=True, slots=True)
class RuntimeKernelUsage:
    """One running kernel's processes, memory (RSS) and CPU time now."""

    kernel_id: str
    execution_state: str | None
    process_count: int | None
    memory_bytes: int | None
    cpu_seconds: float | None


@dataclass(frozen=True, slots=True)
class RuntimeFileState:
    path: str
    size_bytes: int
    modified_ns: int


@dataclass(frozen=True, slots=True)
class RuntimeStorageSnapshot:
    files: tuple[RuntimeFileState, ...]
    manifest_size: int


@dataclass(frozen=True, slots=True)
class RuntimeFileMetadata:
    path: str
    name: str
    size_bytes: int
    modified_ns: int
    media_type: str | None
    checksum_sha256: str


@runtime_checkable
class RuntimeArtifactReader(Protocol):
    async def snapshot_with_manifest(
        self, workspace_path: str, start: int
    ) -> tuple[RuntimeStorageSnapshot, bytes]: ...


class RuntimeStorage(Protocol):
    async def prepare_workspace(
        self, workspace_path: str, owner_path: str, owner_uid: int
    ) -> None:
        """Create the workspace and give ``owner_path`` to ``owner_uid`` alone."""
        ...

    async def artifact_snapshot(
        self, workspace_path: str
    ) -> RuntimeStorageSnapshot: ...

    async def file_metadata(self, path: str) -> RuntimeFileMetadata: ...

    async def read_manifest(
        self, workspace_path: str, start: int
    ) -> bytes: ...

    async def write_notebook(
        self, path: str, notebook: dict[str, Any]
    ) -> RuntimeFileMetadata | None: ...

    async def read_notebook(self, path: str) -> dict[str, Any]: ...

    async def write_text(self, path: str, content: str) -> None: ...

    async def delete_files(self, paths: list[str]) -> None:
        """Remove files; one already gone is not an error."""
        ...

    async def delete_workspace(self, workspace_path: str) -> None:
        """Remove an Execution's workspace; one already gone is not an error."""
        ...


@runtime_checkable
class ReservableKernelDriver(Protocol):
    """Reserve a cleanup address before launching the kernel process."""

    async def reserve_session(self) -> str: ...
    async def start_reserved_session(
        self, session_id: str, profile: str, working_directory: str
    ) -> None: ...


@runtime_checkable
class RuntimeDriver(RuntimeStorage, Protocol):
    async def close(self) -> None: ...

    async def status(self) -> dict[str, Any]: ...

    async def supported_profiles(self) -> list[str]: ...

    async def resource_status(self) -> RuntimeResourceObservation: ...

    async def kernel_usage(self) -> tuple[RuntimeKernelUsage, ...]: ...

    async def start_session(
        self, profile: str, working_directory: str
    ) -> str: ...

    async def interrupt_session(self, session_id: str) -> None: ...

    async def abort_session(
        self, session_id: str, timeout_seconds: float
    ) -> RuntimeAbortResult: ...

    async def delete_session(self, session_id: str) -> None: ...

    async def session_last_activity(self, session_id: str) -> datetime | None:
        """When the kernel last sent a message; None if it is gone."""
        ...

    async def session_exists(self, session_id: str) -> bool: ...

    async def list_session_ids(self) -> frozenset[str]:
        """Every session the Runtime holds now, read in one call."""
        ...

    async def start_execution(
        self,
        session_id: str,
        request_id: UUID,
        code: str,
        expected_instance_id: str | None = None,
    ) -> str:
        """Submit code at most once per request ID; the Runtime records it.

        Returns the kernel process the code went to; a resent request
        returns the same one. With ``expected_instance_id`` the code is sent
        only to that process: a restarted kernel raises
        RuntimeSessionLostError.
        """
        ...

    async def follow_execution(
        self,
        session_id: str,
        request_id: UUID,
        output_handler: RuntimeOutputHandler,
        on_caught_up: RuntimeCatchUpHandler | None = None,
    ) -> RuntimeExecutionResult:
        """Deliver every recorded output in order, then await completion.

        Any process may follow a started request; nothing is re-executed.
        """
        ...

    async def release_execution(
        self, session_id: str, request_id: UUID
    ) -> None: ...


@runtime_checkable
class RuntimeFileStreamer(Protocol):
    def open_file(
        self, path: str, range_header: str | None
    ) -> AbstractAsyncContextManager[RuntimeFileContent]: ...


class RuntimeDriverFactory(Protocol):
    def create(
        self,
        runtime_type: RuntimeType,
        connection_config: dict[str, Any],
        credential: str,
    ) -> RuntimeDriver: ...


class RuntimeStorageAccess(Protocol):
    async def read_notebook(
        self,
        runtime_type: RuntimeType,
        preferred_target_id: UUID | None,
        path: str,
        *,
        runtime_pool: RuntimePool,
    ) -> dict[str, Any]: ...

    async def write_notebook(
        self,
        runtime_type: RuntimeType,
        preferred_target_id: UUID | None,
        path: str,
        notebook: dict[str, Any],
        *,
        runtime_pool: RuntimePool,
    ) -> None: ...

    async def write_text(
        self,
        runtime_type: RuntimeType,
        preferred_target_id: UUID | None,
        path: str,
        content: str,
        *,
        runtime_pool: RuntimePool,
    ) -> RuntimeFileMetadata: ...


class RuntimeArtifactContentAccess(Protocol):
    def open_file(
        self,
        runtime_type: RuntimeType,
        preferred_target_id: UUID | None,
        path: str,
        range_header: str | None,
        *,
        runtime_pool: RuntimePool,
    ) -> AbstractAsyncContextManager[RuntimeFileContent]: ...

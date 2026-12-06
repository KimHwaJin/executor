"""Application-facing read models for execution history queries."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from executor_service.application.pagination import Page
from executor_service.domain.enums import (
    ArtifactStatus,
    ArtifactStorageType,
    ArtifactType,
    AttemptStatus,
    ExecutionStatus,
    FailureType,
    FinalizedBy,
    OperationMode,
    OperationStatus,
    OutboxStatus,
    RetryStrategy,
    RuntimeAbortStatus,
    RuntimePool,
    RuntimeSessionCleanupStatus,
    RuntimeType,
    StatusReasonCode,
    StepStatus,
    TriggerType,
)
from executor_service.domain.models import (
    ExecutionStep,
    NotebookProjectionStatus,
)


@dataclass(frozen=True, slots=True)
class StatusReason:
    """Why an Execution or Attempt is in its status."""

    code: FailureType | FinalizedBy | StatusReasonCode
    message: str
    detail: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class ExecutionSummaryView:
    id: UUID
    operation_mode: OperationMode
    operation_wait_timeout_seconds: int | None
    trigger_type: TriggerType
    user_id: str
    project_id: str | None
    session_id: str | None
    tenant_id: str
    metadata: dict[str, Any]
    status: ExecutionStatus
    version: int
    reason: StatusReason | None
    step_count: int
    created_by_client: str | None
    created_by: str | None
    updated_by_client: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


@dataclass(frozen=True, slots=True)
class ExecutionDetailView:
    id: UUID
    operation_mode: OperationMode
    operation_wait_timeout_seconds: int | None
    trigger_type: TriggerType
    user_id: str
    project_id: str | None
    session_id: str | None
    tenant_id: str
    metadata: dict[str, Any]
    runtime_type: RuntimeType
    runtime_pool: RuntimePool
    runtime_profile: str
    runtime_target_id: UUID | None
    runtime_session_id: str | None
    status: ExecutionStatus
    version: int
    reason: StatusReason | None
    workspace_path: str | None
    notebook_path: str | None
    notebook_projection_status: NotebookProjectionStatus
    notebook_projection_attempt_count: int
    notebook_projection_error: str | None
    notebook_projected_at: datetime | None
    retry_strategy: RetryStrategy
    retry_count: int
    retry_from_sequence: int | None
    retained_runtime_session_until: datetime | None
    recovery_count: int
    runtime_session_cleanup_status: RuntimeSessionCleanupStatus
    runtime_abort_status: RuntimeAbortStatus
    operation_wait_expires_at: datetime | None
    execution_expires_at: datetime | None
    created_by_client: str | None
    created_by: str | None
    updated_by_client: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    # Set once a purge removed the Steps and results but kept the Artifacts.
    records_purged_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ExecutionStepAttemptView:
    id: UUID
    execution_id: UUID
    execution_attempt_id: UUID
    execution_step_id: UUID
    sequence: int
    skill_name: str | None
    tool_name: str | None
    input_parameters: dict[str, Any]
    status: StepStatus
    output_summary: dict[str, Any]
    result_manifest_path: str | None
    result_manifest_checksum_sha256: str | None
    result_manifest_size_bytes: int | None
    result_fencing_token: int | None
    result_complete: bool | None
    result_representation_count: int
    result_total_size_bytes: int
    peak_memory_bytes: int | None
    cpu_seconds: float | None
    error_message: str | None
    created_by_client: str | None
    created_by: str | None
    updated_by_client: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime
    finished_at: datetime | None


@dataclass(frozen=True, slots=True)
class ExecutionAttemptView:
    id: UUID
    execution_id: UUID
    attempt_number: int
    runtime_type: RuntimeType
    runtime_profile: str
    runtime_target_id: UUID
    runtime_session_id: str | None
    status: AttemptStatus
    lease_owner: str | None
    lease_expires_at: datetime | None
    heartbeat_at: datetime
    error_message: str | None
    failure_type: FailureType | None
    retry_strategy: RetryStrategy
    runtime_session_cleanup_status: RuntimeSessionCleanupStatus
    runtime_abort_status: RuntimeAbortStatus
    created_by_client: str | None
    created_by: str | None
    updated_by_client: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime
    finished_at: datetime | None
    step_count: int


@dataclass(frozen=True, slots=True)
class ExecutionOperationView:
    id: UUID
    execution_id: UUID
    operation_number: int
    schema_version: str
    first_sequence: int
    last_sequence: int
    operation_timeout_seconds: int | None
    metadata: dict[str, Any]
    status: OperationStatus
    execution_attempt_id: UUID | None
    error_message: str | None
    created_by_client: str | None
    created_by: str | None
    updated_by_client: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    step_count: int


@dataclass(frozen=True, slots=True)
class ExecutionEventView:
    id: UUID
    execution_id: UUID
    event_sequence: int
    event_type: str
    schema_version: str
    payload: dict[str, Any]
    delivery_status: OutboxStatus | None
    publish_attempt_count: int | None
    created_by_client: str | None
    created_by: str | None
    updated_by_client: str | None
    updated_by: str | None
    available_at: datetime | None
    created_at: datetime
    updated_at: datetime
    published_at: datetime | None
    last_error: str | None


@dataclass(frozen=True, slots=True)
class ExecutionArtifactView:
    id: UUID
    execution_id: UUID
    execution_attempt_id: UUID | None
    execution_step_id: UUID | None
    execution_step_attempt_id: UUID | None
    parent_artifact_id: UUID | None
    external_parent_asset_id: str | None
    artifact_type: ArtifactType
    storage_type: ArtifactStorageType
    status: ArtifactStatus
    name: str
    description: str | None
    uri: str
    relative_path: str | None
    media_type: str | None
    size_bytes: int | None
    checksum_sha256: str | None
    metadata: dict[str, Any]
    created_by_client: str | None
    created_by: str | None
    updated_by_client: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class OperationResultSnapshot:
    execution: ExecutionDetailView
    operation: ExecutionOperationView
    steps: tuple[ExecutionStep, ...]


@dataclass(frozen=True, slots=True)
class ExecutionResultSnapshot:
    execution: ExecutionDetailView
    operations: tuple[ExecutionOperationView, ...]
    steps: tuple[ExecutionStep, ...]
    attempts: tuple[ExecutionAttemptView, ...]
    artifacts: tuple[ExecutionArtifactView, ...]


class ExecutionQueryService(Protocol):
    async def executions(
        self,
        *,
        user_id: str | None = None,
        project_id: str | None = None,
        session_id: str | None = None,
        tenant_id: str | None = None,
        trigger_type: TriggerType | None = None,
        status: ExecutionStatus | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionSummaryView]: ...

    async def execution(self, execution_id: UUID) -> ExecutionDetailView: ...

    async def wait_until_settled(
        self, execution_id: UUID, seconds: float
    ) -> None: ...

    async def steps(
        self,
        execution_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionStep]: ...

    async def step(
        self, execution_id: UUID, step_id: UUID
    ) -> ExecutionStep: ...

    async def attempts(
        self,
        execution_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionAttemptView]: ...

    async def attempt(
        self, execution_id: UUID, attempt_id: UUID
    ) -> ExecutionAttemptView: ...

    async def operations(
        self,
        execution_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionOperationView]: ...

    async def operation(
        self, execution_id: UUID, operation_id: UUID
    ) -> ExecutionOperationView: ...

    async def operation_steps(
        self,
        execution_id: UUID,
        operation_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionStep]: ...

    async def attempt_steps(
        self,
        execution_id: UUID,
        attempt_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionStepAttemptView]: ...

    async def events(
        self,
        execution_id: UUID,
        *,
        after_sequence: int = 0,
        cursor: str | None = None,
        limit: int = 200,
    ) -> Page[ExecutionEventView]: ...

    async def artifacts(
        self,
        execution_id: UUID,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionArtifactView]: ...

    async def search_artifacts(
        self,
        *,
        tenant_id: str,
        user_id: str | None = None,
        project_id: str | None = None,
        session_id: str | None = None,
        execution_id: UUID | None = None,
        status: ArtifactStatus | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        cursor: str | None = None,
        limit: int = 100,
    ) -> Page[ExecutionArtifactView]: ...

    async def artifact(self, artifact_id: UUID) -> ExecutionArtifactView: ...

    async def operation_result_snapshot(
        self, execution_id: UUID, operation_id: UUID
    ) -> OperationResultSnapshot: ...

    async def execution_result_snapshot(
        self, execution_id: UUID
    ) -> ExecutionResultSnapshot: ...

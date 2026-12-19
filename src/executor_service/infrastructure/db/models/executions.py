"""Execution root and Step SQLAlchemy ORM models."""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from executor_service.domain.enums import (
    CodeSourceType,
    ExecutionStatus,
    FailureType,
    FinalizedBy,
    OperationMode,
    RetryStrategy,
    RuntimeAbortStatus,
    RuntimePool,
    RuntimeSessionCleanupStatus,
    RuntimeType,
    StepStatus,
    TriggerType,
)
from executor_service.domain.models import (
    Execution,
    ExecutionStep,
    NotebookProjectionStatus,
    empty_output_summary,
    utc_now,
)
from executor_service.infrastructure.db.base import Base
from executor_service.infrastructure.db.models.common import (
    UTCDateTime,
    enum_type,
)


class ExecutionORM(Base):
    __tablename__ = "executions"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "idempotency_key",
            name="uq_executions_tenant_idempotency_key",
        ),
        CheckConstraint(
            "status IN ('QUEUED', 'RUNNING', 'WAITING_FOR_OPERATION', "
            "'FINALIZING', 'CANCEL_REQUESTED', 'CANCELLED', 'SUCCEEDED', 'FAILED')",
            name="valid_execution_status",
        ),
        CheckConstraint(
            "operation_mode IN ('SINGLE', 'MULTI')",
            name="valid_operation_mode",
        ),
        CheckConstraint(
            "(operation_mode = 'SINGLE' AND operation_wait_timeout_seconds IS NULL) OR "
            "(operation_mode = 'MULTI' AND operation_wait_timeout_seconds >= 30)",
            name="valid_operation_wait_timeout",
        ),
        CheckConstraint(
            "trigger_type IN ('INTERACTIVE', 'BATCH')",
            name="valid_trigger_type",
        ),
        CheckConstraint(
            "runtime_pool IN ('INTERACTIVE', 'BATCH')",
            name="valid_runtime_pool",
        ),
        CheckConstraint(
            "runtime_type IN ('JUPYTER')", name="valid_runtime_type"
        ),
        CheckConstraint("retry_count >= 0", name="non_negative_retry_count"),
        CheckConstraint(
            "recovery_count >= 0", name="non_negative_recovery_count"
        ),
        CheckConstraint(
            "failure_type IS NULL OR failure_type IN ('TOOL_ERROR', "
            "'INFRASTRUCTURE_ERROR', 'WORKER_SHUTDOWN', 'RUNTIME_UNAVAILABLE', "
            "'LEASE_EXPIRED', 'INTERNAL_ERROR', 'OPERATION_WAIT_TIMEOUT', "
            "'OPERATION_TIMEOUT', 'STEP_TIMEOUT', 'EXECUTION_TIMEOUT', "
            "'QUEUE_TIMEOUT', 'OUTPUT_LIMIT_EXCEEDED', "
            "'RUNTIME_SESSION_LOST', 'COMPLETION_FAILED')",
            name="valid_failure_type",
        ),
        CheckConstraint(
            "finalized_by IS NULL OR finalized_by IN "
            "('AGENT', 'WAIT_TIMEOUT', 'MAX_RUNTIME')",
            name="valid_finalized_by",
        ),
        CheckConstraint(
            "retry_strategy IN ('NOT_RETRYABLE', 'FROM_FAILED_STEP', 'FROM_START')",
            name="valid_retry_strategy",
        ),
        CheckConstraint(
            "runtime_session_cleanup_status IN ('NOT_REQUIRED', 'PENDING', 'SUCCEEDED', 'FAILED')",
            name="valid_runtime_session_cleanup_status",
        ),
        CheckConstraint(
            "runtime_abort_status IN ('NOT_REQUIRED', 'PENDING', "
            "'IDLE_CONFIRMED', 'SESSION_DELETED', 'SESSION_MISSING', 'FAILED')",
            name="valid_runtime_abort_status",
        ),
        CheckConstraint(
            "retry_from_sequence IS NULL OR retry_from_sequence >= 0",
            name="non_negative_retry_from_sequence",
        ),
        CheckConstraint(
            "fencing_token >= 0", name="non_negative_fencing_token"
        ),
        CheckConstraint(
            "notebook_projection_status IN "
            "('NOT_STARTED', 'PENDING', 'SUCCEEDED', 'FAILED')",
            name="valid_notebook_projection_status",
        ),
        CheckConstraint(
            "notebook_projection_attempt_count >= 0",
            name="non_negative_notebook_projection_attempt_count",
        ),
        Index("ix_executions_status_created_at", "status", "created_at", "id"),
        Index("ix_executions_created_cursor", "created_at", "id"),
        Index(
            "ix_executions_user_created_cursor",
            "user_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_executions_project_created_cursor",
            "project_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_executions_session_created_cursor",
            "session_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_executions_tenant_created_cursor",
            "tenant_id",
            "created_at",
            "id",
        ),
        Index("ix_executions_lease", "status", "lease_expires_at"),
        Index(
            "ix_executions_cancellation_lease",
            "status",
            "cancellation_lease_expires_at",
        ),
        Index(
            "ix_executions_retained_session_cleanup",
            "status",
            "retry_strategy",
            "retained_runtime_session_until",
        ),
        # Admission counts a Target's sessions on every claim; few rows
        # hold one, so the plain Target index reads far too many.
        Index(
            "ix_executions_runtime_target_session",
            "runtime_target_id",
            postgresql_where=text("runtime_session_id IS NOT NULL"),
            sqlite_where=text("runtime_session_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    # Unique per tenant (uq_executions_tenant_idempotency_key).
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    request_fingerprint: Mapped[str] = mapped_column(
        String(64), nullable=False
    )
    # Scoped to this Execution; it is stored on the row itself.
    cancel_idempotency_key: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )

    status: Mapped[ExecutionStatus] = mapped_column(
        enum_type(ExecutionStatus, "execution_status"), nullable=False
    )
    operation_mode: Mapped[OperationMode] = mapped_column(
        enum_type(OperationMode, "operation_mode"), nullable=False
    )
    operation_wait_timeout_seconds: Mapped[int | None] = mapped_column(Integer)
    trigger_type: Mapped[TriggerType] = mapped_column(
        enum_type(TriggerType, "trigger_type"), nullable=False
    )
    runtime_type: Mapped[RuntimeType] = mapped_column(
        enum_type(RuntimeType, "runtime_type"),
        nullable=False,
        default=RuntimeType.JUPYTER,
    )
    runtime_pool: Mapped[RuntimePool] = mapped_column(
        enum_type(RuntimePool, "runtime_pool"), nullable=False
    )
    runtime_profile: Mapped[str] = mapped_column(String(128), nullable=False)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    project_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tenant_id: Mapped[str] = mapped_column(String(64), nullable=False)
    execution_metadata: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSON, nullable=False, default=dict
    )
    cancellation_reason: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )
    cancellation_lease_owner: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )
    cancellation_lease_expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    # Historical UUID: resolves to an active target or its purge tombstone.
    runtime_target_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        nullable=True,
        index=True,
    )
    runtime_session_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )
    # The kernel process of runtime_session_id that ran this Execution's
    # first Step. Later Steps run only on it: a restart loses their state.
    runtime_instance_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True
    )
    workspace_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    notebook_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    notebook_projection_status: Mapped[NotebookProjectionStatus] = (
        mapped_column(String(16), nullable=False, default="NOT_STARTED")
    )
    notebook_projection_attempt_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    notebook_projection_error: Mapped[str | None] = mapped_column(Text)
    notebook_projected_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime()
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_type: Mapped[FailureType | None] = mapped_column(
        enum_type(FailureType, "failure_type"), nullable=True
    )
    lease_owner: Mapped[str | None] = mapped_column(String(255), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    heartbeat_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    fencing_token: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0
    )
    retry_strategy: Mapped[RetryStrategy] = mapped_column(
        enum_type(RetryStrategy, "retry_strategy"),
        nullable=False,
        default=RetryStrategy.NOT_RETRYABLE,
    )
    retry_from_sequence: Mapped[int | None] = mapped_column(Integer)
    retained_runtime_session_until: Mapped[datetime | None] = mapped_column(
        UTCDateTime()
    )
    retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    recovery_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    runtime_session_cleanup_status: Mapped[RuntimeSessionCleanupStatus] = (
        mapped_column(
            enum_type(
                RuntimeSessionCleanupStatus, "runtime_session_cleanup_status"
            ),
            nullable=False,
            default=RuntimeSessionCleanupStatus.NOT_REQUIRED,
        )
    )
    runtime_abort_status: Mapped[RuntimeAbortStatus] = mapped_column(
        enum_type(RuntimeAbortStatus, "runtime_abort_status"),
        nullable=False,
        default=RuntimeAbortStatus.NOT_REQUIRED,
    )
    finalization_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False
    )
    finalized_by: Mapped[FinalizedBy | None] = mapped_column(
        enum_type(FinalizedBy, "finalized_by"), nullable=True
    )
    active_operation_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True), nullable=True, index=True
    )
    operation_wait_expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True, index=True
    )
    execution_expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_by_client: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_by_client: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )
    started_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )
    # When a purge removed the Steps, events and stored results and left
    # this row for the Artifacts that still point at it.
    purge_retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    records_purged_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime(), nullable=True
    )

    steps: Mapped[list["ExecutionStepORM"]] = relationship(
        back_populates="execution",
        cascade="all, delete-orphan",
        # Loaded only where asked: a MULTI session keeps up to 1000 Steps
        # and most readers of an Execution need none of them.
        lazy="select",
        order_by="ExecutionStepORM.sequence",
    )

    @classmethod
    def from_domain(cls, execution: Execution) -> "ExecutionORM":
        return cls(
            id=execution.id,
            idempotency_key=execution.idempotency_key,
            request_fingerprint=execution.request_fingerprint,
            cancel_idempotency_key=execution.cancel_idempotency_key,
            status=execution.status,
            operation_mode=execution.operation_mode,
            operation_wait_timeout_seconds=execution.operation_wait_timeout_seconds,
            trigger_type=execution.trigger_type,
            runtime_type=execution.runtime_type,
            runtime_pool=execution.runtime_pool,
            runtime_profile=execution.runtime_profile,
            user_id=execution.user_id,
            project_id=execution.project_id,
            session_id=execution.session_id,
            tenant_id=execution.tenant_id,
            created_by_client=execution.created_by_client,
            created_by=execution.created_by,
            updated_by_client=execution.updated_by_client,
            updated_by=execution.updated_by,
            execution_metadata=execution.metadata,
            cancellation_reason=execution.cancellation_reason,
            runtime_target_id=execution.runtime_target_id,
            runtime_session_id=execution.runtime_session_id,
            workspace_path=execution.workspace_path,
            notebook_path=execution.notebook_path,
            notebook_projection_status=(execution.notebook_projection_status),
            notebook_projection_attempt_count=(
                execution.notebook_projection_attempt_count
            ),
            notebook_projection_error=execution.notebook_projection_error,
            notebook_projected_at=execution.notebook_projected_at,
            error_message=execution.error_message,
            failure_type=execution.failure_type,
            lease_owner=execution.lease_owner,
            lease_expires_at=execution.lease_expires_at,
            heartbeat_at=execution.heartbeat_at,
            retry_strategy=execution.retry_strategy,
            retry_from_sequence=execution.retry_from_sequence,
            retained_runtime_session_until=execution.retained_runtime_session_until,
            retry_count=execution.retry_count,
            recovery_count=execution.recovery_count,
            runtime_session_cleanup_status=execution.runtime_session_cleanup_status,
            runtime_abort_status=execution.runtime_abort_status,
            finalization_requested=execution.finalization_requested,
            finalized_by=execution.finalized_by,
            active_operation_id=execution.active_operation_id,
            operation_wait_expires_at=execution.operation_wait_expires_at,
            execution_expires_at=execution.execution_expires_at,
            version=execution.version,
            created_at=execution.created_at,
            updated_at=execution.updated_at,
            started_at=execution.started_at,
            finished_at=execution.finished_at,
            steps=[
                ExecutionStepORM.from_domain(step) for step in execution.steps
            ],
        )

    def to_domain(self) -> Execution:
        return Execution(
            id=self.id,
            idempotency_key=self.idempotency_key,
            request_fingerprint=self.request_fingerprint,
            cancel_idempotency_key=self.cancel_idempotency_key,
            status=self.status,
            operation_mode=self.operation_mode,
            operation_wait_timeout_seconds=self.operation_wait_timeout_seconds,
            trigger_type=self.trigger_type,
            runtime_type=self.runtime_type,
            runtime_pool=self.runtime_pool,
            runtime_profile=self.runtime_profile,
            user_id=self.user_id,
            project_id=self.project_id,
            session_id=self.session_id,
            tenant_id=self.tenant_id,
            created_by_client=self.created_by_client,
            created_by=self.created_by,
            updated_by_client=self.updated_by_client,
            updated_by=self.updated_by,
            metadata=self.execution_metadata,
            cancellation_reason=self.cancellation_reason,
            runtime_target_id=self.runtime_target_id,
            runtime_session_id=self.runtime_session_id,
            workspace_path=self.workspace_path,
            notebook_path=self.notebook_path,
            notebook_projection_status=self.notebook_projection_status,
            notebook_projection_attempt_count=(
                self.notebook_projection_attempt_count
            ),
            notebook_projection_error=self.notebook_projection_error,
            notebook_projected_at=self.notebook_projected_at,
            error_message=self.error_message,
            failure_type=self.failure_type,
            lease_owner=self.lease_owner,
            lease_expires_at=self.lease_expires_at,
            heartbeat_at=self.heartbeat_at,
            retry_strategy=self.retry_strategy,
            retry_from_sequence=self.retry_from_sequence,
            retained_runtime_session_until=self.retained_runtime_session_until,
            retry_count=self.retry_count,
            recovery_count=self.recovery_count,
            runtime_session_cleanup_status=self.runtime_session_cleanup_status,
            runtime_abort_status=self.runtime_abort_status,
            finalization_requested=self.finalization_requested,
            finalized_by=self.finalized_by,
            active_operation_id=self.active_operation_id,
            operation_wait_expires_at=self.operation_wait_expires_at,
            execution_expires_at=self.execution_expires_at,
            version=self.version,
            created_at=self.created_at,
            updated_at=self.updated_at,
            started_at=self.started_at,
            finished_at=self.finished_at,
            steps=[step.to_domain() for step in self.steps],
        )


class ExecutionStepORM(Base):
    __tablename__ = "execution_steps"
    __table_args__ = (
        UniqueConstraint(
            "execution_id",
            "sequence",
            name="uq_execution_steps_execution_sequence",
        ),
        CheckConstraint("sequence >= 0", name="non_negative_sequence"),
        CheckConstraint(
            "step_timeout_seconds IS NULL OR step_timeout_seconds >= 1",
            name="valid_step_timeout",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'SKIPPED', 'CANCELLED')",
            name="valid_step_status",
        ),
        CheckConstraint(
            "source_type IN ('INLINE', 'PATH')", name="valid_source_type"
        ),
        CheckConstraint(
            "(source_type = 'INLINE' AND source_path IS NULL) OR "
            "(source_type = 'PATH' AND source_path IS NOT NULL)",
            name="valid_source",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid4
    )
    execution_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("executions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    operation_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("execution_operations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    source_type: Mapped[CodeSourceType] = mapped_column(
        enum_type(CodeSourceType, "step_source_type"), nullable=False
    )
    source_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    source_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source_snapshot_path: Mapped[str] = mapped_column(Text, nullable=False)
    source_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    code_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    step_timeout_seconds: Mapped[int | None] = mapped_column(Integer)
    skill_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    tool_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[StepStatus] = mapped_column(
        enum_type(StepStatus, "step_status"),
        nullable=False,
        default=StepStatus.PENDING,
    )
    input_parameters: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=dict
    )
    output_summary: Mapped[dict[str, Any]] = mapped_column(
        JSON, nullable=False, default=empty_output_summary
    )
    result_execution_attempt_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("execution_attempts.id", ondelete="SET NULL"),
        nullable=True,
    )
    result_manifest_path: Mapped[str | None] = mapped_column(Text)
    result_manifest_checksum_sha256: Mapped[str | None] = mapped_column(
        String(64)
    )
    result_manifest_size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    result_fencing_token: Mapped[int | None] = mapped_column(BigInteger)
    result_complete: Mapped[bool | None] = mapped_column(Boolean)
    result_representation_count: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0
    )
    result_total_size_bytes: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by_client: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_by_client: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), nullable=False, default=utc_now
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=utc_now,
        onupdate=utc_now,
    )
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    execution: Mapped[ExecutionORM] = relationship(back_populates="steps")

    @classmethod
    def from_domain(cls, step: ExecutionStep) -> "ExecutionStepORM":
        return cls(
            id=step.id,
            operation_id=step.operation_id,
            sequence=step.sequence,
            source_type=step.source_type,
            source_path=step.source_path,
            source_sha256=step.source_sha256,
            source_snapshot_path=step.source_snapshot_path,
            source_size_bytes=step.source_size_bytes,
            code_hash=step.code_hash,
            step_timeout_seconds=step.step_timeout_seconds,
            skill_name=step.skill_name,
            tool_name=step.tool_name,
            status=step.status,
            input_parameters=step.input_parameters,
            output_summary=step.output_summary,
            result_execution_attempt_id=step.result_execution_attempt_id,
            result_manifest_path=step.result_manifest_path,
            result_manifest_checksum_sha256=(
                step.result_manifest_checksum_sha256
            ),
            result_manifest_size_bytes=step.result_manifest_size_bytes,
            result_fencing_token=step.result_fencing_token,
            result_complete=step.result_complete,
            result_representation_count=step.result_representation_count,
            result_total_size_bytes=step.result_total_size_bytes,
            error_message=step.error_message,
            created_by_client=step.created_by_client,
            created_by=step.created_by,
            updated_by_client=step.updated_by_client,
            updated_by=step.updated_by,
            created_at=step.created_at,
            updated_at=step.updated_at,
            started_at=step.started_at,
            finished_at=step.finished_at,
        )

    def to_domain(self) -> ExecutionStep:
        return ExecutionStep(
            id=self.id,
            operation_id=self.operation_id,
            sequence=self.sequence,
            code="",
            source_type=self.source_type,
            source_path=self.source_path,
            source_sha256=self.source_sha256,
            source_snapshot_path=self.source_snapshot_path,
            source_size_bytes=self.source_size_bytes,
            code_hash=self.code_hash,
            step_timeout_seconds=self.step_timeout_seconds,
            skill_name=self.skill_name,
            tool_name=self.tool_name,
            status=self.status,
            input_parameters=self.input_parameters,
            output_summary=self.output_summary,
            result_execution_attempt_id=self.result_execution_attempt_id,
            result_manifest_path=self.result_manifest_path,
            result_manifest_checksum_sha256=(
                self.result_manifest_checksum_sha256
            ),
            result_manifest_size_bytes=self.result_manifest_size_bytes,
            result_fencing_token=self.result_fencing_token,
            result_complete=self.result_complete,
            result_representation_count=self.result_representation_count,
            result_total_size_bytes=self.result_total_size_bytes,
            error_message=self.error_message,
            created_by_client=self.created_by_client,
            created_by=self.created_by,
            updated_by_client=self.updated_by_client,
            updated_by=self.updated_by,
            created_at=self.created_at,
            updated_at=self.updated_at,
            started_at=self.started_at,
            finished_at=self.finished_at,
        )

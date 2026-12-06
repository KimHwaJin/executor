"""Execution submission command handler."""

import logging
from collections.abc import Mapping
from uuid import UUID

from executor_service.application.commands import SubmitExecutionCommand
from executor_service.application.services.support import (
    SUBMIT_OPERATION_LOCATION,
    ExecutionCommandSupport,
    code_hash,
    ensure_same_fingerprint,
    fingerprint,
    required_operation_id,
    validate_submit,
)
from executor_service.application.services.types import (
    ExecutionCommandResult,
)
from executor_service.domain.enums import (
    OperationMode,
    RuntimePool,
    RuntimeType,
)
from executor_service.domain.errors import (
    InvalidExecutionSpecError,
    PersistenceConflictError,
    UnsupportedRuntimeCapabilityError,
    UnsupportedRuntimeProfileError,
)
from executor_service.domain.models import (
    Execution,
    ExecutionOperation,
    ExecutionStep,
)
from executor_service.domain.ports import UnitOfWork
from executor_service.domain.runtime import RuntimeOffering
from executor_service.domain.tenants import (
    RESERVED_TENANT_IDS,
    is_valid_tenant_id,
)

logger = logging.getLogger(__name__)


class ExecutionSubmissionCommands:
    def __init__(
        self,
        support: ExecutionCommandSupport,
        runtime_offerings: Mapping[RuntimeType, RuntimeOffering],
    ) -> None:
        self._support = support
        self._runtime_offerings = dict(runtime_offerings)

    @property
    def runtime_profiles(self) -> dict[str, tuple[str, ...]]:
        return {
            runtime_type.value: offering.profiles
            for runtime_type, offering in self._runtime_offerings.items()
        }

    async def submit(
        self, command: SubmitExecutionCommand
    ) -> ExecutionCommandResult:
        validate_submit(command)
        self._validate_tenant(command.tenant_id)
        self._support.validate_step_limits(
            0, len(command.steps), location=SUBMIT_OPERATION_LOCATION
        )
        self._support.validate_timeouts(
            command.operation_timeout_seconds,
            (step.step_timeout_seconds for step in command.steps),
            location=SUBMIT_OPERATION_LOCATION,
        )
        offering = self._runtime_offerings.get(command.runtime_type)
        if (
            offering is None
            or command.runtime_profile not in offering.profiles
        ):
            raise UnsupportedRuntimeProfileError(
                f"runtime_profile '{command.runtime_profile}' is not supported "
                f"for runtime_type '{command.runtime_type.value}'."
            )
        if (
            command.operation_mode == OperationMode.MULTI
            and not offering.capabilities.stateful_sessions
        ):
            raise UnsupportedRuntimeCapabilityError(
                f"runtime_type '{command.runtime_type.value}' keeps no session "
                "state between Operations, so it supports only SINGLE."
            )
        request_fingerprint = fingerprint(command)
        async with self._support.uow_factory() as uow:
            existing = await self._existing(uow, command, request_fingerprint)
        if existing is not None:
            return existing
        operation = ExecutionOperation(
            execution_id=UUID(int=0),
            operation_number=1,
            first_sequence=command.steps[0].sequence,
            last_sequence=command.steps[-1].sequence,
            operation_timeout_seconds=command.operation_timeout_seconds,
            metadata=command.operation_metadata,
            idempotency_key=command.idempotency_key,
            request_fingerprint=request_fingerprint,
            schema_version=command.spec_schema_version,
            created_by_client=command.actor_client,
            created_by=command.actor_id,
            updated_by_client=command.actor_client,
            updated_by=command.actor_id,
        )
        execution = Execution(
            idempotency_key=command.idempotency_key,
            request_fingerprint=request_fingerprint,
            operation_mode=command.operation_mode,
            operation_wait_timeout_seconds=(
                command.operation_wait_timeout_seconds
            ),
            trigger_type=command.trigger_type,
            runtime_type=command.runtime_type,
            runtime_pool=RuntimePool(command.trigger_type.value),
            runtime_profile=command.runtime_profile,
            user_id=command.user_id,
            project_id=command.project_id,
            session_id=command.session_id,
            tenant_id=command.tenant_id,
            created_by_client=command.actor_client,
            created_by=command.actor_id,
            updated_by_client=command.actor_client,
            updated_by=command.actor_id,
            metadata=command.metadata,
            steps=[
                ExecutionStep(
                    sequence=step.sequence,
                    code=step.code,
                    source_type=step.source_type,
                    source_path=step.source_path,
                    source_sha256=step.source_sha256,
                    step_timeout_seconds=step.step_timeout_seconds,
                    code_hash=code_hash(step.code),
                    skill_name=step.skill_name,
                    tool_name=step.tool_name,
                    input_parameters=step.input_parameters,
                    operation_id=operation.id,
                    created_by_client=command.actor_client,
                    created_by=command.actor_id,
                    updated_by_client=command.actor_client,
                    updated_by=command.actor_id,
                )
                for step in command.steps
            ],
            active_operation_id=operation.id,
        )
        operation.execution_id = execution.id
        # Shared-storage writes hold no pooled connection.
        await self._support.snapshot_sources(
            execution.steps, execution.id, operation.id
        )
        try:
            async with self._support.uow_factory() as uow:
                await uow.executions.add(execution)
                await uow.executions.add_operation(operation)
                await uow.commit()
        except PersistenceConflictError:
            # A concurrent request committed the same key after the lookup.
            # This Execution was rolled back for certain: its snapshots
            # belong to nothing. Any other failure may have committed, so
            # its snapshots stay.
            await self._discard_sources(execution)
            async with self._support.uow_factory() as uow:
                existing = await self._existing(
                    uow, command, request_fingerprint
                )
            if existing is None:
                raise
            return existing
        return ExecutionCommandResult(
            execution=execution,
            operation_id=operation.id,
        )

    async def _discard_sources(self, execution: Execution) -> None:
        try:
            await self._support.discard_execution_sources(execution)
        except Exception:
            # Cleanup must not hide the conflict it follows.
            logger.exception(
                "Failed to discard uncommitted Execution sources "
                "execution_id=%s",
                execution.id,
            )

    @staticmethod
    async def _existing(
        uow: UnitOfWork,
        command: SubmitExecutionCommand,
        request_fingerprint: str,
    ) -> ExecutionCommandResult | None:
        """The Execution this idempotency key already created, if any."""
        existing = await uow.executions.get_by_submit_key(
            command.tenant_id, command.idempotency_key
        )
        if existing is None:
            return None
        ensure_same_fingerprint(existing, request_fingerprint)
        operation_id = await uow.executions.get_operation_id_by_key(
            existing.id, command.idempotency_key
        )
        return ExecutionCommandResult(
            execution=existing,
            operation_id=required_operation_id(operation_id),
        )

    def _validate_tenant(self, tenant_id: str) -> None:
        if not is_valid_tenant_id(tenant_id):
            raise InvalidExecutionSpecError.at(
                ("header", "X-Tenant-Id"),
                "tenant_id must match ^[a-z][a-z0-9-]{1,62}[a-z0-9]$.",
                "invalid_tenant",
                actual=tenant_id,
            )
        if tenant_id in RESERVED_TENANT_IDS:
            raise InvalidExecutionSpecError.at(
                ("header", "X-Tenant-Id"),
                f"tenant_id '{tenant_id}' is reserved.",
                "reserved_tenant",
                actual=tenant_id,
            )

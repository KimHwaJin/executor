"""Contracts for purging finished Executions."""

from datetime import datetime
from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from executor_service.application.execution_purge import PurgeCommand
from executor_service.domain.enums import ExecutionStatus, PurgeScope
from executor_service.domain.tenants import TENANT_ID_PATTERN
from executor_service.interfaces.contracts.common import ContractModel

TerminalStatus = Literal[
    ExecutionStatus.SUCCEEDED,
    ExecutionStatus.FAILED,
    ExecutionStatus.CANCELLED,
]


class ExecutionPurgeRequest(ContractModel):
    scope: PurgeScope = Field(
        description=(
            "RECORDS removes Steps, events, diagnostics and stored Step "
            "results; the Execution and its Artifacts stay listed. "
            "ARTIFACTS removes Artifact files and marks them DELETED. "
            "ALL removes the Execution, its workspace and every record."
        )
    )
    dry_run: bool = Field(
        default=False,
        description="Count what the purge would take without removing it.",
    )
    limit: int = Field(
        default=100,
        ge=1,
        le=500,
        description=(
            "Executions purged by this call, oldest first. Call again "
            "while `remaining` is above zero."
        ),
    )
    tenant_id: str | None = Field(default=None, pattern=TENANT_ID_PATTERN)
    user_id: str | None = Field(default=None, min_length=1, max_length=255)
    project_id: str | None = Field(default=None, min_length=1, max_length=255)
    session_id: str | None = Field(default=None, min_length=1, max_length=255)
    execution_id: UUID | None = None
    finished_before: AwareDatetime | None = None
    finished_after: AwareDatetime | None = None
    statuses: list[TerminalStatus] = Field(
        default_factory=list,
        description="Empty selects every finished status.",
    )

    @model_validator(mode="after")
    def names_executions(self) -> Self:
        if all(
            value is None
            for value in (
                self.tenant_id,
                self.user_id,
                self.project_id,
                self.session_id,
                self.execution_id,
                self.finished_before,
            )
        ):
            raise ValueError(
                "A purge needs tenant_id, user_id, project_id, session_id, "
                "execution_id or finished_before."
            )
        return self

    def to_command(self) -> PurgeCommand:
        return PurgeCommand(
            scope=self.scope,
            dry_run=self.dry_run,
            limit=self.limit,
            tenant_id=self.tenant_id,
            # Owners are stored lowercased, as X-User-Id is.
            user_id=None if self.user_id is None else self.user_id.lower(),
            project_id=self.project_id,
            session_id=self.session_id,
            execution_id=self.execution_id,
            finished_before=self.finished_before,
            finished_after=self.finished_after,
            statuses=tuple(self.statuses),
        )


class ExecutionPurgeResponse(ContractModel):
    scope: PurgeScope
    dry_run: bool
    matched: int = Field(
        description=(
            "Finished Executions the filters select that still hold what "
            "the scope removes."
        )
    )
    eligible: int = Field(
        description="Matched Executions a purge may take now."
    )
    purged: int
    remaining: int = Field(
        description="Eligible Executions left for another call."
    )
    skipped: dict[str, int] = Field(
        description=(
            "Matched Executions held back, by reason: "
            "`runtime_session_held` (a kernel is kept or awaits cleanup), "
            "`events_unpublished` (the Outbox has not published their "
            "events), `storage_unavailable` (no Runtime Target deleted the "
            "files; nothing of these was removed)."
        )
    )
    purged_at: datetime

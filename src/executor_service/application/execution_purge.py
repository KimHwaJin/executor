"""Operator-requested removal of finished Executions' data."""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from executor_service.domain.enums import ExecutionStatus, PurgeScope


@dataclass(frozen=True, slots=True)
class PurgeCommand:
    scope: PurgeScope
    dry_run: bool
    limit: int
    tenant_id: str | None = None
    user_id: str | None = None
    project_id: str | None = None
    session_id: str | None = None
    execution_id: UUID | None = None
    finished_before: datetime | None = None
    finished_after: datetime | None = None
    statuses: tuple[ExecutionStatus, ...] = ()


@dataclass(frozen=True, slots=True)
class PurgeResultView:
    scope: PurgeScope
    dry_run: bool
    # Finished Executions the filters select that still hold what the
    # scope removes.
    matched: int
    # Of those, the ones a purge may take now.
    eligible: int
    purged: int
    # Eligible Executions left for another call.
    remaining: int
    # Matched Executions held back, by reason.
    skipped: dict[str, int]

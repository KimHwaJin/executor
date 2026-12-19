"""Traced Runtime Driver calls."""

import logging
from collections.abc import Awaitable
from uuid import UUID

from executor_service.infrastructure.execution_worker.timings import phase
from executor_service.infrastructure.runtime_diagnostics import (
    log_runtime_failure,
)

logger = logging.getLogger(__name__)


async def run_runtime_operation[T](
    name: str,
    operation: Awaitable[T],
    *,
    execution_id: UUID,
    target_id: UUID,
    sequence: int | None = None,
) -> T:
    try:
        with phase(name.removeprefix("executor.runtime.").replace(".", "_")):
            return await operation
    except Exception as exc:
        log_runtime_failure(
            logger,
            exc,
            phase=name,
            execution_id=execution_id,
            target_id=target_id,
            sequence=sequence,
        )
        raise

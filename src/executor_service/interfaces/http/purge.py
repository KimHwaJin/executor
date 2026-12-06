"""REST administration facade for purging finished Executions."""

from fastapi import APIRouter, Depends

from executor_service.container import ApplicationContainer
from executor_service.domain.models import utc_now
from executor_service.interfaces.contracts import (
    ExecutionPurgeRequest,
    ExecutionPurgeResponse,
)
from executor_service.interfaces.http.identity import documented_admin_key
from executor_service.interfaces.http.schemas import ErrorResponse


def build_purge_router(container: ApplicationContainer) -> APIRouter:
    # Below /api/v1/maintenance, which the middleware keeps to admin keys.
    router = APIRouter(
        prefix="/api/v1/maintenance",
        tags=["maintenance"],
        dependencies=[Depends(documented_admin_key)],
    )

    @router.post(
        "/execution-purges",
        response_model=ExecutionPurgeResponse,
        responses={
            422: {"model": ErrorResponse, "description": "Invalid request"}
        },
        summary="Purge finished Executions selected by filters",
        description=(
            "Removes data of SUCCEEDED, FAILED and CANCELLED Executions; "
            "nothing is purged unless this is called. Filters combine, and "
            "at least one of tenant_id, user_id, project_id, session_id, "
            "execution_id or finished_before is required. Send `dry_run` "
            "first to see the counts. Scopes ARTIFACTS and ALL delete files "
            "through a Runtime Target and need a Jupyter image whose "
            "extension supports deletion."
        ),
    )
    async def purge_executions(
        request: ExecutionPurgeRequest,
    ) -> ExecutionPurgeResponse:
        result = await container.execution_purger.purge(request.to_command())
        return ExecutionPurgeResponse(
            scope=result.scope,
            dry_run=result.dry_run,
            matched=result.matched,
            eligible=result.eligible,
            purged=result.purged,
            remaining=result.remaining,
            skipped=result.skipped,
            purged_at=utc_now(),
        )

    return router

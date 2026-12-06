"""Execution Artifact metadata and content routes."""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Header, Query, Response, status
from fastapi.responses import StreamingResponse

from executor_service.container import ApplicationContainer
from executor_service.domain.enums import ArtifactStatus
from executor_service.domain.errors import ForbiddenError
from executor_service.interfaces.auth import require_tenant
from executor_service.interfaces.contracts import (
    ExecutionArtifactMaterializeRequest,
    ExecutionArtifactPageResponse,
    ExecutionArtifactResponse,
)
from executor_service.interfaces.http.executions.common import (
    DOMAIN_ERROR_RESPONSES,
    ArtifactLimit,
    CurrentCaller,
    Cursor,
    ScopeFilter,
    UserFilter,
    execution_router,
)
from executor_service.interfaces.http.executions.file_response import (
    ArtifactStreamingResponse,
)


def build_artifact_router(container: ApplicationContainer) -> APIRouter:
    router = execution_router()
    execution_queries = container.execution_queries

    @router.get(
        "/executions/{execution_id}/artifacts",
        response_model=ExecutionArtifactPageResponse,
        responses=DOMAIN_ERROR_RESPONSES,
        summary="List execution Artifacts",
    )
    async def list_execution_artifacts(
        execution_id: UUID,
        cursor: Cursor = None,
        limit: ArtifactLimit = 100,
    ) -> ExecutionArtifactPageResponse:
        page = await execution_queries.artifacts(
            execution_id, cursor=cursor, limit=limit
        )
        return ExecutionArtifactPageResponse.from_page(page)

    @router.get(
        "/artifacts",
        response_model=ExecutionArtifactPageResponse,
        responses=DOMAIN_ERROR_RESPONSES,
        summary="List Artifacts across Executions, newest first",
    )
    async def list_artifacts(
        caller: CurrentCaller,
        user_id: UserFilter = None,
        project_id: ScopeFilter = None,
        session_id: ScopeFilter = None,
        execution_id: UUID | None = None,
        artifact_status: Annotated[
            ArtifactStatus | None, Query(alias="status")
        ] = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        cursor: Cursor = None,
        limit: ArtifactLimit = 100,
    ) -> ExecutionArtifactPageResponse:
        # Same owner rule as the Execution list: X-User-Id limits a caller
        # to its own Artifacts, and a system caller may filter by owner.
        owner = caller.user_id
        if user_id is not None:
            if owner is not None and user_id.lower() != owner:
                raise ForbiddenError(
                    "user_id must match X-User-Id when both are sent."
                )
            owner = user_id.lower()
        page = await execution_queries.search_artifacts(
            tenant_id=require_tenant(caller),
            user_id=owner,
            project_id=project_id,
            session_id=session_id,
            execution_id=execution_id,
            status=artifact_status,
            created_after=created_after,
            created_before=created_before,
            cursor=cursor,
            limit=limit,
        )
        return ExecutionArtifactPageResponse.from_page(page)

    @router.post(
        "/executions/{execution_id}/artifacts",
        response_model=ExecutionArtifactResponse,
        status_code=status.HTTP_201_CREATED,
        responses=DOMAIN_ERROR_RESPONSES,
        summary="Materialize Agent-authored text as a Runtime-owned Artifact",
    )
    async def materialize_execution_artifact(
        execution_id: UUID,
        request: ExecutionArtifactMaterializeRequest,
        response: Response,
        caller: CurrentCaller,
    ) -> ExecutionArtifactResponse:
        artifact_id = await container.materialized_artifacts.materialize(
            request.to_command(execution_id, caller)
        )
        response.headers["Location"] = f"/api/v1/artifacts/{artifact_id}"
        view = await execution_queries.artifact(artifact_id)
        return ExecutionArtifactResponse.from_view(view)

    @router.get(
        "/artifacts/{artifact_id}",
        response_model=ExecutionArtifactResponse,
        responses=DOMAIN_ERROR_RESPONSES,
        summary="Get one execution Artifact and lineage references",
    )
    async def get_execution_artifact(
        artifact_id: UUID,
    ) -> ExecutionArtifactResponse:
        view = await execution_queries.artifact(artifact_id)
        return ExecutionArtifactResponse.from_view(view)

    @router.get(
        "/artifacts/{artifact_id}/content",
        responses={
            **DOMAIN_ERROR_RESPONSES,
            206: {"description": "Requested Artifact byte range"},
            416: {"description": "Artifact byte range is not satisfiable"},
        },
        summary="Stream registered Artifact content",
    )
    async def download_execution_artifact(
        artifact_id: UUID,
        range_header: Annotated[str | None, Header(alias="Range")] = None,
    ) -> StreamingResponse:
        return await ArtifactStreamingResponse.open(
            container.artifact_content.open(artifact_id, range_header)
        )

    return router

"""FastAPI host for MCP Streamable HTTP and operational endpoints."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from mcp.server.transport_security import TransportSecuritySettings
from sqlalchemy.exc import (
    DBAPIError,
    DisconnectionError,
    OperationalError,
    SQLAlchemyError,
)
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.routing import Route

from executor_service.container import ApplicationContainer
from executor_service.domain.errors import (
    ArtifactRangeNotSatisfiableError,
    DomainError,
    ErrorCode,
)
from executor_service.interfaces.auth import CallerAuthenticationMiddleware
from executor_service.interfaces.error_body import (
    domain_error_content,
    error_content,
)
from executor_service.interfaces.http.body_limit import (
    RequestBodyLimitMiddleware,
)
from executor_service.interfaces.http.event_streams import (
    build_event_stream_router,
)
from executor_service.interfaces.http.executions import build_execution_router
from executor_service.interfaces.http.maintenance import (
    build_maintenance_router,
)
from executor_service.interfaces.http.purge import build_purge_router
from executor_service.interfaces.http.request_error_logging import (
    ExecutionRequestErrorLoggingMiddleware,
)
from executor_service.interfaces.http.runtime_targets import (
    build_runtime_target_router,
)
from executor_service.interfaces.mcp.server import build_mcp_server


def create_app(
    container: ApplicationContainer,
    *,
    openapi_tags: list[dict[str, Any]] | None = None,
) -> FastAPI:
    mcp_server = (
        build_mcp_server(
            container.execution_service,
            container.execution_queries,
            runtime_manager=container.runtime_registry,
            execution_spec_resolver=container.execution_spec_resolver,
            notebook_queries=container.notebook_queries,
            execution_results=container.execution_results,
            materialized_artifacts=container.materialized_artifacts,
            runtime_kernels=container.runtime_kernels,
        )
        if container.settings.mcp_enabled
        else None
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            await container.start()
            if mcp_server is None:
                yield
            else:
                # A mounted ASGI sub-application does not run its own lifespan.
                async with mcp_server.session_manager.run():
                    yield
        finally:
            await container.stop()

    docs_enabled = container.settings.docs_enabled
    app = FastAPI(
        title="Executor Service",
        version="0.1.0",
        description=(
            "Asynchronous Runtime execution REST facade. MCP Streamable HTTP is available "
            "at /mcp when MCP_ENABLED is true."
        ),
        # None removes the route, so a disabled page answers 404.
        docs_url="/docs" if docs_enabled else None,
        redoc_url="/redoc" if docs_enabled else None,
        openapi_url="/openapi" if docs_enabled else None,
        openapi_tags=openapi_tags,
        lifespan=lifespan,
    )
    app.state.container = container
    app.add_middleware(
        ExecutionRequestErrorLoggingMiddleware,
        enabled=container.settings.rest_error_body_logging_enabled,
        max_body_bytes=container.settings.rest_error_body_log_max_bytes,
    )
    app.add_middleware(
        CallerAuthenticationMiddleware, settings=container.settings
    )
    # Added last so it wraps everything, the MCP mount and the caller
    # check included: an oversized body is refused before it is read.
    app.add_middleware(
        RequestBodyLimitMiddleware,
        max_bytes=container.settings.request_body_max_bytes,
    )

    @app.exception_handler(RequestValidationError)
    async def request_validation_error_handler(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        details = [
            {
                "location": list(error["loc"]),
                "message": error["msg"],
                "type": error["type"],
                # The limit or pattern behind the error, e.g. max_length.
                **(
                    {"context": _json_context(error["ctx"])}
                    if error.get("ctx")
                    else {}
                ),
            }
            for error in exc.errors()
        ]
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={
                "error": {
                    "code": ErrorCode.REQUEST_VALIDATION_ERROR,
                    "message": "Request validation failed.",
                    "details": details,
                }
            },
        )

    @app.exception_handler(DomainError)
    async def domain_error_handler(
        _request: Request, exc: DomainError
    ) -> JSONResponse:
        if isinstance(exc, ArtifactRangeNotSatisfiableError):
            return JSONResponse(
                status_code=exc.http_status,
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes */{exc.size_bytes}",
                },
                content=error_content(exc.code, str(exc)),
            )
        return JSONResponse(
            status_code=exc.http_status,
            content=domain_error_content(exc),
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(
        _request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        # Unknown paths and methods answer in the same error shape as
        # every other response, not Starlette's {"detail": ...}.
        code = {
            status.HTTP_404_NOT_FOUND: ErrorCode.NOT_FOUND,
            status.HTTP_405_METHOD_NOT_ALLOWED: ErrorCode.METHOD_NOT_ALLOWED,
        }.get(exc.status_code, ErrorCode.INTERNAL_ERROR)
        return JSONResponse(
            status_code=exc.status_code,
            headers=exc.headers,
            content=error_content(code, str(exc.detail)),
        )

    @app.exception_handler(SQLAlchemyError)
    async def database_error_handler(
        _request: Request, exc: SQLAlchemyError
    ) -> JSONResponse:
        logging.getLogger(__name__).exception(
            "Database request error", exc_info=exc
        )
        # A lost connection can succeed on retry; other DB errors cannot.
        if isinstance(
            exc, (OperationalError, DisconnectionError, PoolTimeoutError)
        ) or (isinstance(exc, DBAPIError) and exc.connection_invalidated):
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content=error_content(
                    ErrorCode.DATABASE_UNAVAILABLE,
                    "Database unavailable; retry later.",
                ),
            )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=error_content(
                ErrorCode.INTERNAL_ERROR, "An internal error occurred."
            ),
        )

    @app.exception_handler(Exception)
    async def unexpected_error_handler(
        _request: Request, exc: Exception
    ) -> JSONResponse:
        logging.getLogger(__name__).exception(
            "Unhandled request error", exc_info=exc
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=error_content(
                ErrorCode.INTERNAL_ERROR, "An internal error occurred."
            ),
        )

    @app.get("/healthz", include_in_schema=False)
    async def healthz(response: Response) -> dict[str, str]:
        if not container.execution_worker.background_loops_alive:
            # Kubernetes restarts the Pod; its Executions are handed over.
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
            return {"status": "worker_stopped"}
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    async def readyz(response: Response) -> dict[str, object]:
        checks = await container.readiness()
        ready = all(checks.values())
        if not ready:
            response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {
            "status": "ready" if ready else "not_ready",
            "checks": checks,
        }

    @app.get("/workerz", include_in_schema=False)
    async def workerz() -> dict[str, object]:
        worker = container.execution_worker
        return {
            "worker_id": worker.worker_id,
            "state": worker.lifecycle_state,
            "accepting_new_executions": worker.accepting_work,
            "active_execution_count": worker.active_job_count,
            "max_active_execution_count": worker.max_active_job_count,
            # Reported for operators; event publication retries on its own.
            "redis_reachable": await container.redis_reachable(),
            "startup_reconciliation": {
                "completed_at": (
                    worker.startup_reconciliation_completed_at.isoformat()
                    if worker.startup_reconciliation_completed_at is not None
                    else None
                ),
                "recovered_execution_count": (
                    worker.startup_recovered_execution_count
                ),
                "runtime_cleanup_target_count": (
                    worker.startup_cleanup_target_count
                ),
            },
        }

    app.include_router(build_execution_router(container))
    app.include_router(build_runtime_target_router(container))
    app.include_router(build_maintenance_router(container))
    app.include_router(build_event_stream_router(container))
    app.include_router(build_purge_router(container))

    if mcp_server is not None:
        transport_security = TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(container.settings.mcp_allowed_hosts),
            allowed_origins=list(container.settings.mcp_allowed_origins),
        )
        # A route, not a mount: a "/mcp" mount answers POST /mcp with a 307
        # to "/mcp/", and a root mount would answer every unknown path with
        # the MCP app's plain-text 404 instead of the shared error shape.
        app.router.routes.append(
            Route(
                "/mcp",
                mcp_server.streamable_http_app(
                    streamable_http_path="/mcp",
                    json_response=True,
                    stateless_http=True,
                    transport_security=transport_security,
                ),
            )
        )
    return app


def _json_context(ctx: dict[str, Any]) -> dict[str, Any]:
    """Pydantic's ctx can hold exceptions or patterns; keep JSON scalars."""
    return {
        key: value
        if isinstance(value, str | int | float | bool) or value is None
        else str(value)
        for key, value in ctx.items()
    }

import asyncio

import httpx

from executor_service.container import ApplicationContainer
from executor_service.infrastructure.execution_worker.worker import (
    STARTUP_CLEANUP_TASK_NAME,
)
from executor_service.interfaces.http.app import create_app
from executor_service.settings import Settings
from tests.auth_keys import TEST_AUTH_CLIENTS, TEST_HEADERS


async def test_health_endpoint() -> None:
    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        redis_url="redis://localhost:6399/15",
        auth_clients=TEST_AUTH_CLIENTS,
    )
    container = ApplicationContainer(settings)
    app = create_app(container)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", headers=TEST_HEADERS
    ) as client:
        health = await client.get("/healthz")
        worker = await client.get("/workerz")
        removed_metrics = await client.get("/metrics")

    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert worker.status_code == 200
    assert worker.json() == {
        "worker_id": container.execution_worker.worker_id,
        "state": "STOPPED",
        "accepting_new_executions": False,
        "active_execution_count": 0,
        "max_active_execution_count": (settings.execution_worker_max_active),
        "redis_reachable": False,
        "startup_reconciliation": {
            "completed_at": None,
            "recovered_execution_count": 0,
            "runtime_cleanup_target_count": 0,
        },
    }
    assert removed_metrics.status_code == 404
    await container.redis.aclose()
    await container.engine.dispose()


async def _finished_task(name: str) -> asyncio.Task[None]:
    async def done() -> None:
        return None

    task = asyncio.create_task(done(), name=name)
    await task
    return task


async def test_healthz_fails_when_a_worker_loop_ended_by_itself() -> None:
    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        redis_url="redis://localhost:6399/15",
        auth_clients=TEST_AUTH_CLIENTS,
    )
    container = ApplicationContainer(settings)
    worker = container.execution_worker
    app = create_app(container)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as client:
        # Running Worker whose one-shot startup cleanup finished: healthy.
        worker._stopped = False
        worker._maintenance_loops = [
            await _finished_task(STARTUP_CLEANUP_TASK_NAME)
        ]
        assert (await client.get("/healthz")).status_code == 200

        worker._admission_loops = [
            await _finished_task("execution-reconciler")
        ]
        dead = await client.get("/healthz")
        assert dead.status_code == 503
        assert dead.json() == {"status": "worker_stopped"}

        # Loops end on purpose while draining; the Pod must not be restarted.
        worker._draining = True
        assert (await client.get("/healthz")).status_code == 200

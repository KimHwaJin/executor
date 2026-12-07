"""Purging finished Executions by filter, and listing Artifacts across them."""

import hashlib
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select, update

from executor_service.container import ApplicationContainer
from executor_service.domain.enums import (
    ArtifactStatus,
    ArtifactStorageType,
    ArtifactType,
    ExecutionStatus,
    OutboxStatus,
    RetryStrategy,
    RuntimePool,
    RuntimeSessionCleanupStatus,
)
from executor_service.domain.models import utc_now
from executor_service.domain.runtime import RuntimeDriverError
from executor_service.infrastructure.db.base import Base
from executor_service.infrastructure.db.models import (
    ExecutionArtifactORM,
    ExecutionAttemptORM,
    ExecutionEventORM,
    ExecutionOperationORM,
    ExecutionORM,
    ExecutionStepORM,
    OutboxEventORM,
)
from executor_service.infrastructure.event_retention import (
    event_stream_tenant_ids,
)
from executor_service.infrastructure.result_storage.paths import (
    RESULT_DIRECTORY,
)
from executor_service.infrastructure.runtime_storage import (
    StoragePoolUnavailableError,
)
from executor_service.interfaces.http.app import create_app
from executor_service.settings import AuthClient, Settings
from tests.auth_keys import TEST_CLIENT, TEST_HEADERS

PURGE_URL = "/api/v1/maintenance/execution-purges"
TENANT = "test-tenant"
OTHER_TENANT_KEY = "other-tenant-key"


def _headers(user: str = "purge-user", tenant: str = TENANT) -> dict[str, str]:
    return {
        **TEST_HEADERS,
        "X-Tenant-Id": tenant,
        "X-User-Id": user,
        "X-Project-Id": "purge-project",
        "X-Session-Id": "purge-session",
    }


class RecordingStorage:
    """Stands in for the Runtime Targets that delete from shared storage."""

    def __init__(self) -> None:
        self.files: list[str] = []
        self.workspaces: list[str] = []
        self.fail = False

    async def delete(
        self,
        _runtime_type: Any,
        _preferred_target_id: Any,
        _runtime_pool: Any,
        *,
        files: list[str] | None = None,
        workspace: str | None = None,
    ) -> None:
        if self.fail:
            raise RuntimeDriverError("No Runtime Target deleted the files.")
        self.files.extend(files or [])
        if workspace is not None:
            self.workspaces.append(workspace)


Fixture = tuple[httpx.AsyncClient, ApplicationContainer, RecordingStorage]


@pytest_asyncio.fixture
async def purge_client(tmp_path: Path) -> AsyncIterator[Fixture]:
    plain = AuthClient(
        name="plain",
        key_sha256=(hashlib.sha256(OTHER_TENANT_KEY.encode()).hexdigest(),),
        tenant=TENANT,
    )
    settings = Settings(
        _env_file=None,
        database_url="sqlite+aiosqlite:///:memory:",
        redis_url="redis://localhost:6399/15",
        runtime_enabled=False,
        storage_root=tmp_path / "shared",
        auth_clients=(TEST_CLIENT, plain),
    )
    container = ApplicationContainer(settings)
    async with container.engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    storage = RecordingStorage()
    cast(Any, container.execution_purger)._runtime_storage = storage
    transport = httpx.ASGITransport(app=create_app(container))
    async with httpx.AsyncClient(
        transport=transport, base_url="http://testserver", headers=_headers()
    ) as client:
        yield client, container, storage
    await container.redis.aclose()
    await container.engine.dispose()


def _payload() -> dict[str, Any]:
    return {
        "idempotency_key": f"purge-{uuid4()}",
        "lifecycle": {"operation_mode": "SINGLE"},
        "trigger": {"type": "INTERACTIVE"},
        "runtime": {"type": "JUPYTER", "profile": "default"},
        "operation": {
            "spec": {
                "schema_version": "1.0",
                "steps": [
                    {
                        "sequence": 0,
                        "payload": {
                            "type": "PYTHON_EXECUTE",
                            "source": {"type": "INLINE", "content": "1"},
                        },
                    }
                ],
            }
        },
    }


async def _finished(
    client: httpx.AsyncClient,
    container: ApplicationContainer,
    *,
    user: str = "purge-user",
    tenant: str = TENANT,
    days_ago: int = 10,
    status: ExecutionStatus = ExecutionStatus.SUCCEEDED,
    published: bool = True,
    artifacts: int = 1,
) -> UUID:
    """A finished Execution with a workspace, result files and Artifacts."""

    submitted = await client.post(
        "/api/v1/executions", json=_payload(), headers=_headers(user, tenant)
    )
    assert submitted.status_code == 202, submitted.text
    execution_id = UUID(submitted.json()["execution_id"])
    workspace = (
        f"tenants/{tenant}/users/{user}/projects/purge-project/sessions/"
        f"purge-session/executions/{execution_id}"
    )
    async with container.session_factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == execution_id)
            .values(
                status=status,
                finished_at=utc_now() - timedelta(days=days_ago),
                workspace_path=workspace,
                retry_strategy=RetryStrategy.FROM_START,
            )
        )
        now = utc_now()
        event_id = uuid4()
        session.add(
            ExecutionEventORM(
                id=event_id,
                execution_id=execution_id,
                event_sequence=1,
                event_type="execution.succeeded",
                schema_version="1.0",
                payload={},
                created_at=now,
                updated_at=now,
            )
        )
        await session.flush()
        session.add(
            OutboxEventORM(
                aggregate_type="Execution",
                aggregate_id=execution_id,
                event_type="execution.succeeded",
                event_sequence=1,
                execution_event_id=event_id,
                status=(
                    OutboxStatus.PUBLISHED
                    if published
                    else OutboxStatus.PENDING
                ),
                attempt_count=0,
                available_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        step_id = await session.scalar(
            select(ExecutionStepORM.id).where(
                ExecutionStepORM.execution_id == execution_id
            )
        )
        for index in range(artifacts):
            session.add(
                ExecutionArtifactORM(
                    execution_id=execution_id,
                    execution_step_id=step_id,
                    artifact_type=ArtifactType.REPORT,
                    storage_type=ArtifactStorageType.PV,
                    status=ArtifactStatus.AVAILABLE,
                    name=f"report-{index}.md",
                    uri=f"pv://{workspace}/reports/report-{index}.md",
                    relative_path=f"{workspace}/reports/report-{index}.md",
                    identity_hash=uuid4().hex,
                )
            )
    results = (
        container.settings.storage_root.resolve()
        / RESULT_DIRECTORY
        / str(execution_id)
    )
    results.mkdir(parents=True, exist_ok=True)
    (results / "step.json").write_text("{}")
    return execution_id


async def _count(
    container: ApplicationContainer, table: Any, execution_id: UUID
) -> int:
    async with container.session_factory() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(table)
                .where(table.execution_id == execution_id)
            )
            or 0
        )


def _results(container: ApplicationContainer, execution_id: UUID) -> Path:
    return (
        container.settings.storage_root.resolve()
        / RESULT_DIRECTORY
        / str(execution_id)
    )


async def test_records_scope_keeps_the_execution_and_its_artifacts(
    purge_client: Fixture,
) -> None:
    client, container, storage = purge_client
    execution_id = await _finished(client, container)

    response = await client.post(
        PURGE_URL, json={"scope": "RECORDS", "execution_id": str(execution_id)}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["matched"], body["purged"], body["remaining"]) == (1, 1, 0)
    assert await _count(container, ExecutionStepORM, execution_id) == 0
    assert await _count(container, ExecutionEventORM, execution_id) == 0
    async with container.session_factory() as session:
        assert await session.scalar(select(OutboxEventORM.id)) is None
    assert await _count(container, ExecutionOperationORM, execution_id) == 1
    assert not _results(container, execution_id).exists()
    assert storage.files == [] and storage.workspaces == []

    detail = await client.get(f"/api/v1/executions/{execution_id}")
    assert detail.status_code == 200
    assert detail.json()["records_purged_at"] is not None
    assert detail.json()["state"]["status"] == "SUCCEEDED"
    artifacts = await client.get(
        f"/api/v1/executions/{execution_id}/artifacts"
    )
    assert [item["status"] for item in artifacts.json()["items"]] == [
        "AVAILABLE"
    ]
    assert (
        artifacts.json()["items"][0]["produced_by"]["execution_step_id"]
        is None
    )
    for path in ("steps", "events", "attempts", "result"):
        read = await client.get(f"/api/v1/executions/{execution_id}/{path}")
        assert read.status_code == 200, (path, read.text)
    retry = await client.post(
        f"/api/v1/executions/{execution_id}/retry",
        json={"idempotency_key": "after-purge"},
    )
    assert retry.status_code == 409

    again = await client.post(
        PURGE_URL, json={"scope": "RECORDS", "execution_id": str(execution_id)}
    )
    assert again.json()["matched"] == 0


async def test_artifacts_scope_deletes_files_and_marks_rows(
    purge_client: Fixture,
) -> None:
    client, container, storage = purge_client
    execution_id = await _finished(client, container, artifacts=2)

    response = await client.post(
        PURGE_URL, json={"scope": "ARTIFACTS", "user_id": "Purge-User"}
    )

    assert response.json()["purged"] == 1
    assert len(storage.files) == 2
    assert all(
        f"/executions/{execution_id}/" in path for path in storage.files
    )
    assert await _count(container, ExecutionStepORM, execution_id) == 1
    assert _results(container, execution_id).exists()
    listed = await client.get("/api/v1/artifacts?status=DELETED")
    assert len(listed.json()["items"]) == 2
    again = await client.post(
        PURGE_URL, json={"scope": "ARTIFACTS", "user_id": "purge-user"}
    )
    assert again.json()["matched"] == 0


async def test_all_scope_removes_the_execution_and_its_workspace(
    purge_client: Fixture,
) -> None:
    client, container, storage = purge_client
    execution_id = await _finished(client, container)

    response = await client.post(
        PURGE_URL, json={"scope": "ALL", "tenant_id": TENANT}
    )

    assert response.json()["purged"] == 1
    assert storage.workspaces == [
        f"tenants/{TENANT}/users/purge-user/projects/purge-project/sessions/"
        f"purge-session/executions/{execution_id}"
    ]
    assert not _results(container, execution_id).exists()
    for table in (
        ExecutionStepORM,
        ExecutionEventORM,
        ExecutionAttemptORM,
        ExecutionOperationORM,
        ExecutionArtifactORM,
    ):
        assert await _count(container, table, execution_id) == 0
    missing = await client.get(f"/api/v1/executions/{execution_id}")
    assert missing.status_code == 404
    assert await event_stream_tenant_ids(container.session_factory) == [TENANT]


async def test_dry_run_counts_without_removing(purge_client: Fixture) -> None:
    client, container, storage = purge_client
    execution_id = await _finished(client, container)

    response = await client.post(
        PURGE_URL,
        json={"scope": "ALL", "tenant_id": TENANT, "dry_run": True},
    )

    body = response.json()
    assert (body["matched"], body["eligible"], body["purged"]) == (1, 1, 0)
    assert body["remaining"] == 1
    assert storage.workspaces == []
    assert await _count(container, ExecutionStepORM, execution_id) == 1


async def test_filters_combine_and_only_finished_executions_match(
    purge_client: Fixture,
) -> None:
    client, container, _ = purge_client
    old = await _finished(client, container, days_ago=40)
    recent = await _finished(client, container, days_ago=2)
    other_user = await _finished(client, container, user="other", days_ago=40)
    failed = await _finished(
        client, container, days_ago=40, status=ExecutionStatus.FAILED
    )
    running = await _finished(
        client, container, days_ago=40, status=ExecutionStatus.RUNNING
    )
    cutoff = (utc_now() - timedelta(days=30)).isoformat()

    response = await client.post(
        PURGE_URL,
        json={
            "scope": "ALL",
            "user_id": "purge-user",
            "finished_before": cutoff,
            "statuses": ["SUCCEEDED"],
        },
    )

    assert response.json()["purged"] == 1
    async with container.session_factory() as session:
        left = set(await session.scalars(select(ExecutionORM.id)))
    assert left == {recent, other_user, failed, running}
    assert old not in left

    everything = await client.post(
        PURGE_URL, json={"scope": "ALL", "tenant_id": TENANT}
    )
    assert everything.json()["purged"] == 3
    async with container.session_factory() as session:
        assert set(await session.scalars(select(ExecutionORM.id))) == {running}


async def test_limit_takes_the_oldest_and_reports_the_rest(
    purge_client: Fixture,
) -> None:
    client, container, _ = purge_client
    oldest = await _finished(client, container, days_ago=30)
    await _finished(client, container, days_ago=20)
    await _finished(client, container, days_ago=10)

    response = await client.post(
        PURGE_URL, json={"scope": "ALL", "tenant_id": TENANT, "limit": 1}
    )

    body = response.json()
    assert (body["purged"], body["remaining"]) == (1, 2)
    async with container.session_factory() as session:
        assert await session.get(ExecutionORM, oldest) is None


async def test_held_executions_are_skipped_with_a_reason(
    purge_client: Fixture,
) -> None:
    client, container, _ = purge_client
    unpublished = await _finished(client, container, published=False)
    held = await _finished(client, container)
    async with container.session_factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == held)
            .values(
                runtime_session_id="kernel-1",
                runtime_session_cleanup_status=(
                    RuntimeSessionCleanupStatus.PENDING
                ),
            )
        )

    response = await client.post(
        PURGE_URL, json={"scope": "ALL", "tenant_id": TENANT}
    )

    body = response.json()
    assert (body["matched"], body["eligible"], body["purged"]) == (2, 0, 0)
    assert body["skipped"] == {
        "runtime_session_held": 1,
        "events_unpublished": 1,
    }
    async with container.session_factory() as session:
        assert await session.get(ExecutionORM, unpublished) is not None


async def test_storage_failure_removes_nothing(purge_client: Fixture) -> None:
    client, container, storage = purge_client
    execution_id = await _finished(client, container)
    storage.fail = True

    for scope in ("ARTIFACTS", "ALL"):
        response = await client.post(
            PURGE_URL, json={"scope": scope, "tenant_id": TENANT}
        )
        body = response.json()
        assert body["purged"] == 0
        assert body["skipped"] == {"storage_unavailable": 1}

    assert await _count(container, ExecutionStepORM, execution_id) == 1
    assert _results(container, execution_id).exists()
    async with container.session_factory() as session:
        artifact = await session.scalar(select(ExecutionArtifactORM))
        assert artifact is not None
        assert artifact.status == ArtifactStatus.AVAILABLE


async def test_artifact_outside_the_owner_folder_is_not_sent_for_deletion(
    purge_client: Fixture,
) -> None:
    client, container, storage = purge_client
    execution_id = await _finished(client, container)
    async with container.session_factory() as session, session.begin():
        await session.execute(
            update(ExecutionArtifactORM)
            .where(ExecutionArtifactORM.execution_id == execution_id)
            .values(relative_path="tenants/test-tenant/users/victim/a.md")
        )
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id == execution_id)
            .values(workspace_path="tenants/test-tenant/users/victim")
        )

    await client.post(
        PURGE_URL, json={"scope": "ARTIFACTS", "tenant_id": TENANT}
    )
    assert storage.files == []


async def test_purge_needs_a_filter_and_an_admin_key(
    purge_client: Fixture,
) -> None:
    client, _, _ = purge_client

    no_filter = await client.post(PURGE_URL, json={"scope": "ALL"})
    assert no_filter.status_code == 422
    only_after = await client.post(
        PURGE_URL,
        json={"scope": "ALL", "finished_after": utc_now().isoformat()},
    )
    assert only_after.status_code == 422
    unfinished = await client.post(
        PURGE_URL,
        json={"scope": "ALL", "tenant_id": TENANT, "statuses": ["RUNNING"]},
    )
    assert unfinished.status_code == 422
    not_admin = await client.post(
        PURGE_URL,
        json={"scope": "ALL", "tenant_id": TENANT},
        headers={"X-Api-Key": OTHER_TENANT_KEY},
    )
    assert not_admin.status_code == 403


async def test_artifact_list_filters_and_pages_within_the_tenant(
    purge_client: Fixture,
) -> None:
    client, container, _ = purge_client
    mine = await _finished(client, container, artifacts=3)
    theirs = await _finished(client, container, user="other", artifacts=1)
    await _finished(client, container, tenant="tenant-b", artifacts=1)

    own = await client.get("/api/v1/artifacts")
    assert {
        item["produced_by"]["execution_id"] for item in own.json()["items"]
    } == {str(mine)}
    assert len(own.json()["items"]) == 3

    forbidden = await client.get("/api/v1/artifacts?user_id=other")
    assert forbidden.status_code == 403

    system = {**TEST_HEADERS, "X-Tenant-Id": TENANT}
    client.headers.pop("X-User-Id")
    whole = await client.get("/api/v1/artifacts", headers=system)
    assert {
        item["produced_by"]["execution_id"] for item in whole.json()["items"]
    } == {
        str(mine),
        str(theirs),
    }
    by_owner = await client.get("/api/v1/artifacts?user_id=other")
    assert [
        item["produced_by"]["execution_id"]
        for item in by_owner.json()["items"]
    ] == [str(theirs)]
    by_execution = await client.get(f"/api/v1/artifacts?execution_id={mine}")
    assert len(by_execution.json()["items"]) == 3

    first = await client.get("/api/v1/artifacts?limit=3")
    assert len(first.json()["items"]) == 3
    cursor = first.json()["next_cursor"]
    assert cursor is not None
    second = await client.get(f"/api/v1/artifacts?limit=3&cursor={cursor}")
    assert len(second.json()["items"]) == 1
    assert second.json()["next_cursor"] is None
    seen = {
        item["artifact_id"]
        for page in (first, second)
        for item in page.json()["items"]
    }
    assert len(seen) == 4

    future = (utc_now() + timedelta(days=1)).isoformat().replace("+", "%2B")
    none = await client.get(f"/api/v1/artifacts?created_after={future}")
    assert none.json()["items"] == []


@pytest.mark.parametrize("scope", ["ALL", "RECORDS"])
async def test_failed_file_removal_keeps_records_and_progresses_with_limit_one(
    purge_client: Fixture, monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    import shutil

    client, container, _ = purge_client
    oldest = await _finished(client, container, days_ago=20)
    other = await _finished(client, container)
    blocked = _results(container, oldest)
    remove = shutil.rmtree

    def remove_unless_blocked(path):
        if path == blocked:
            raise PermissionError("read-only")
        remove(path)

    command = {"scope": scope, "tenant_id": TENANT, "limit": 1}
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", remove_unless_blocked)
        failed = await client.post(PURGE_URL, json=command)
        assert failed.json()["skipped"] == {"storage_unavailable": 1}
        assert failed.json()["purged"] == 0
        assert await _count(container, ExecutionStepORM, oldest) == 1
        second = await client.post(PURGE_URL, json=command)
        assert second.json()["purged"] == 1
        assert not _results(container, other).exists()
    assert (await client.post(PURGE_URL, json=command)).json()["purged"] == 1


async def test_offline_batch_pool_does_not_block_interactive_purge(
    purge_client: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, container, storage = purge_client
    batch = await _finished(client, container, days_ago=30)
    batch2 = await _finished(client, container, days_ago=29)
    interactive = await _finished(client, container)
    async with container.session_factory() as session, session.begin():
        await session.execute(
            update(ExecutionORM)
            .where(ExecutionORM.id.in_([batch, batch2]))
            .values(runtime_pool=RuntimePool.BATCH)
        )
    calls = []
    delete = storage.delete

    async def delete_in_healthy_pool(kind, target, pool, **kwargs):
        calls.append(pool)
        if pool == RuntimePool.BATCH:
            raise StoragePoolUnavailableError("Batch pool is unavailable.")
        await delete(kind, target, pool, **kwargs)

    monkeypatch.setattr(storage, "delete", delete_in_healthy_pool)
    result = await client.post(
        PURGE_URL, json={"scope": "ALL", "tenant_id": TENANT}
    )
    assert result.json()["purged"] == 1
    assert result.json()["skipped"] == {"storage_unavailable": 2}
    assert calls == [RuntimePool.BATCH, RuntimePool.INTERACTIVE]
    async with container.session_factory() as session:
        assert await session.get(ExecutionORM, batch) is not None
        assert await session.get(ExecutionORM, interactive) is None
    monkeypatch.setattr(storage, "delete", delete)
    recovered = await client.post(
        PURGE_URL, json={"scope": "ALL", "tenant_id": TENANT}
    )
    assert recovered.json()["purged"] == 2


@pytest.mark.parametrize("scope", ["ARTIFACTS", "RECORDS"])
async def test_partial_purge_clears_previous_failure_on_success(
    purge_client: Fixture, scope: str
):
    client, container, storage = purge_client
    execution = await _finished(client, container)
    storage.fail = True
    failed = await client.post(
        PURGE_URL, json={"scope": "ALL", "execution_id": str(execution)}
    )
    assert failed.json()["skipped"] == {"storage_unavailable": 1}
    async with container.session_factory() as session:
        row = await session.get(ExecutionORM, execution)
        assert row is not None and row.purge_retry_at is not None
    storage.fail = False
    succeeded = await client.post(
        PURGE_URL, json={"scope": scope, "execution_id": str(execution)}
    )
    assert succeeded.json()["purged"] == 1
    async with container.session_factory() as session:
        row = await session.get(ExecutionORM, execution)
        assert row is not None and row.purge_retry_at is None


@pytest.mark.parametrize("local_failure", [False, True])
async def test_one_bad_workspace_does_not_skip_its_pool(
    purge_client: Fixture, monkeypatch: pytest.MonkeyPatch, local_failure: bool
) -> None:
    import shutil

    client, container, storage = purge_client
    blocked = await _finished(client, container, days_ago=20)
    other = await _finished(client, container)
    if local_failure:
        remove = shutil.rmtree

        def remove_local(path):
            if path == _results(container, blocked):
                raise PermissionError("read-only directory")
            remove(path)

        monkeypatch.setattr(shutil, "rmtree", remove_local)
    else:
        delete = storage.delete

        async def remove_remote(
            kind, target, pool, *, files=None, workspace=None
        ):
            if workspace and workspace.endswith(str(blocked)):
                raise RuntimeDriverError("invalid workspace")
            await delete(kind, target, pool, files=files, workspace=workspace)

        monkeypatch.setattr(storage, "delete", remove_remote)
    result = await client.post(
        PURGE_URL, json={"scope": "ALL", "tenant_id": TENANT}
    )
    assert result.json()["skipped"] == {"storage_unavailable": 1}
    assert result.json()["purged"] == 1
    async with container.session_factory() as session:
        assert await session.get(ExecutionORM, blocked) is not None
        assert await session.get(ExecutionORM, other) is None

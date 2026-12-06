from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from executor_service.application.runtime_targets import (
    DisableRuntimeTargetCommand,
    SetRuntimeTargetStateCommand,
    UpsertRuntimeTargetCommand,
)
from executor_service.domain.enums import RuntimePool, RuntimeTargetStatus
from executor_service.domain.errors import (
    IdempotencyConflictError,
    RuntimeTargetConfigurationError,
)
from executor_service.infrastructure.db.models import RuntimeTargetORM
from executor_service.infrastructure.db.session import create_session_factory
from executor_service.infrastructure.runtime_registry import (
    RuntimeTargetRegistry,
)
from executor_service.settings import Settings


@pytest.mark.asyncio
async def test_registry_starts_without_a_runtime_target(
    engine: AsyncEngine,
) -> None:
    registry = RuntimeTargetRegistry(
        create_session_factory(engine), Settings()
    )

    page = await registry.list()

    assert page.items == []
    assert page.next_cursor is None


@pytest.mark.asyncio
async def test_registry_encrypts_credentials_and_disables_idempotently(
    engine: AsyncEngine,
) -> None:
    settings = Settings(
        runtime_enabled=False,
        jupyter_request_timeout_seconds=0.1,
        runtime_credential_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    )
    session_factory = create_session_factory(engine)
    registry = RuntimeTargetRegistry(session_factory, settings)
    credential = f"secret-{uuid4()}"
    command = UpsertRuntimeTargetCommand(
        idempotency_key="register-secondary",
        name="secondary",
        connection_config={"endpoint": "http://127.0.0.1:9"},
        credential=credential,
        pool=RuntimePool.INTERACTIVE,
        max_concurrent_executions=3,
    )

    created = await registry.upsert(command)
    repeated = await registry.upsert(command)

    assert repeated.id == created.id
    assert created.status == RuntimeTargetStatus.OFFLINE
    assert created.enabled
    assert created.last_health_error == (
        "RUNTIME_STATUS_UNAVAILABLE: Jupyter REST request failed: "
        "method=GET path=/api/status transport=ConnectError."
    )

    async with session_factory() as session:
        row = await session.scalar(
            select(RuntimeTargetORM).where(RuntimeTargetORM.id == created.id)
        )
        assert row is not None
        assert row.credential_ciphertext is not None
        assert credential not in row.credential_ciphertext
        assert (
            registry.resolve_credential(
                row.credential_ref, row.credential_ciphertext
            )
            == credential
        )

    disabled = await registry.disable(
        DisableRuntimeTargetCommand(
            idempotency_key="disable-secondary", target_id=created.id
        )
    )
    repeated_disable = await registry.disable(
        DisableRuntimeTargetCommand(
            idempotency_key="disable-secondary", target_id=created.id
        )
    )
    assert not disabled.enabled
    assert repeated_disable.id == disabled.id
    assert repeated_disable.status == disabled.status
    assert repeated_disable.enabled == disabled.enabled

    draining = await registry.set_state(
        SetRuntimeTargetStateCommand(
            idempotency_key="drain-secondary",
            target_id=created.id,
            desired_state=RuntimeTargetStatus.DRAINING,
        )
    )
    assert draining.enabled
    assert draining.status == RuntimeTargetStatus.DRAINING
    assert draining.drain_complete
    assert not draining.accepting_new_executions


@pytest.mark.asyncio
async def test_registry_rejects_reused_key_with_different_request(
    engine: AsyncEngine,
) -> None:
    settings = Settings(
        runtime_enabled=False,
        jupyter_request_timeout_seconds=0.1,
        runtime_credential_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    )
    registry = RuntimeTargetRegistry(create_session_factory(engine), settings)
    await registry.upsert(
        UpsertRuntimeTargetCommand(
            idempotency_key="same-key",
            name="target-a",
            connection_config={"endpoint": "http://127.0.0.1:9"},
            credential="secret-a",
            pool=RuntimePool.INTERACTIVE,
        )
    )

    with pytest.raises(IdempotencyConflictError):
        await registry.upsert(
            UpsertRuntimeTargetCommand(
                idempotency_key="same-key",
                name="target-b",
                connection_config={"endpoint": "http://127.0.0.1:9"},
                credential="secret-b",
                pool=RuntimePool.INTERACTIVE,
            )
        )


@pytest.mark.asyncio
async def test_registry_rejects_unexpected_driver_connection_fields(
    engine: AsyncEngine,
) -> None:
    settings = Settings(
        runtime_enabled=False,
        runtime_credential_key="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
    )
    registry = RuntimeTargetRegistry(create_session_factory(engine), settings)

    with pytest.raises(RuntimeTargetConfigurationError):
        await registry.upsert(
            UpsertRuntimeTargetCommand(
                idempotency_key="unsafe-connection-config",
                name="unsafe-target",
                connection_config={
                    "endpoint": "http://127.0.0.1:8888",
                    "token": "must-not-be-stored-here",
                },
                credential="secret",
                pool=RuntimePool.INTERACTIVE,
            )
        )


async def test_older_probe_finishing_last_preserves_newer_result(
    engine, monkeypatch
):
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from executor_service.domain.models import utc_now
    from tests.test_runtime_storage_access import _target

    factory = create_session_factory(engine)
    registry = RuntimeTargetRegistry(factory, Settings())
    target_id = await _target(
        engine,
        name="race",
        endpoint="http://race",
        pool=RuntimePool.INTERACTIVE,
    )
    probing = asyncio.Event()
    release = asyncio.Event()

    async def slow_status():
        probing.set()
        await release.wait()
        raise OSError("stale failure")

    old = AsyncMock()
    old.status.side_effect = slow_status
    new = AsyncMock()
    new.status.return_value = {"active_session_count": 5}
    new.supported_profiles.return_value = ["default"]
    observed = []

    async def resources():
        observed.append(utc_now())
        raise OSError("resource probe failed")

    new.resource_status.side_effect = resources
    monkeypatch.setattr(
        registry._prober._driver_factory,
        "create",
        Mock(side_effect=[old, new]),
    )
    task = asyncio.create_task(registry.probe(target_id))
    await probing.wait()
    try:
        recent = await registry.probe(target_id)
    finally:
        release.set()
    delayed = await task
    assert recent.status == delayed.status == RuntimeTargetStatus.ACTIVE
    assert delayed.active_session_count == 5
    assert delayed.session_count_observed_at <= observed[0]

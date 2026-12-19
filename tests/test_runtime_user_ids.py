import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from executor_service.infrastructure.db.session import create_session_factory
from executor_service.infrastructure.runtime_user_ids import (
    RUNTIME_UID_BASE,
    RuntimeUserIds,
)


async def test_a_user_keeps_one_id_and_shares_it_with_nobody(
    engine: AsyncEngine,
) -> None:
    user_ids = RuntimeUserIds(create_session_factory(engine))

    alice = await user_ids.resolve("tenant-a", "alice")

    assert alice > RUNTIME_UID_BASE
    assert await user_ids.resolve("tenant-a", "alice") == alice
    # The same user name in another tenant is another person.
    others = {
        await user_ids.resolve("tenant-b", "alice"),
        await user_ids.resolve("tenant-a", "bob"),
    }
    assert len(others | {alice}) == 3


async def test_a_known_user_costs_no_query(engine: AsyncEngine) -> None:
    session_factory = create_session_factory(engine)
    user_ids = RuntimeUserIds(session_factory)
    alice = await user_ids.resolve("tenant-a", "alice")
    statements: list[str] = []

    def record(*args: object) -> None:
        statements.append(str(args[2]))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await user_ids.resolve("tenant-a", "alice") == alice
        assert statements == []
        bob = await user_ids.resolve("tenant-a", "bob")
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert statements
    # Another Pod's process starts with nothing remembered and agrees.
    assert await RuntimeUserIds(session_factory).resolve(
        "tenant-a", "alice"
    ) == (alice)
    assert bob != alice


async def test_only_recent_users_are_remembered(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "executor_service.infrastructure.runtime_user_ids.REMEMBERED_USERS", 2
    )
    user_ids = RuntimeUserIds(create_session_factory(engine))
    ids = {
        name: await user_ids.resolve("tenant-a", name)
        for name in ("alice", "bob", "carol")
    }

    assert list(user_ids._known) == [
        ("tenant-a", "bob"),
        ("tenant-a", "carol"),
    ]
    assert await user_ids.resolve("tenant-a", "alice") == ids["alice"]

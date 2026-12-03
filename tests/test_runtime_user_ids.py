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

"""The operating-system user ID a Runtime runs each tenant's user under."""

from collections import OrderedDict

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from executor_service.infrastructure.db.models import RuntimeUserIdORM

# Above every ID an image or a platform assigns; the Jupyter extension
# refuses to run a kernel below it (MIN_USER_UID).
RUNTIME_UID_BASE = 100_000
# Users whose ID this process keeps, so a run costs no query for it.
REMEMBERED_USERS = 10_000


class RuntimeUserIds:
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        self._session_factory = session_factory
        # A row is never changed or deleted, so a committed ID stays true.
        self._known: OrderedDict[tuple[str, str], int] = OrderedDict()

    async def resolve(self, tenant_id: str, user_id: str) -> int:
        """The user's ID, the same on every Pod and for good."""

        key = (tenant_id, user_id)
        known = self._known.get(key)
        if known is not None:
            self._known.move_to_end(key)
            return known
        query = select(RuntimeUserIdORM.id).where(
            RuntimeUserIdORM.tenant_id == tenant_id,
            RuntimeUserIdORM.user_id == user_id,
        )
        async with self._session_factory() as session, session.begin():
            number = await session.scalar(query)
            if number is None:
                try:
                    async with session.begin_nested():
                        session.add(
                            RuntimeUserIdORM(
                                tenant_id=tenant_id, user_id=user_id
                            )
                        )
                except IntegrityError:
                    # Another Pod numbered this user first.
                    pass
                number = await session.scalar(query)
        if number is None:
            raise RuntimeError("Runtime user ID could not be assigned.")
        # Remembered only here, after the transaction committed.
        self._known[key] = RUNTIME_UID_BASE + number
        if len(self._known) > REMEMBERED_USERS:
            self._known.popitem(last=False)
        return RUNTIME_UID_BASE + number

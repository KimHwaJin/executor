"""Two-phase kernel creation. An abandoned reservation never launches a process."""

import asyncio
from uuid import UUID, uuid4
from weakref import WeakValueDictionary


class ReservationExpiredError(Exception):
    """No pending reservation or active kernel exists for this ID."""


class KernelReservations:
    def __init__(self) -> None:
        self._pending: dict[str, asyncio.TimerHandle] = {}
        self._locks: WeakValueDictionary[str, asyncio.Lock] = (
            WeakValueDictionary()
        )

    def reserve(self) -> str:
        # UUIDv8 marks Executor reservations. Jupyter creates UUIDv4 kernels.
        raw = uuid4().hex
        kernel_id = str(UUID(hex=raw[:12] + "8" + raw[13:]))
        self._pending[kernel_id] = asyncio.get_running_loop().call_later(
            300, self._pending.pop, kernel_id, None
        )
        return kernel_id

    async def start(
        self, manager, kernel_id: str, profile: str, path: str
    ) -> None:
        async with self._locks.setdefault(kernel_id, asyncio.Lock()):
            if kernel_id in manager:
                return
            timer = self._pending.pop(kernel_id, None)
            if timer is None:
                raise ReservationExpiredError(kernel_id)
            timer.cancel()
            await manager.start_kernel(
                kernel_id=kernel_id, kernel_name=profile, path=path
            )

    async def delete(self, manager, kernel_id: str) -> None:
        async with self._locks.setdefault(kernel_id, asyncio.Lock()):
            timer = self._pending.pop(kernel_id, None)
            if timer is not None:
                timer.cancel()
            if kernel_id in manager:
                await manager.shutdown_kernel(kernel_id)

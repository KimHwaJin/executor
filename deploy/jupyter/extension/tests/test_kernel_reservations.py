import asyncio

import pytest
from executor_resource_extension.kernel_reservations import KernelReservations


class KernelManager(dict):
    def __init__(self):
        super().__init__()
        self.starting = asyncio.Event()
        self.resume = asyncio.Event()

    async def start_kernel(self, *, kernel_id, kernel_name, path):
        self.starting.set()
        await self.resume.wait()
        self[kernel_id] = path

    async def shutdown_kernel(self, kernel_id):
        del self[kernel_id]


async def test_cleanup_waits_for_inflight_start_and_rejects_late_activation():
    reservations = KernelReservations()
    manager = KernelManager()
    kernel = reservations.reserve()
    start = asyncio.create_task(
        reservations.start(manager, kernel, "default", "workspace")
    )
    await manager.starting.wait()
    delete = asyncio.create_task(reservations.delete(manager, kernel))
    manager.resume.set()
    await asyncio.gather(start, delete)
    with pytest.raises(KeyError):
        await reservations.start(manager, kernel, "default", "workspace")
    assert not manager


async def test_cleanup_before_activation_never_starts_kernel():
    reservations = KernelReservations()
    kernel = reservations.reserve()
    manager = KernelManager()
    await reservations.delete(manager, kernel)
    with pytest.raises(KeyError):
        await reservations.start(manager, kernel, "default", "workspace")
    assert not manager.starting.is_set()

"""In-process execution job dispatch and cancellation handoff."""

import asyncio
import logging
from collections.abc import Callable, Coroutine
from typing import Any
from uuid import UUID

logger = logging.getLogger(__name__)

# A missed claim returns False. Retrying it immediately would busy-loop on
# a locked row or an unavailable Target. Ordinary jobs may return None.
type _Job = Coroutine[Any, Any, bool | None]
type _Task = asyncio.Task[bool | None]


class ExecutionJobDispatcher:
    """Owns local Tasks and enforces one active job per Execution."""

    def __init__(self, on_slot_free: Callable[[], None] | None = None) -> None:
        self._jobs: dict[UUID, _Task] = {}
        # Executions whose new run arrived while the last one was ending.
        self._turned_away: set[UUID] = set()
        self._on_slot_free = on_slot_free
        self._idle = asyncio.Event()
        self._idle.set()
        self._accepting = False

    @property
    def accepting(self) -> bool:
        return self._accepting

    @property
    def active_job_count(self) -> int:
        return len(self._jobs)

    @property
    def cancellation_ids(self) -> set[UUID]:
        return {
            execution_id
            for execution_id, task in self._jobs.items()
            if task.get_name() == f"cancellation-{execution_id}"
            and not task.done()
        }

    def set_accepting(self, accepting: bool) -> None:
        self._accepting = accepting

    def dispatch(
        self,
        execution_id: UUID,
        coroutine: _Job,
        *,
        replace: bool = False,
    ) -> None:
        current = self._jobs.get(execution_id)
        if not self._accepting and not replace:
            coroutine.close()
            return
        if current is not None and not current.done():
            if replace:
                if current.get_name() == f"cancellation-{execution_id}":
                    coroutine.close()
                    return
                current.cancel()
                task = asyncio.create_task(
                    self._handoff_to_cancellation(current, coroutine),
                    name=f"cancellation-{execution_id}",
                )
                self._track(execution_id, task)
            else:
                self._turned_away.add(execution_id)
                coroutine.close()
            return
        task = asyncio.create_task(
            coroutine,
            name=(
                f"cancellation-{execution_id}"
                if replace
                else f"execution-{execution_id}"
            ),
        )
        self._track(execution_id, task)

    async def wait_idle(self) -> None:
        await self._idle.wait()

    async def cancel_all(self) -> None:
        tasks = tuple(self._jobs.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _track(self, execution_id: UUID, task: _Task) -> None:
        self._jobs[execution_id] = task
        self._idle.clear()
        task.add_done_callback(
            lambda done: self._remove_if_current(execution_id, done)
        )

    @staticmethod
    async def _handoff_to_cancellation(
        previous: _Task,
        cancellation: _Job,
    ) -> bool | None:
        cancellation_started = False
        try:
            await asyncio.gather(previous, return_exceptions=True)
            cancellation_started = True
            return await cancellation
        finally:
            if not cancellation_started:
                cancellation.close()

    def _remove_if_current(self, execution_id: UUID, task: _Task) -> None:
        exc = None if task.cancelled() else task.exception()
        if self._jobs.get(execution_id) is task:
            self._jobs.pop(execution_id, None)
            if not self._jobs:
                self._idle.set()
            retry = execution_id in self._turned_away
            self._turned_away.discard(execution_id)
            completed = (
                not task.cancelled()
                and exc is None
                and task.result() is not False
            )
            if (
                self._accepting
                and self._on_slot_free is not None
                and (retry or completed)
            ):
                self._on_slot_free()
        if exc is not None:
            # Nothing awaits a job, so its failure is reported only here.
            logger.error(
                "Execution job failed execution_id=%s job=%s",
                execution_id,
                task.get_name(),
                exc_info=exc,
            )

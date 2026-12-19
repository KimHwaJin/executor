"""Tell this process's Outbox publisher that new events were committed.

Without it a committed event waits for the publisher's next poll.
Publishers in other processes still find the event by polling.
"""

from collections.abc import Callable

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

_QUEUED = "outbox_events_queued"
_listeners: list[Callable[[], None]] = []


def mark_events_queued(session: AsyncSession) -> None:
    """Note that this transaction adds Outbox events."""
    session.sync_session.info[_QUEUED] = True


def add_listener(listener: Callable[[], None]) -> None:
    _listeners.append(listener)


def remove_listener(listener: Callable[[], None]) -> None:
    if listener in _listeners:
        _listeners.remove(listener)


@event.listens_for(Session, "after_commit")
def _announce(session: Session) -> None:
    if session.info.pop(_QUEUED, False):
        for listener in tuple(_listeners):
            listener()


@event.listens_for(Session, "after_rollback")
def _forget(session: Session) -> None:
    session.info.pop(_QUEUED, None)

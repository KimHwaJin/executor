"""Persist ordered public Execution events and their Outbox records."""

from typing import cast
from uuid import UUID, uuid4

from sqlalchemy import (
    Insert,
    Table,
    bindparam,
    insert,
    lambda_stmt,
    literal,
    select,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from executor_service.domain.enums import OutboxStatus
from executor_service.domain.models import utc_now
from executor_service.infrastructure.db.models import (
    ExecutionEventORM,
    ExecutionEventSequenceORM,
    ExecutionORM,
    OutboxEventORM,
)
from executor_service.infrastructure.events import (
    EXECUTION_EVENT_SCHEMA_VERSION,
    build_execution_event,
    validate_execution_event_payload,
)


def _postgres_event_statement() -> Insert:
    """Chain all three writes through RETURNING in the caller's transaction."""
    sequences = cast(Table, ExecutionEventSequenceORM.__table__)
    events = cast(Table, ExecutionEventORM.__table__)
    outbox = cast(Table, OutboxEventORM.__table__)
    allocated = (
        pg_insert(sequences)
        .values(execution_id=bindparam("execution_id"), last_sequence=1)
        .on_conflict_do_update(
            index_elements=[sequences.c.execution_id],
            set_={sequences.c.last_sequence: sequences.c.last_sequence + 1},
        )
        .returning(sequences.c.execution_id, sequences.c.last_sequence)
        .cte("allocated")
    )

    client = bindparam("client", type_=events.c.created_by_client.type)
    actor = bindparam("actor", type_=events.c.created_by.type)
    now = bindparam("now", type_=events.c.created_at.type)
    # Keep each target column next to its source in the INSERT ... SELECT.
    event_values = {
        events.c.id: bindparam("event_id", type_=events.c.id.type),
        events.c.execution_id: allocated.c.execution_id,
        events.c.event_sequence: allocated.c.last_sequence,
        events.c.event_type: bindparam(
            "event_type", type_=events.c.event_type.type
        ),
        events.c.schema_version: literal(EXECUTION_EVENT_SCHEMA_VERSION),
        events.c.payload: bindparam("payload", type_=events.c.payload.type),
        events.c.created_by_client: client,
        events.c.created_by: actor,
        events.c.updated_by_client: client,
        events.c.updated_by: actor,
        events.c.created_at: now,
        events.c.updated_at: now,
    }
    recorded = (
        insert(events)
        .from_select(list(event_values), select(*event_values.values()))
        .returning(
            events.c.id,
            events.c.execution_id,
            events.c.event_sequence,
            events.c.event_type,
            events.c.created_by_client,
            events.c.created_by,
            events.c.updated_by_client,
            events.c.updated_by,
            events.c.created_at,
            events.c.updated_at,
        )
        .cte("recorded")
    )
    outbox_values = {
        outbox.c.id: bindparam("outbox_id", type_=outbox.c.id.type),
        outbox.c.aggregate_type: literal("Execution"),
        outbox.c.aggregate_id: recorded.c.execution_id,
        outbox.c.event_sequence: recorded.c.event_sequence,
        outbox.c.event_type: recorded.c.event_type,
        outbox.c.execution_event_id: recorded.c.id,
        outbox.c.created_by_client: recorded.c.created_by_client,
        outbox.c.created_by: recorded.c.created_by,
        outbox.c.updated_by_client: recorded.c.updated_by_client,
        outbox.c.updated_by: recorded.c.updated_by,
        outbox.c.status: literal(
            OutboxStatus.PENDING, type_=outbox.c.status.type
        ),
        outbox.c.attempt_count: literal(0),
        outbox.c.available_at: recorded.c.created_at,
        outbox.c.created_at: recorded.c.created_at,
        outbox.c.updated_at: recorded.c.updated_at,
    }
    return insert(outbox).from_select(
        list(outbox_values), select(*outbox_values.values())
    )


# PostgreSQL ON CONFLICT disables structural statement caching. The shape
# here is fixed and all per-event values are supplied at execution time.
_POSTGRES_EVENT = lambda_stmt(_postgres_event_statement, enable_tracking=False)


async def persist_execution_event(
    session: AsyncSession,
    execution_id: UUID,
    event_type: str,
    payload: dict[str, object],
) -> None:
    execution = await session.get(ExecutionORM, execution_id)
    if execution is None:
        raise ValueError(f"Execution {execution_id} was not found.")
    actor_client = execution.updated_by_client or execution.created_by_client
    actor_id = execution.updated_by or execution.created_by
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(
            _POSTGRES_EVENT,
            {
                "execution_id": execution_id,
                "event_id": uuid4(),
                "outbox_id": uuid4(),
                "event_type": event_type,
                "payload": validate_execution_event_payload(
                    event_type, payload
                ),
                "client": actor_client,
                "actor": actor_id,
                "now": utc_now(),
            },
        )
        return

    event_sequence = await _next_sqlite_event_sequence(session, execution_id)
    event = build_execution_event(
        execution_id=execution_id,
        event_sequence=event_sequence,
        event_type=event_type,
        payload=payload,
        actor_client=actor_client,
        actor_id=actor_id,
    )
    session.add(ExecutionEventORM.from_domain(event))
    session.add(OutboxEventORM.from_execution_event(event))


async def _next_sqlite_event_sequence(
    session: AsyncSession,
    execution_id: UUID,
) -> int:
    table = ExecutionEventSequenceORM.__table__
    dialect_name = session.get_bind().dialect.name
    if dialect_name != "sqlite":
        raise RuntimeError(
            f"Unsupported event sequence dialect: {dialect_name}"
        )
    result = await session.execute(
        sqlite_insert(ExecutionEventSequenceORM)
        .values(
            execution_id=execution_id,
            last_sequence=1,
        )
        .on_conflict_do_update(
            index_elements=[table.c.execution_id],
            set_={"last_sequence": table.c.last_sequence + 1},
        )
        .returning(table.c.last_sequence)
    )
    return int(result.scalar_one())

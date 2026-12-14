"""Persist ordered public Execution events and their Outbox records."""

from uuid import UUID, uuid4

from sqlalchemy import JSON, bindparam, text
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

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

# Send only one statement per event. Each INSERT consumes the exact row
# returned by its predecessor. The caller's transaction still owns all three
# writes and the associated Step state transition.
_POSTGRES_EVENT = text("""
    WITH allocated AS (
        INSERT INTO execution_event_sequences (execution_id, last_sequence)
        VALUES (:execution_id, 1)
        ON CONFLICT (execution_id) DO UPDATE
            SET last_sequence = execution_event_sequences.last_sequence + 1
        RETURNING execution_id, last_sequence
    ), recorded AS (
        INSERT INTO execution_events (
            id, execution_id, event_sequence, event_type, schema_version, payload,
            created_by_client, created_by, updated_by_client, updated_by,
            created_at, updated_at
        )
        SELECT :event_id, execution_id, last_sequence, :event_type, :schema_version,
               :payload, :client, :actor, :client, :actor, :now, :now
        FROM allocated
        RETURNING id, execution_id, event_sequence, event_type,
                  created_by_client, created_by, updated_by_client, updated_by,
                  created_at, updated_at
    )
    INSERT INTO outbox_events (
        id, aggregate_type, aggregate_id, event_sequence, event_type,
        execution_event_id, created_by_client, created_by,
        updated_by_client, updated_by, status, attempt_count,
        available_at, created_at, updated_at
    )
    SELECT :outbox_id, 'Execution', execution_id, event_sequence, event_type,
           id, created_by_client, created_by, updated_by_client, updated_by,
           'PENDING', 0, created_at, created_at, updated_at
    FROM recorded
""").bindparams(bindparam("payload", type_=JSON))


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
                "schema_version": EXECUTION_EVENT_SCHEMA_VERSION,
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

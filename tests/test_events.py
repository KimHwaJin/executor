import asyncio
import json
from datetime import timedelta
from typing import Any, cast
from uuid import uuid4

import pytest
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.typing import EncodableT, FieldT
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from executor_service.application.commands import (
    StepSpec,
    SubmitExecutionCommand,
)
from executor_service.application.services import ExecutionService
from executor_service.domain.enums import (
    OperationMode,
    TriggerType,
)
from executor_service.infrastructure.db.models import (
    ExecutionEventORM,
    ExecutionEventSequenceORM,
    ExecutionStepAttemptORM,
    OutboxEventORM,
)
from executor_service.infrastructure.db.session import create_session_factory
from executor_service.infrastructure.events import (
    EVENT_PAYLOAD_MODELS,
    EXECUTION_EVENT_SCHEMA_VERSION,
    ExecutionStreamEnvelope,
    ResultReference,
    StepCompletedPayload,
    StepResult,
    build_execution_event,
    validate_execution_event_payload,
)
from executor_service.infrastructure.execution_worker.event_writer import (
    persist_execution_event,
)
from executor_service.infrastructure.execution_worker.event_writer.payloads import (
    row_result_reference,
)
from executor_service.infrastructure.outbox import OutboxPublisher

TENANT_STREAM = "event-contract-v1.test-tenant"


class RecordingRedis:
    def __init__(self, *, fail_event_writes: int = 0) -> None:
        self.messages: dict[str, list[dict[str, Any]]] = {}
        self.fail_event_writes = fail_event_writes

    async def xadd(self, stream: str, fields: dict[FieldT, EncodableT]) -> str:
        if stream == TENANT_STREAM and self.fail_event_writes > 0:
            self.fail_event_writes -= 1
            raise ConnectionError("expected transient Redis failure")
        self.messages.setdefault(stream, []).append(
            {str(key): value for key, value in fields.items()}
        )
        return "1-0"


def _submit_command() -> SubmitExecutionCommand:
    return SubmitExecutionCommand(
        idempotency_key="event-contract-v1",
        operation_mode=OperationMode.SINGLE,
        trigger_type=TriggerType.INTERACTIVE,
        runtime_profile="basic",
        user_id="event-user",
        project_id="event-project",
        session_id="event-session",
        tenant_id="test-tenant",
        steps=(StepSpec(sequence=0, code="print('event contract')"),),
    )


def _started_payload() -> dict[str, object]:
    return {
        "status": "RUNNING",
        "runtime": {
            "provider": "JUPYTER",
            "profile": "basic",
            "target_id": str(uuid4()),
            "kernel_id": "kernel-1",
        },
    }


def test_public_event_set_is_small_and_versioned_at_envelope() -> None:
    assert set(EVENT_PAYLOAD_MODELS) == {
        "execution.started",
        "execution.operation_started",
        "execution.step_started",
        "execution.step_handover_started",
        "execution.step_handover_completed",
        "execution.step_completed",
        "execution.operation_completed",
        "execution.completed",
    }
    assert EXECUTION_EVENT_SCHEMA_VERSION == "1.0"
    assert all(
        "schema_version" not in model.model_fields
        for model in EVENT_PAYLOAD_MODELS.values()
    )


def test_event_factory_rejects_unknown_missing_and_extra_fields() -> None:
    execution_id = uuid4()
    with pytest.raises(ValueError, match="Unsupported Executor event type"):
        build_execution_event(
            execution_id=execution_id,
            event_sequence=1,
            event_type="execution.unknown",
            payload={"status": "RUNNING"},
        )
    with pytest.raises(ValidationError):
        build_execution_event(
            execution_id=execution_id,
            event_sequence=1,
            event_type="execution.started",
            payload={"status": "RUNNING"},
        )
    with pytest.raises(ValidationError):
        build_execution_event(
            execution_id=execution_id,
            event_sequence=1,
            event_type="execution.started",
            payload={**_started_payload(), "unexpected": True},
        )


async def test_event_stream_serializes_the_ordered_public_envelope(
    execution_service: ExecutionService,
    engine: AsyncEngine,
) -> None:
    execution = await execution_service.submit(_submit_command())
    event = build_execution_event(
        execution_id=execution.id,
        event_sequence=1,
        event_type="execution.started",
        payload=_started_payload(),
    )
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add(ExecutionEventORM.from_domain(event))
        session.add(OutboxEventORM.from_execution_event(event))

    recording_redis = RecordingRedis()
    publisher = OutboxPublisher(
        session_factory=session_factory,
        redis=cast(Redis, recording_redis),
        event_stream_name="event-contract-v1",
        poll_interval_seconds=0.01,
        batch_size=10,
    )

    assert await publisher.publish_batch() == 1
    raw_fields = recording_redis.messages[TENANT_STREAM][0]
    fields = {key: str(value) for key, value in raw_fields.items()}
    envelope = ExecutionStreamEnvelope.from_redis_fields(fields)

    assert set(fields) == {
        "event_id",
        "event_type",
        "schema_version",
        "execution_id",
        "event_sequence",
        "payload",
        "occurred_at",
        "tenant_id",
    }
    assert envelope.tenant_id == "test-tenant"
    assert envelope.event_id == event.id
    assert envelope.execution_id == execution.id
    assert envelope.event_sequence == 1
    assert envelope.schema_version == "1.0"
    assert envelope.payload == event.payload
    assert json.loads(fields["payload"]) == event.payload

    async with session_factory() as session:
        stored = await session.get(ExecutionEventORM, event.id)
    assert stored is not None
    assert stored.schema_version == "1.0"


async def test_committed_event_is_published_without_waiting_for_the_poll(
    execution_service: ExecutionService, engine: AsyncEngine
) -> None:
    execution = await execution_service.submit(_submit_command())
    factory = create_session_factory(engine)
    redis = RecordingRedis()
    batches = 0
    polled = asyncio.Event()
    published = asyncio.Event()

    class CountingPublisher(OutboxPublisher):
        async def publish_batch(self) -> int:
            nonlocal batches
            batches += 1
            count = await super().publish_batch()
            polled.set()
            if count:
                published.set()
            return count

    # The poll alone would take a minute to find the event.
    publisher = CountingPublisher(
        factory, cast(Redis, redis), "event-contract-v1", 60, 100
    )
    publisher.start()
    try:
        async with asyncio.timeout(5):
            await polled.wait()
            async with factory() as session, session.begin():
                await persist_execution_event(
                    session,
                    execution_id=execution.id,
                    event_type="execution.started",
                    payload=_started_payload(),
                )
            await published.wait()
            await asyncio.sleep(0.1)
    finally:
        await publisher.stop()

    assert len(redis.messages[TENANT_STREAM]) == 1
    # Its own commits do not wake it: the empty poll, the event, and one
    # more look that found nothing left.
    assert batches == 3


async def test_multiple_events_in_one_transaction_receive_unique_sequences(
    execution_service: ExecutionService,
    engine: AsyncEngine,
) -> None:
    execution = await execution_service.submit(_submit_command())
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        await persist_execution_event(
            session,
            execution_id=execution.id,
            event_type="execution.started",
            payload=_started_payload(),
        )
        await persist_execution_event(
            session,
            execution_id=execution.id,
            event_type="execution.started",
            payload=_started_payload(),
        )

    async with session_factory() as session:
        sequences = list(
            await session.scalars(
                select(OutboxEventORM.event_sequence)
                .where(
                    OutboxEventORM.aggregate_id == execution.id,
                )
                .order_by(OutboxEventORM.event_sequence)
            )
        )
        sequence_state = await session.get(
            ExecutionEventSequenceORM, execution.id
        )
    assert sequences == [1, 2]
    assert sequence_state is not None
    assert sequence_state.last_sequence == 2


def test_stream_envelope_rejects_wrong_version_and_legacy_fields() -> None:
    execution_id = uuid4()
    event = build_execution_event(
        execution_id=execution_id,
        event_sequence=1,
        event_type="execution.started",
        payload=_started_payload(),
    )
    fields = {
        "event_id": str(event.id),
        "event_type": event.event_type,
        "schema_version": "2.0",
        "execution_id": str(execution_id),
        "event_sequence": "1",
        "occurred_at": event.created_at.isoformat(),
        "payload": json.dumps(event.payload),
    }
    with pytest.raises(ValidationError):
        ExecutionStreamEnvelope.from_redis_fields(fields)

    fields["schema_version"] = "1.0"
    fields["aggregate_type"] = "Execution"
    with pytest.raises(ValidationError):
        ExecutionStreamEnvelope.from_redis_fields(fields)


async def test_failed_event_blocks_later_sequence_until_retry(
    execution_service: ExecutionService,
    engine: AsyncEngine,
) -> None:
    execution = await execution_service.submit(_submit_command())
    first = build_execution_event(
        execution_id=execution.id,
        event_sequence=1,
        event_type="execution.started",
        payload=_started_payload(),
    )
    second = build_execution_event(
        execution_id=execution.id,
        event_sequence=2,
        event_type="execution.started",
        payload=_started_payload(),
    )
    session_factory = create_session_factory(engine)
    first_row = OutboxEventORM.from_execution_event(first)
    second_row = OutboxEventORM.from_execution_event(second)
    async with session_factory() as session, session.begin():
        session.add_all(
            [
                ExecutionEventORM.from_domain(first),
                ExecutionEventORM.from_domain(second),
                first_row,
                second_row,
            ]
        )

    recording_redis = RecordingRedis(fail_event_writes=1)
    publisher = OutboxPublisher(
        session_factory=session_factory,
        redis=cast(Redis, recording_redis),
        event_stream_name="event-contract-v1",
        poll_interval_seconds=0.01,
        batch_size=10,
    )

    assert await publisher.publish_batch() == 0
    assert recording_redis.messages.get(TENANT_STREAM) is None

    async with session_factory() as session, session.begin():
        stored = await session.scalar(
            select(OutboxEventORM).where(OutboxEventORM.id == first_row.id)
        )
        assert stored is not None
        stored.available_at = stored.created_at

    assert await publisher.publish_batch() == 2
    sequences = [
        int(fields["event_sequence"])
        for fields in recording_redis.messages[TENANT_STREAM]
    ]
    assert sequences == [1, 2]


async def test_delayed_event_blocks_later_sequence_in_same_batch(
    execution_service: ExecutionService,
    engine: AsyncEngine,
) -> None:
    execution = await execution_service.submit(_submit_command())
    events = [
        build_execution_event(
            execution_id=execution.id,
            event_sequence=sequence,
            event_type="execution.started",
            payload=_started_payload(),
        )
        for sequence in (1, 2, 3)
    ]
    rows = [OutboxEventORM.from_execution_event(event) for event in events]
    rows[1].available_at += timedelta(days=1)
    session_factory = create_session_factory(engine)
    async with session_factory() as session, session.begin():
        session.add_all(
            [ExecutionEventORM.from_domain(event) for event in events]
        )
        session.add_all(rows)

    recording_redis = RecordingRedis()
    publisher = OutboxPublisher(
        session_factory=session_factory,
        redis=cast(Redis, recording_redis),
        event_stream_name="event-contract-v1",
        poll_interval_seconds=0.01,
        batch_size=10,
    )

    assert await publisher.publish_batch() == 1
    assert [
        int(fields["event_sequence"])
        for fields in recording_redis.messages[TENANT_STREAM]
    ] == [1]

    async with session_factory() as session, session.begin():
        delayed = await session.get(OutboxEventORM, rows[1].id)
        assert delayed is not None
        delayed.available_at = delayed.created_at

    assert await publisher.publish_batch() == 2
    assert [
        int(fields["event_sequence"])
        for fields in recording_redis.messages[TENANT_STREAM]
    ] == [1, 2, 3]


def test_successful_step_requires_persisted_result() -> None:
    with pytest.raises(ValidationError, match="persisted result"):
        build_execution_event(
            execution_id=uuid4(),
            event_sequence=1,
            event_type="execution.step_completed",
            payload={
                "status": "SUCCEEDED",
                "operation": {"id": str(uuid4()), "number": 1},
                "step": {"id": str(uuid4()), "sequence": 0},
                "attempt": {
                    "id": str(uuid4()),
                    "number": 1,
                    "reason": "INITIAL",
                },
                "result_ref": None,
                "output_summary": None,
                "error": None,
            },
        )


def _result_reference(complete: bool) -> dict[str, object]:
    return {
        "storage": "SHARED_PV",
        "relative_path": "executions/example/manifest.json",
        "media_type": "application/json",
        "size_bytes": 256,
        "checksum_sha256": "a" * 64,
        "complete": complete,
    }


@pytest.mark.parametrize("status", ["SUCCEEDED", "FAILED", "CANCELLED"])
@pytest.mark.parametrize("complete", [True, False])
def test_step_event_separates_success_from_output_completeness(
    status: str, complete: bool
) -> None:
    payload = {
        "status": status,
        "operation": {"id": str(uuid4()), "number": 1},
        "step": {"id": str(uuid4()), "sequence": 0},
        "attempt": {"id": str(uuid4()), "number": 1, "reason": "INITIAL"},
        "result_ref": _result_reference(complete),
        "output_summary": {"count": 0, "content_types": []},
        "usage": {"peak_memory_bytes": 1 << 20, "cpu_seconds": 0.5},
        "error": None
        if status == "SUCCEEDED"
        else {"code": "TEST_FAILURE", "message": "test", "retryable": False},
    }
    operation_item = {
        "step_id": payload["step"]["id"],
        "sequence": 0,
        "status": status,
        "attempt": payload["attempt"],
        "result_ref": payload["result_ref"],
    }
    if status == "SUCCEEDED" and not complete:
        for model, value in (
            (StepCompletedPayload, payload),
            (StepResult, operation_item),
        ):
            with pytest.raises(ValidationError, match="complete output"):
                model.model_validate(value)
    else:
        assert (
            StepCompletedPayload.model_validate(payload).model_dump(
                mode="json"
            )
            == payload
        )
        assert StepResult.model_validate(operation_item).result_ref is not None


@pytest.mark.parametrize("complete", [None, 0, 1, "true", "false", "missing"])
def test_result_reference_requires_explicit_boolean_completeness(
    complete: object,
) -> None:
    reference = _result_reference(True)
    if complete == "missing":
        del reference["complete"]
    else:
        reference["complete"] = complete
    with pytest.raises(ValidationError):
        ResultReference.model_validate(reference)


@pytest.mark.parametrize(
    "missing",
    [
        None,
        "result_complete",
        "result_manifest_path",
        "result_manifest_size_bytes",
        "result_manifest_checksum_sha256",
    ],
)
def test_history_reference_requires_persisted_manifest_metadata(
    missing: str | None,
) -> None:
    row = ExecutionStepAttemptORM(
        result_complete=False,
        result_manifest_path="executions/example/manifest.json",
        result_manifest_size_bytes=256,
        result_manifest_checksum_sha256="a" * 64,
    )
    if missing:
        setattr(row, missing, None)
        assert row_result_reference(row) is None
    else:
        assert row_result_reference(row) == _result_reference(False)


def test_started_event_reads_a_stored_session_id_as_kernel_id() -> None:
    runtime = {
        "provider": "JUPYTER",
        "profile": "default",
        "target_id": str(uuid4()),
    }
    # 0015 Pods wrote the kernel as session_id; they may still publish
    # while a rollout drains them.
    stored = {"status": "RUNNING", "runtime": {**runtime, "session_id": "k-1"}}

    payload = validate_execution_event_payload("execution.started", stored)

    assert payload["runtime"] == {**runtime, "kernel_id": "k-1"}


def test_completed_event_carries_optional_execution_identity() -> None:
    identity = {
        "trigger": {
            "type": "BATCH",
        },
        "context": {
            "user_id": "batch-owner",
            "project_id": None,
            "session_id": None,
        },
        "metadata": {"batch_id": "b-1", "run_id": "batch-run-1"},
    }
    base = {
        "status": "SUCCEEDED",
        "operation_summary": {
            "total": 1,
            "succeeded": 1,
            "failed": 0,
            "cancelled": 0,
        },
        "retry": None,
        "error": None,
    }

    event = build_execution_event(
        execution_id=uuid4(),
        event_sequence=1,
        event_type="execution.completed",
        payload={**base, "execution": identity},
    )
    legacy = build_execution_event(
        execution_id=uuid4(),
        event_sequence=1,
        event_type="execution.completed",
        payload=base,
    )

    # Events written before metadata was echoed stay publishable as they are.
    without_metadata = build_execution_event(
        execution_id=uuid4(),
        event_sequence=1,
        event_type="execution.completed",
        payload={
            **base,
            "execution": {
                "trigger": identity["trigger"],
                "context": identity["context"],
            },
        },
    )

    assert event.payload["execution"] == identity
    assert "execution" not in legacy.payload
    assert "metadata" not in without_metadata.payload["execution"]
    with pytest.raises(ValidationError):
        build_execution_event(
            execution_id=uuid4(),
            event_sequence=1,
            event_type="execution.completed",
            payload={
                **base,
                "execution": {
                    **identity,
                    "context": {**identity["context"], "batch_id": "b-1"},
                },
            },
        )

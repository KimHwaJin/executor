import errno
import hashlib
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from executor_service.domain.results import StepResultIdentity
from executor_service.domain.runtime import (
    RuntimeOutputRecord,
    RuntimeOutputRepresentation,
)
from executor_service.infrastructure.result_storage import (
    FilesystemExecutionResultStore,
    ResultStorageError,
    sources,
)
from executor_service.infrastructure.result_storage.io import atomic_write


@pytest.mark.parametrize("terminal", ["FINALIZED", "FAILED", "ABORTED"])
async def test_output_paths_are_pv_relative_across_mounts(
    tmp_path: Path,
    terminal: str,
) -> None:
    root = tmp_path / "executor-pv"
    store = FilesystemExecutionResultStore(root)
    identity = _identity()
    source = await store.snapshot_source(
        identity.execution_id,
        identity.operation_id,
        identity.step_id,
        "print(1)",
    )
    await store.begin_step_result(identity, source)
    await store.append_step_outputs(
        identity,
        expected_offset=0,
        records=(_text_record("portable\n"),),
    )
    if terminal == "ABORTED":
        result = await store.abort_step_result(
            identity, reason="test cancellation"
        )
    else:
        result = await store.finalize_step_result(
            identity,
            execution_count=1,
            error_message="test failure" if terminal == "FAILED" else None,
        )
    manifest = json.loads((root / result.reference.relative_path).read_bytes())
    relative = manifest["outputs"][0]["representations"][0]["relative_path"]
    assert (
        relative
        == (
            Path(result.reference.relative_path).parent
            / "outputs/000000-stream-00.txt"
        ).as_posix()
    )
    assert ".partial" not in relative
    assert (root / relative).read_text() == "portable\n"
    # Same shared tree mounted at a different absolute location.
    other_mount = tmp_path / "agent-pv"
    shutil.copytree(root, other_mount)
    reader = FilesystemExecutionResultStore(other_mount)
    assert (await reader.read_step_outputs(result.reference))[0][
        "text"
    ] == "portable\n"
    assert await reader.read_source(source) == "print(1)"


@pytest.mark.parametrize(
    "bad_path", ["absolute", "parent", "symlink", "other-step"]
)
async def test_root_relative_outputs_keep_scope_boundaries(
    tmp_path: Path,
    bad_path: str,
) -> None:
    root = tmp_path / "pv"
    store = FilesystemExecutionResultStore(root)
    identity = _identity()
    source = await store.snapshot_source(
        identity.execution_id, identity.operation_id, identity.step_id, "pass"
    )
    await store.begin_step_result(identity, source)
    await store.append_step_outputs(
        identity,
        expected_offset=0,
        records=(_text_record("secret"),),
    )
    result = await store.finalize_step_result(identity, execution_count=1)
    manifest_path = root / result.reference.relative_path
    manifest = json.loads(manifest_path.read_bytes())
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    other = root / "other-step.txt"
    other.write_text("secret")
    link = manifest_path.parent / "outputs/link.txt"
    link.symlink_to(outside)
    path = {
        "absolute": str(outside),
        "parent": "../outside.txt",
        "symlink": link.relative_to(root).as_posix(),
        "other-step": "other-step.txt",
    }[bad_path]
    manifest["outputs"][0]["representations"][0]["relative_path"] = path
    body = json.dumps(manifest).encode()
    manifest_path.write_bytes(body)
    reference = replace(
        result.reference,
        checksum_sha256=hashlib.sha256(body).hexdigest(),
        size_bytes=len(body),
    )
    with pytest.raises(ResultStorageError):
        await store.read_step_outputs(reference)


def _identity(*, fence: int = 1) -> StepResultIdentity:
    return StepResultIdentity(
        execution_id=UUID("10000000-0000-0000-0000-000000000001"),
        operation_id=UUID("20000000-0000-0000-0000-000000000002"),
        step_id=UUID("30000000-0000-0000-0000-000000000003"),
        sequence=0,
        execution_attempt_id=UUID("40000000-0000-0000-0000-000000000004"),
        fencing_token=fence,
    )


def _text_record(content: str = "hello\n") -> RuntimeOutputRecord:
    return RuntimeOutputRecord(
        kind="STREAM",
        stream_name="stdout",
        representations=(
            RuntimeOutputRepresentation(
                media_type="text/plain",
                encoding="UTF8",
                content=content,
            ),
        ),
    )


@pytest.mark.parametrize(
    ("failure_point", "error_number"),
    [("fsync", errno.ENOSPC), ("replace", errno.EACCES)],
)
def test_atomic_write_does_not_publish_partial_file_on_os_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_point: str,
    error_number: int,
) -> None:
    target = tmp_path / "manifest.json"

    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError(error_number, "injected storage failure")

    monkeypatch.setattr(
        "executor_service.infrastructure.result_storage.io.os."
        f"{failure_point}",
        fail,
    )

    with pytest.raises(OSError) as raised:
        atomic_write(target, b'{"complete":true}')

    assert raised.value.errno == error_number
    assert not target.exists()
    assert list(tmp_path.glob(".*.tmp")) == []


@pytest.mark.asyncio
async def test_result_disk_layout_is_a_stable_contract(tmp_path: Path) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    identity = _identity()
    source = await store.snapshot_source(
        identity.execution_id,
        identity.operation_id,
        identity.step_id,
        "print('contract')",
    )
    assert source.relative_path == (
        "executor/executions/10000000-0000-0000-0000-000000000001/operations/"
        "20000000-0000-0000-0000-000000000002/sources/"
        "30000000-0000-0000-0000-000000000003.py"
    )

    await store.begin_step_result(identity, source)
    partial = (
        tmp_path
        / "executor/executions/10000000-0000-0000-0000-000000000001/operations/"
        "20000000-0000-0000-0000-000000000002/steps/"
        "30000000-0000-0000-0000-000000000003/attempts/"
        "40000000-0000-0000-0000-000000000004/1.partial"
    )
    assert sorted(path.name for path in partial.iterdir()) == ["outputs"]

    await store.append_step_outputs(
        identity,
        expected_offset=0,
        records=(_text_record("contract\n"),),
    )
    assert (partial / "outputs/000000-stream-00.txt").read_text() == (
        "contract\n"
    )

    result = await store.finalize_step_result(identity, execution_count=7)
    assert result.reference.relative_path == (
        "executor/executions/10000000-0000-0000-0000-000000000001/operations/"
        "20000000-0000-0000-0000-000000000002/steps/"
        "30000000-0000-0000-0000-000000000003/attempts/"
        "40000000-0000-0000-0000-000000000004/1/manifest.json"
    )
    manifest_path = tmp_path / result.reference.relative_path
    assert not partial.exists()
    assert manifest_path.is_file()
    assert sorted(
        path.relative_to(manifest_path.parent).as_posix()
        for path in manifest_path.parent.rglob("*")
    ) == ["manifest.json", "outputs", "outputs/000000-stream-00.txt"]
    manifest = json.loads(manifest_path.read_bytes())
    assert sorted(manifest) == [
        "complete",
        "completed_at",
        "created_at",
        "error_message",
        "execution_count",
        "identity",
        "output_count",
        "output_summary",
        "outputs",
        "representation_count",
        "schema_version",
        "source",
        "state",
        "total_size_bytes",
        "updated_at",
    ]
    assert manifest["schema_version"] == "1.0"
    assert manifest["identity"] == {
        "execution_attempt_id": "40000000-0000-0000-0000-000000000004",
        "execution_id": "10000000-0000-0000-0000-000000000001",
        "fencing_token": 1,
        "operation_id": "20000000-0000-0000-0000-000000000002",
        "sequence": 0,
        "step_id": "30000000-0000-0000-0000-000000000003",
    }
    assert manifest["source"] == {
        "checksum_sha256": source.checksum_sha256,
        "relative_path": source.relative_path,
        "size_bytes": source.size_bytes,
    }
    assert await store.read_source(result.source) == "print('contract')"


@pytest.mark.asyncio
async def test_seals_source_text_and_image_as_immutable_files(
    tmp_path: Path,
) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    identity = _identity()
    source = await store.snapshot_source(
        identity.execution_id,
        identity.operation_id,
        identity.step_id,
        "print('hello')",
    )
    await store.begin_step_result(identity, source)
    appended = await store.append_step_outputs(
        identity,
        expected_offset=0,
        records=(
            _text_record(),
            RuntimeOutputRecord(
                kind="DISPLAY",
                representations=(
                    RuntimeOutputRepresentation(
                        media_type="image/png",
                        encoding="BASE64",
                        content="iVBORw0KGgo=",
                    ),
                ),
            ),
        ),
    )
    assert appended.committed_offset == 2
    result = await store.finalize_step_result(identity, execution_count=1)

    manifest_path = tmp_path / result.reference.relative_path
    manifest_body = manifest_path.read_bytes()
    assert hashlib.sha256(manifest_body).hexdigest() == (
        result.reference.checksum_sha256
    )
    manifest = json.loads(manifest_body)
    assert manifest["state"] == "FINALIZED"
    assert manifest["complete"] is True
    assert result.complete is True
    assert manifest["output_summary"] == {
        "has_error": False,
        "has_image": True,
        "image_count": 1,
        "mime_types": ["image/png", "text/plain"],
        "output_count": 2,
        "output_types": {"display_data": 1, "stream": 1},
        "stream_names": ["stdout"],
    }
    assert await store.read_source(result.source) == "print('hello')"
    for output in manifest["outputs"]:
        for representation in output["representations"]:
            assert representation["complete"] is True
            assert representation["truncated_in_preview"] is False
            assert (tmp_path / representation["relative_path"]).is_file()
    assert not manifest_path.parent.with_name("1.partial").exists()
    notebook_outputs = await store.read_step_outputs(result.reference)
    assert notebook_outputs[0] == {
        "output_type": "stream",
        "name": "stdout",
        "text": "hello\n",
    }
    assert notebook_outputs[1]["output_type"] == "display_data"
    assert notebook_outputs[1]["data"] == {"image/png": "iVBORw0KGgo="}
    projection = await store.read_step_projection(result.reference)
    assert projection.outputs == notebook_outputs
    assert projection.execution_count == 1


@pytest.mark.asyncio
async def test_aborted_result_seals_partial_outputs_as_incomplete(
    tmp_path: Path,
) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    identity = _identity()
    source = await store.snapshot_source(
        identity.execution_id,
        identity.operation_id,
        identity.step_id,
        "print('partial')",
    )
    await store.begin_step_result(identity, source)
    await store.append_step_outputs(
        identity,
        expected_offset=0,
        records=(_text_record("before limit\n"),),
    )

    result = await store.abort_step_result(
        identity,
        reason="Runtime output message exceeded safety limit.",
    )

    manifest = json.loads(
        (tmp_path / result.reference.relative_path).read_bytes()
    )
    assert result.state == "ABORTED"
    assert result.complete is False
    assert manifest["complete"] is False
    assert manifest["total_size_bytes"] == len(b"before limit\n")
    assert "safety limit" in manifest["error_message"]


@pytest.mark.asyncio
async def test_append_at_an_offset_already_written_is_refused(
    tmp_path: Path,
) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    identity = _identity()
    source = await store.snapshot_source(
        identity.execution_id,
        identity.operation_id,
        identity.step_id,
        "print(1)",
    )
    await store.begin_step_result(identity, source)
    await store.append_step_outputs(
        identity, expected_offset=0, records=(_text_record(),)
    )
    with pytest.raises(ResultStorageError, match="expected offset"):
        await store.append_step_outputs(
            identity, expected_offset=0, records=(_text_record(),)
        )

    result = await store.finalize_step_result(identity, execution_count=1)
    assert result.output_count == 1


@pytest.mark.asyncio
async def test_fencing_generations_use_different_directories(
    tmp_path: Path,
) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    references = []
    for fence in (1, 2):
        identity = _identity(fence=fence)
        source = await store.snapshot_source(
            identity.execution_id,
            identity.operation_id,
            identity.step_id,
            "print(1)",
        )
        await store.begin_step_result(identity, source)
        await store.append_step_outputs(
            identity,
            expected_offset=0,
            records=(_text_record(str(fence)),),
        )
        result = await store.finalize_step_result(
            identity, execution_count=fence
        )
        references.append(result.reference.relative_path)
    assert references[0] != references[1]
    assert all((tmp_path / value).is_file() for value in references)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "relative_path",
    ["../outside.py", "agent/step.py", "executor/executions/../x.py"],
)
async def test_source_reference_stays_below_result_folder(
    tmp_path: Path, relative_path: str
) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    source = await store.snapshot_source(uuid4(), uuid4(), uuid4(), "print(1)")
    invalid = type(source)(
        relative_path=relative_path,
        checksum_sha256=source.checksum_sha256,
        size_bytes=source.size_bytes,
    )
    with pytest.raises(ResultStorageError):
        await store.read_source(invalid)


@pytest.mark.asyncio
async def test_open_result_is_not_resumed_by_another_writer(
    tmp_path: Path,
) -> None:
    identity = _identity()
    first = FilesystemExecutionResultStore(tmp_path)
    source = await first.snapshot_source(
        identity.execution_id,
        identity.operation_id,
        identity.step_id,
        "print(1)",
    )
    await first.begin_step_result(identity, source)
    await first.append_step_outputs(
        identity, expected_offset=0, records=(_text_record("stale\n"),)
    )

    second = FilesystemExecutionResultStore(tmp_path)
    with pytest.raises(ResultStorageError, match="not OPEN"):
        await second.append_step_outputs(
            identity, expected_offset=1, records=(_text_record(),)
        )
    with pytest.raises(ResultStorageError, match="not OPEN"):
        await second.finalize_step_result(identity, execution_count=1)

    # A writer that begins again starts from an empty result.
    await second.begin_step_result(identity, source)
    await second.append_step_outputs(
        identity, expected_offset=0, records=(_text_record("fresh\n"),)
    )
    result = await second.finalize_step_result(identity, execution_count=1)

    manifest = json.loads(
        (tmp_path / result.reference.relative_path).read_bytes()
    )
    assert manifest["output_count"] == 1
    outputs = (tmp_path / result.reference.relative_path).parent / "outputs"
    assert [path.read_text() for path in outputs.iterdir()] == ["fresh\n"]


@pytest.mark.asyncio
async def test_begin_and_seal_repeat_safely_in_one_writer(
    tmp_path: Path,
) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    identity = _identity()
    source = await store.snapshot_source(
        identity.execution_id,
        identity.operation_id,
        identity.step_id,
        "print(1)",
    )
    other = replace(source, checksum_sha256="0" * 64)
    await store.begin_step_result(identity, source)
    await store.append_step_outputs(
        identity, expected_offset=0, records=(_text_record(),)
    )
    await store.begin_step_result(identity, source)
    with pytest.raises(ResultStorageError, match="different source"):
        await store.begin_step_result(identity, other)

    sealed = await store.finalize_step_result(identity, execution_count=1)
    assert sealed.output_count == 1
    assert await store.finalize_step_result(identity, execution_count=1) == (
        sealed
    )
    await store.begin_step_result(identity, source)
    with pytest.raises(ResultStorageError, match="different source"):
        await store.begin_step_result(identity, other)
    with pytest.raises(ResultStorageError, match="conflicts with replay"):
        await store.abort_step_result(identity, reason="late")


@pytest.mark.asyncio
async def test_result_is_synced_only_where_the_sealed_result_needs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    identity = _identity()
    source = await store.snapshot_source(
        identity.execution_id,
        identity.operation_id,
        identity.step_id,
        "print(1)",
    )
    synced: list[str] = []
    fsync = os.fsync

    def record(descriptor: int) -> None:
        path = Path(os.readlink(f"/proc/self/fd/{descriptor}"))
        synced.append(path.as_posix().split("/attempts/")[-1])
        fsync(descriptor)

    monkeypatch.setattr(os, "fsync", record)
    await store.begin_step_result(identity, source)
    assert synced == []
    for offset in range(2):
        await store.append_step_outputs(
            identity, expected_offset=offset, records=(_text_record(),)
        )
    attempt = "40000000-0000-0000-0000-000000000004"
    assert len(synced) == 2
    assert all(
        name.startswith(f"{attempt}/1.partial/outputs/.") for name in synced
    )
    del synced[:]
    await store.finalize_step_result(identity, execution_count=1)
    assert synced == [
        f"{attempt}/1.partial/.manifest.json.{os.getpid()}.tmp",
        f"{attempt}/1.partial/outputs",
        f"{attempt}/1.partial",
        attempt,
    ]


@pytest.mark.asyncio
async def test_sources_of_one_operation_share_a_directory_synced_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[Path] = []
    fsync_directory = sources.fsync_directory

    def record(path: Path) -> None:
        synced.append(path)
        fsync_directory(path)

    monkeypatch.setattr(sources, "fsync_directory", record)
    store = FilesystemExecutionResultStore(tmp_path)
    execution_id, operation_id = uuid4(), uuid4()
    contents = [(uuid4(), f"print({index})") for index in range(20)]

    references = await store.snapshot_sources(
        execution_id, operation_id, contents
    )

    relative = (
        f"executor/executions/{execution_id}/operations/{operation_id}/sources"
    )
    directory = tmp_path / relative
    assert synced == [directory]
    assert [reference.relative_path for reference in references] == [
        f"{relative}/{step_id}.py" for step_id, _ in contents
    ]
    assert [
        await store.read_source(reference) for reference in references
    ] == [content for _, content in contents]
    assert list(directory.glob(".*.tmp")) == []


@pytest.mark.asyncio
async def test_source_snapshot_in_the_earlier_layout_is_still_read(
    tmp_path: Path,
) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    execution_id, step_id = uuid4(), uuid4()
    current = await store.snapshot_source(
        execution_id, uuid4(), step_id, "print(1)"
    )
    earlier = Path(
        f"executor/executions/{execution_id}/sources/{step_id}/source.py"
    )
    (tmp_path / earlier).parent.mkdir(parents=True)
    (tmp_path / earlier).write_text("print(1)")

    assert (
        await store.read_source(
            replace(current, relative_path=earlier.as_posix())
        )
        == "print(1)"
    )


@pytest.mark.asyncio
async def test_sealed_result_is_described_without_reading_it_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    identity = _identity()
    source = await store.snapshot_source(
        identity.execution_id,
        identity.operation_id,
        identity.step_id,
        "print(1)",
    )
    await store.begin_step_result(identity, source)
    await store.append_step_outputs(
        identity, expected_offset=0, records=(_text_record(),)
    )
    reads: list[Path] = []
    read_bytes = Path.read_bytes

    def counted(path: Path) -> bytes:
        reads.append(path)
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", counted)
    sealed = await store.finalize_step_result(identity, execution_count=1)
    assert not reads

    # What it says is what a later reader finds in storage.
    body = read_bytes(tmp_path / sealed.reference.relative_path)
    assert sealed.reference.size_bytes == len(body)
    assert sealed.reference.checksum_sha256 == (
        hashlib.sha256(body).hexdigest()
    )
    assert await store.finalize_step_result(identity, execution_count=1) == (
        sealed
    )
    assert len(reads) == 1


@pytest.mark.asyncio
async def test_source_and_sealed_result_are_read_from_storage_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    identity = _identity()
    source = await store.snapshot_source(
        identity.execution_id,
        identity.operation_id,
        identity.step_id,
        "print(1)",
    )
    await store.begin_step_result(identity, source)
    await store.append_step_outputs(
        identity, expected_offset=0, records=(_text_record("once\n"),)
    )
    result = await store.finalize_step_result(identity, execution_count=1)
    reads: list[Path] = []
    read_bytes = Path.read_bytes

    def counted(path: Path) -> bytes:
        reads.append(path)
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", counted)

    first = await store.read_step_projection(result.reference, cached=True)
    assert await store.read_source(source, cached=True) == "print(1)"
    read_once = list(reads)
    assert read_once
    assert (
        await store.read_step_projection(result.reference, cached=True)
        is first
    )
    assert await store.read_source(source, cached=True) == "print(1)"
    assert reads == read_once

    # A reference with another checksum is not answered from memory.
    with pytest.raises(ResultStorageError):
        await store.read_source(
            replace(source, checksum_sha256="0" * 64), cached=True
        )
    # Without ``cached`` shared storage is always read and checked again.
    (tmp_path / result.reference.relative_path).unlink()
    (tmp_path / source.relative_path).unlink()
    with pytest.raises(FileNotFoundError):
        await store.read_step_projection(result.reference)
    with pytest.raises(FileNotFoundError):
        await store.read_source(source)


def test_read_cache_is_bounded_by_total_and_entry_size() -> None:
    from executor_service.infrastructure.result_storage import _ReadCache

    cache = _ReadCache(limit=10, entry_limit=6)
    cache.put(("a",), "a", 4)
    cache.put(("b",), "b", 4)
    assert cache.get(("a",)) == "a"
    cache.put(("c",), "c", 4)
    assert cache.get(("b",)) is None
    assert cache.get(("a",)) == "a" and cache.get(("c",)) == "c"
    cache.put(("big",), "big", 7)
    assert cache.get(("big",)) is None


def test_read_cache_counts_each_entry_beyond_its_content() -> None:
    from executor_service.infrastructure.result_storage import _ReadCache

    cache = _ReadCache(limit=3000, entry_limit=100, entry_overhead=1000)
    for index in range(10):
        cache.put((index,), "tiny", 4)

    # Content alone is 40 bytes; the keys and objects are what fill it.
    assert [index for index in range(10) if cache.get((index,))] == [8, 9]


async def test_discarding_unsaved_sources_removes_only_their_files(
    tmp_path: Path,
) -> None:
    store = FilesystemExecutionResultStore(tmp_path)
    execution_id, operation_id = uuid4(), uuid4()
    written = await store.snapshot_sources(
        execution_id, operation_id, [(uuid4(), "a = 1"), (uuid4(), "b = 2")]
    )
    lonely_id = uuid4()
    lonely = await store.snapshot_sources(
        lonely_id, uuid4(), [(uuid4(), "c = 3")]
    )
    execution_dir = tmp_path / "executor" / "executions" / str(execution_id)
    # Something another writer put in the same Execution folder.
    other = execution_dir / "operations" / "other.txt"
    other.write_text("keep")

    await store.discard_execution_sources(
        execution_id, [source.relative_path for source in written]
    )
    await store.discard_execution_sources(
        lonely_id, [source.relative_path for source in lonely]
    )

    assert sorted(
        p.relative_to(execution_dir).as_posix()
        for p in execution_dir.rglob("*")
    ) == ["operations", "operations/other.txt"]
    assert not (tmp_path / "executor" / "executions" / str(lonely_id)).exists()


async def test_discarding_unsaved_sources_does_not_follow_links(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    elsewhere = tmp_path / "elsewhere"
    store = FilesystemExecutionResultStore(root)
    execution_id, operation_id = uuid4(), uuid4()
    [source] = await store.snapshot_sources(
        execution_id, operation_id, [(uuid4(), "a = 1")]
    )
    sources = (root / source.relative_path).parent
    shutil.move(sources, elsewhere)
    os.symlink(elsewhere, sources)

    await store.discard_execution_sources(execution_id, [source.relative_path])

    assert [p.name for p in elsewhere.iterdir()] == [
        Path(source.relative_path).name
    ]
    with pytest.raises(ResultStorageError):
        await store.discard_execution_sources(
            execution_id, [f"executor/executions/{uuid4()}/x.py"]
        )

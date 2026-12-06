"""Record kernel executions in journals any Executor replica can follow.

The Jupyter server, not the Executor process, owns the kernel connection.
Each request gets an append-only JSONL journal: a header line and one
numbered line per kernel message for that request. Its numbered terminal
entry is a separate ``.end`` file, written whole and renamed into place, so
an end exists only once the disk accepted all of it.
An Executor that disappears mid-Step loses nothing; its replacement replays
the journal from the start. Code is sent at most once per request ID.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, TextIO
from uuid import UUID, uuid4

from executor_resource_extension.kernel_state import (
    CGROUP_ROOT,
    KernelStateObserver,
    exit_reason,
    memory_limit_events,
)
from executor_resource_extension.kernel_usage import (
    StepUsage,
    StepUsages,
    kernel_pid,
)

COMPLETED = "COMPLETED"
# Expired journals are looked for at most this often, not on every request.
CLEANUP_INTERVAL_SECONDS = 60.0
LOST = "LOST"
OUTPUT_LIMIT = "OUTPUT_LIMIT"


class JournalNotFoundError(LookupError):
    """No journal exists for the request on this server."""


class KernelNotFoundError(LookupError):
    """The kernel is not running on this server."""


class JournalBusyError(RuntimeError):
    """A running execution's journal cannot be deleted."""


class KernelInstanceChangedError(RuntimeError):
    """The kernel process is not the one the caller ran earlier Steps on."""


class _Recording:
    def __init__(self) -> None:
        self.changed = asyncio.Condition()
        self.task: asyncio.Task[None] | None = None
        # Set when the recorder stops, before followers are woken.
        self.done = False


class ExecutionJournals:
    def __init__(
        self,
        root: Path,
        kernel_state: KernelStateObserver,
        *,
        max_bytes: int,
        retention_seconds: float,
        liveness_seconds: float = 5,
        # Below the Executor's Jupyter request timeout (30 s by default), so
        # a slow kernel fails the request before the Executor stops waiting
        # instead of receiving code after it.
        ready_timeout_seconds: float = 20,
        cgroup_root: Path = CGROUP_ROOT,
    ) -> None:
        self._root = root
        self._kernel_state = kernel_state
        self._max_bytes = max_bytes
        self._retention_seconds = retention_seconds
        self._liveness_seconds = liveness_seconds
        self._ready_timeout_seconds = ready_timeout_seconds
        self._cgroup_root = cgroup_root
        # Journals written by an earlier server process can never finish.
        self._server_id = uuid4().hex
        self._recordings: dict[str, _Recording] = {}
        # The terminal entry of each journal this process finished, kept in
        # memory so followers get it even when the disk refused the line.
        self._terminals: dict[str, dict[str, Any]] = {}
        # One ready client per kernel process, kept between requests:
        # opening channels and waiting for the kernel costs far more than
        # the code of a short Step. Keyed by kernel ID, with the process
        # instance it was opened for.
        self._clients: dict[str, tuple[str, Any]] = {}
        self._clients_in_use: set[str] = set()
        self._usages = StepUsages()
        self._next_cleanup = 0.0
        # Journals hold every kernel's output: the server's alone.
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._root.chmod(0o700)

    @classmethod
    def from_environment(
        cls, kernel_state: KernelStateObserver
    ) -> ExecutionJournals:
        return cls(
            Path(
                os.environ.get("EXECUTOR_JOURNAL_DIR")
                or Path(tempfile.gettempdir()) / "executor-journals"
            ),
            kernel_state,
            max_bytes=int(
                os.environ.get("EXECUTOR_JOURNAL_MAX_BYTES", 1 << 30)
            ),
            retention_seconds=float(
                os.environ.get("EXECUTOR_JOURNAL_RETENTION_SECONDS", 86400)
            ),
        )

    async def start(
        self,
        manager: Any,
        kernel_id: str,
        request_id: str,
        code: str,
        expected_instance_id: str | None = None,
    ) -> bool:
        """Send code once; False means the request was already accepted.

        With ``expected_instance_id``, code is sent only to that kernel
        process: a restarted kernel lost the state earlier Steps built.
        """

        path = self._path(request_id)
        if path.exists():
            return False
        if kernel_id not in manager:
            raise KernelNotFoundError(kernel_id)
        self._remove_expired()
        kernel = manager.get_kernel(kernel_id)
        process = getattr(kernel.provisioner, "process", None)
        identity = await self._kernel_state.observe(manager, kernel_id)
        if not identity["alive"]:
            raise KernelNotFoundError(kernel_id)
        instance_id = identity["instance_id"]
        if expected_instance_id is not None and (
            instance_id != expected_instance_id
        ):
            raise KernelInstanceChangedError(kernel_id)
        client, kept = await self._ready_client(
            manager, kernel, kernel_id, instance_id
        )
        try:
            # Waiting for the client gave the kernel time to restart. From
            # here to sending the code nothing awaits, so the process checked
            # now is the one that receives it.
            if (
                kernel_id not in manager
                or manager.get_kernel(kernel_id) is not kernel
                or getattr(kernel.provisioner, "process", None) is not process
            ):
                self._release_client(kernel_id, client, kept, reusable=False)
                raise KernelInstanceChangedError(kernel_id)
            header = _line(
                {
                    "type": "header",
                    "request_id": request_id,
                    "kernel_id": kernel_id,
                    "server_id": self._server_id,
                    "instance_id": instance_id,
                }
            )
            try:
                # The header exists before code is sent: a missing journal
                # always means the kernel never received this request.
                with path.open("x", encoding="utf-8") as journal:
                    journal.write(header)
            except FileExistsError:
                self._release_client(kernel_id, client, kept, reusable=True)
                return False
            except BaseException:
                # A partial header would read as an accepted request.
                with contextlib.suppress(OSError):
                    path.unlink()
                raise
            # No await between the header and the code: a journal always
            # has a recording behind it.
            usage = self._usages.start(kernel_pid(kernel))
            message_id = client.execute(
                code,
                silent=False,
                store_history=True,
                allow_stdin=False,
                stop_on_error=True,
            )
        except KernelInstanceChangedError:
            raise
        except BaseException:
            self._release_client(kernel_id, client, kept, reusable=False)
            raise
        recording = _Recording()
        self._recordings[request_id] = recording
        recording.task = asyncio.create_task(
            self._record(
                manager,
                kernel_id,
                instance_id,
                # Held to read how this process ended once it is replaced.
                getattr(kernel.provisioner, "process", None),
                memory_limit_events(self._cgroup_root),
                usage,
                client,
                kept,
                message_id,
                path,
                len(header.encode("utf-8")),
                recording,
            )
        )
        return True

    def instance_id(self, kernel_id: str, request_id: str) -> str:
        """The kernel process a request was sent to, from its header."""

        instance_id = self._header(kernel_id, request_id).get("instance_id")
        if not isinstance(instance_id, str) or not instance_id:
            raise JournalNotFoundError(request_id)
        return instance_id

    def _header(self, kernel_id: str, request_id: str) -> dict[str, Any]:
        try:
            with self._path(request_id).open("rb") as journal:
                header = json.loads(journal.readline())
        except FileNotFoundError as exc:
            raise JournalNotFoundError(request_id) from exc
        if header["kernel_id"] != kernel_id:
            raise JournalNotFoundError(request_id)
        return header

    async def _ready_client(
        self, manager: Any, kernel: Any, kernel_id: str, instance_id: str
    ) -> tuple[Any, bool]:
        """A client with open channels, and whether it is the kept one."""

        for known in [k for k in self._clients if k not in manager]:
            self._clients.pop(known)[1].stop_channels()
        kept = self._clients.get(kernel_id)
        if kept is not None and kept[0] != instance_id:
            # The kernel process was replaced; its channels are dead.
            if kernel_id not in self._clients_in_use:
                self._clients.pop(kernel_id)[1].stop_channels()
            kept = None
        if kept is not None and kernel_id not in self._clients_in_use:
            self._clients_in_use.add(kernel_id)
            return kept[1], True
        client = kernel.client()
        client.start_channels()
        try:
            await client.wait_for_ready(timeout=self._ready_timeout_seconds)
        except BaseException:
            client.stop_channels()
            raise
        # A request that arrives while the kept client is recording gets
        # a client of its own: two recorders cannot share one.
        if kernel_id in self._clients or kernel_id in self._clients_in_use:
            return client, False
        self._clients[kernel_id] = (instance_id, client)
        self._clients_in_use.add(kernel_id)
        return client, True

    def _release_client(
        self, kernel_id: str, client: Any, kept: bool, *, reusable: bool
    ) -> None:
        if not kept:
            client.stop_channels()
            return
        self._clients_in_use.discard(kernel_id)
        if not reusable:
            current = self._clients.get(kernel_id)
            if current is not None and current[1] is client:
                del self._clients[kernel_id]
            client.stop_channels()

    async def follow(
        self, kernel_id: str, request_id: str, after: int
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield entries after ``after``, a catch-up marker, then live ones."""

        path = self._path(request_id)
        if not path.exists():
            raise JournalNotFoundError(request_id)
        recording = self._recordings.get(request_id)
        # Binary mode keeps tell() an exact byte offset.
        with path.open("rb") as journal:
            header = json.loads(journal.readline())
            if header["kernel_id"] != kernel_id:
                raise JournalNotFoundError(request_id)
            caught_up = False
            last_seq = 0
            while True:
                complete = journal.tell()
                line = journal.readline()
                if line.endswith(b"\n"):
                    entry = json.loads(line)
                    last_seq = entry["seq"]
                    if last_seq > after:
                        yield entry
                    continue
                # A line without its newline is still being written, or was
                # cut short by a failed write: read it again later.
                journal.seek(complete)
                if recording is None or recording.done:
                    # Nothing writes the journal any more: it is complete.
                    terminal = self._end(path, header, last_seq)
                    if terminal["seq"] > after:
                        yield terminal
                    if not caught_up:
                        yield _caught_up(terminal["seq"], finished=True)
                    return
                if not caught_up:
                    caught_up = True
                    yield _caught_up(last_seq, finished=False)
                async with recording.changed:
                    if (
                        not recording.done
                        and journal.tell() == path.stat().st_size
                    ):
                        await recording.changed.wait()

    def delete(self, kernel_id: str, request_id: str) -> None:
        path = self._path(request_id)
        if request_id in self._recordings:
            raise JournalBusyError(request_id)
        with contextlib.suppress(FileNotFoundError):
            with path.open("rb") as journal:
                if json.loads(journal.readline())["kernel_id"] != kernel_id:
                    raise JournalNotFoundError(request_id)
            path.unlink()
        _remove_end(path)
        self._terminals.pop(path.stem, None)

    def _path(self, request_id: str) -> Path:
        return self._root / f"{UUID(request_id)}.jsonl"

    def _end(
        self, path: Path, header: dict[str, Any], last_seq: int
    ) -> dict[str, Any]:
        """The journal's end: as this process recorded it, as the disk
        holds it, or LOST when the recorder left none.

        Code is never sent again.
        """

        terminal = self._terminals.get(path.stem)
        if terminal is None:
            terminal = _read_end(path)
        if terminal is None or terminal["seq"] != last_seq + 1:
            terminal = _terminal(
                last_seq + 1,
                LOST,
                "The Jupyter server restarted during execution."
                if header["server_id"] != self._server_id
                else "Kernel execution recording stopped.",
            )
            # LOST needs no durability: a missing end reads as LOST too.
            with contextlib.suppress(OSError):
                _write_end(path, terminal, durable=False)
        self._terminals[path.stem] = terminal
        return terminal

    async def _record(
        self,
        manager: Any,
        kernel_id: str,
        instance_id: str,
        process: Any,
        memory_events_before: int | None,
        usage: StepUsage,
        client: Any,
        kept: bool,
        message_id: str,
        path: Path,
        size: int,
        recording: _Recording,
    ) -> None:
        seq = 0
        reply_received = idle_received = False
        # Only a request that ran to its idle status leaves the channels
        # in a state the next request can use.
        completed = False
        ended = False
        journal = None

        async def append(entry: dict[str, Any]) -> None:
            nonlocal seq, size
            line = _line({"seq": seq + 1, **entry})
            if journal is None:
                raise RuntimeError("The journal is not open.")
            journal.write(line)
            journal.flush()
            seq += 1
            size += len(line.encode("utf-8"))
            async with recording.changed:
                recording.changed.notify_all()

        async def finish(entry: dict[str, Any]) -> None:
            """Write the end durably, off the event loop.

            Followers see it only after the recorder stops, so an end the
            disk refused is never shown, here or after a restart.
            """

            nonlocal ended, journal
            if journal is None:
                raise RuntimeError("The journal is not open.")
            body, journal = journal, None
            terminal = {"seq": seq + 1, **entry}
            job = asyncio.ensure_future(
                asyncio.to_thread(_finish_journal, body, path, terminal)
            )
            try:
                await asyncio.shield(job)
            except asyncio.CancelledError:
                # The write may still land: settle it before deciding.
                with contextlib.suppress(Exception):
                    await job
                if (
                    job.done()
                    and not job.cancelled()
                    and job.exception() is None
                ):
                    self._terminals[request_id] = terminal
                    ended = True
                raise
            self._terminals[request_id] = terminal
            ended = True

        def stopped(message: str) -> None:
            if ended:
                return
            terminal = _terminal(seq + 1, LOST, message)
            self._terminals[request_id] = terminal
            with contextlib.suppress(OSError):
                _write_end(path, terminal, durable=False)

        async def lost_kernel() -> bool:
            current = await self._kernel_state.observe(manager, kernel_id)
            if current["instance_id"] == instance_id:
                return False
            await finish(
                _terminal_entry(
                    LOST,
                    "The kernel process stopped or restarted "
                    "during execution."
                    + exit_reason(
                        process,
                        memory_events_before,
                        memory_limit_events(self._cgroup_root),
                    ),
                )
            )
            return True

        request_id = path.stem
        iopub = asyncio.ensure_future(client.get_iopub_msg())
        shell = asyncio.ensure_future(client.get_shell_msg())
        next_check = time.monotonic() + self._liveness_seconds
        try:
            # One handle for the whole recording; flush makes each whole
            # line visible to followers.
            journal = path.open("a", encoding="utf-8")
            while not (reply_received and idle_received):
                done, _ = await asyncio.wait(
                    {iopub, shell},
                    timeout=self._liveness_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                # Messages for other requests must not postpone the check.
                if not done or time.monotonic() >= next_check:
                    next_check = time.monotonic() + self._liveness_seconds
                    if await lost_kernel():
                        return
                if not done:
                    continue
                for future, channel in ((shell, "shell"), (iopub, "iopub")):
                    if future not in done:
                        continue
                    message = future.result()
                    if channel == "shell":
                        shell = asyncio.ensure_future(client.get_shell_msg())
                    else:
                        iopub = asyncio.ensure_future(client.get_iopub_msg())
                    if message["parent_header"].get("msg_id") != message_id:
                        continue
                    msg_type = message["header"]["msg_type"]
                    content = message["content"]
                    if channel == "shell" and msg_type == "execute_reply":
                        reply_received = True
                    elif msg_type == "status":
                        idle_received = content["execution_state"] == "idle"
                        continue
                    if size > self._max_bytes:
                        await finish(
                            _terminal_entry(
                                OUTPUT_LIMIT,
                                f"Execution output exceeded the "
                                f"{self._max_bytes}-byte journal limit.",
                            )
                        )
                        return
                    await append(
                        {
                            "type": "message",
                            "channel": channel,
                            "msg_type": msg_type,
                            "content": content,
                        }
                    )
            # The reply came from the process the code was sent to, but a
            # restart since then leaves nothing for the next Step to use.
            if await lost_kernel():
                return
            await finish(
                _terminal_entry(
                    COMPLETED, usage=await asyncio.to_thread(usage.finish)
                )
            )
            completed = True
        except asyncio.CancelledError:
            # The server is stopping: end the journal so followers return.
            stopped("Kernel execution recording stopped.")
            raise
        except Exception as exc:
            stopped(
                f"Kernel execution recording failed: {type(exc).__name__}."
            )
        finally:
            if journal is not None:
                with contextlib.suppress(OSError, ValueError):
                    journal.close()
            iopub.cancel()
            shell.cancel()
            self._release_client(kernel_id, client, kept, reusable=completed)
            self._recordings.pop(request_id, None)
            recording.done = True
            async with recording.changed:
                recording.changed.notify_all()

    def _remove_expired(self) -> None:
        if time.monotonic() < self._next_cleanup:
            return
        self._next_cleanup = time.monotonic() + CLEANUP_INTERVAL_SECONDS
        cutoff = time.time() - self._retention_seconds
        for path in self._root.glob("*.jsonl"):
            if path.stem in self._recordings:
                continue
            with contextlib.suppress(FileNotFoundError):
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    _remove_end(path)
                    self._terminals.pop(path.stem, None)


def _end_path(path: Path) -> Path:
    return path.with_suffix(".end")


def _finish_journal(
    body: TextIO, path: Path, terminal: dict[str, Any]
) -> None:
    # A delayed write error can surface at fsync or close.
    try:
        body.flush()
        os.fsync(body.fileno())
    finally:
        body.close()
    _write_end(path, terminal, durable=True)


def _write_end(path: Path, terminal: dict[str, Any], *, durable: bool) -> None:
    """Write the end beside the journal; it appears whole or not at all."""

    end = _end_path(path)
    partial = end.with_suffix(".end-partial")
    with partial.open("w", encoding="utf-8") as handle:
        handle.write(_line(terminal))
        if durable:
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(partial, end)


def _read_end(path: Path) -> dict[str, Any] | None:
    try:
        terminal = json.loads(_end_path(path).read_bytes())
    except (FileNotFoundError, ValueError):
        return None
    return terminal if isinstance(terminal, dict) else None


def _remove_end(path: Path) -> None:
    end = _end_path(path)
    for leftover in (end, end.with_suffix(".end-partial")):
        with contextlib.suppress(FileNotFoundError):
            leftover.unlink()


def _line(entry: dict[str, Any]) -> str:
    return json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"


def _terminal_entry(
    state: str,
    message: str | None = None,
    *,
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    entry = {"type": "terminal", "state": state, "message": message}
    if usage is not None:
        entry["usage"] = usage
    return entry


def _terminal(seq: int, state: str, message: str) -> dict[str, Any]:
    return {"seq": seq, **_terminal_entry(state, message)}


def _caught_up(seq: int, *, finished: bool) -> dict[str, Any]:
    return {"type": "caught_up", "seq": seq, "finished": finished}

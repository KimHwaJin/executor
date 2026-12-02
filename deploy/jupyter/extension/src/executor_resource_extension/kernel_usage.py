"""Measure kernels from /proc without running code in them.

Kernels are child processes of this server inside one container, so a cgroup
cannot tell them apart. A kernel here is its provisioner's process and every
process below it that is still running. Memory is resident set size (RSS),
the measure Linux keeps a peak of; pages shared by forked children count once
per process, so a kernel with children reads high, never low.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any
from weakref import WeakSet

PROC_ROOT = Path("/proc")
_CLOCK_TICKS = os.sysconf("SC_CLK_TCK")


def kernel_pid(kernel: Any) -> int | None:
    process = getattr(kernel.provisioner, "process", None)
    pid = getattr(process, "pid", None)
    return pid if isinstance(pid, int) else None


def kernel_usages(
    pids: Mapping[str, int | None], proc: Path = PROC_ROOT
) -> dict[str, dict[str, Any]]:
    """Current memory and CPU of each kernel, from one scan of /proc."""

    processes = _processes(proc)
    children = _children(processes)
    usages = {}
    for kernel_id, pid in pids.items():
        tree = _tree(pid, processes, children)
        rss = [_memory(proc, member)[0] for member in tree]
        usages[kernel_id] = {
            "process_count": len(tree) or None,
            "memory_bytes": _total(rss),
            "cpu_seconds": _cpu_seconds(processes, tree),
        }
    return usages


class StepUsage:
    """Peak memory and CPU time of one kernel from creation to finish().

    Linux keeps one peak (VmHWM) per process for its whole life; resetting
    it needs Linux 4.0. So a peak that rose during the Step is the Step's,
    and a process whose peak did not rise reports its highest RSS seen:
    at creation, at each sample() and at finish().
    """

    def __init__(self, pid: int | None, proc: Path = PROC_ROOT) -> None:
        self._pid = pid
        self._proc = proc
        self._peak_before: dict[int, int | None] = {}
        self._highest_rss: dict[int, int] = {}
        processes = _processes(proc)
        tree = _tree(pid, processes, _children(processes))
        self._cpu_before = _cpu_seconds(processes, tree)
        for member in tree:
            rss, self._peak_before[member] = _memory(proc, member)
            self._see(member, rss)

    def sample(
        self,
        processes: Mapping[int, tuple[int, int]],
        children: Mapping[int, list[int]],
    ) -> None:
        for member in _tree(self._pid, processes, children):
            self._see(member, _memory(self._proc, member)[0])

    def finish(self) -> dict[str, Any]:
        processes = _processes(self._proc)
        tree = _tree(self._pid, processes, _children(processes))
        peaks: list[int | None] = []
        for member in tree:
            rss, peak = _memory(self._proc, member)
            self._see(member, rss)
            # A child started during the Step has spent its whole life in it.
            before = self._peak_before.get(member, 0)
            rose = peak is not None and before is not None and peak > before
            peaks.append(peak if rose else self._highest_rss.get(member))
        cpu_after = _cpu_seconds(processes, tree)
        return {
            # Processes that ended during the Step take their peak with them.
            "peak_memory_bytes": _total(peaks),
            # A child moving out of the tree takes its time with it.
            "cpu_seconds": (
                round(max(0.0, cpu_after - self._cpu_before), 3)
                if cpu_after is not None and self._cpu_before is not None
                else None
            ),
        }

    def _see(self, pid: int, rss: int | None) -> None:
        if rss is not None and rss > self._highest_rss.get(pid, 0):
            self._highest_rss[pid] = rss


class StepUsages:
    """Measure running Steps, sampling all of them from one /proc scan."""

    def __init__(
        self, proc: Path = PROC_ROOT, interval_seconds: float = 1.0
    ) -> None:
        self._proc = proc
        self._interval_seconds = interval_seconds
        # Weak: a Step is sampled for as long as its recording holds it.
        self._running: WeakSet[StepUsage] = WeakSet()
        self._sampling: asyncio.Task[None] | None = None

    def start(self, pid: int | None) -> StepUsage:
        usage = StepUsage(pid, self._proc)
        self._running.add(usage)
        if self._sampling is None:
            self._sampling = asyncio.create_task(self._sample())
        return usage

    async def _sample(self) -> None:
        try:
            pause = self._interval_seconds
            while True:
                await asyncio.sleep(pause)
                if not self._running:
                    return
                started = time.monotonic()
                await asyncio.to_thread(self._scan, tuple(self._running))
                # A crowded /proc is scanned less often: sampling stays
                # under about 1% of one CPU.
                pause = max(
                    self._interval_seconds,
                    100 * (time.monotonic() - started),
                )
        finally:
            self._sampling = None

    def _scan(self, usages: tuple[StepUsage, ...]) -> None:
        processes = _processes(self._proc)
        children = _children(processes)
        for usage in usages:
            usage.sample(processes, children)


def _processes(proc: Path) -> dict[int, tuple[int, int]]:
    """Each PID's parent and CPU ticks, its reaped children included."""

    processes = {}
    try:
        entries = list(proc.iterdir())
    except OSError:
        return processes
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            # The command name may hold spaces and parentheses.
            fields = (entry / "stat").read_text().rpartition(")")[2].split()
            processes[int(entry.name)] = (
                int(fields[1]),
                sum(int(value) for value in fields[11:15]),
            )
        except (OSError, ValueError, IndexError):
            continue
    return processes


def _children(
    processes: Mapping[int, tuple[int, int]],
) -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    for child, (parent, _ticks) in processes.items():
        children.setdefault(parent, []).append(child)
    return children


def _tree(
    pid: int | None,
    processes: Mapping[int, tuple[int, int]],
    children: Mapping[int, list[int]],
) -> list[int]:
    if pid is None or pid not in processes:
        return []
    tree, pending = [], [pid]
    while pending:
        current = pending.pop()
        tree.append(current)
        pending.extend(children.get(current, ()))
    return tree


def _cpu_seconds(
    processes: Mapping[int, tuple[int, int]], tree: Iterable[int]
) -> float | None:
    members = list(tree)
    if not members:
        return None
    return round(sum(processes[pid][1] for pid in members) / _CLOCK_TICKS, 3)


def _memory(proc: Path, pid: int) -> tuple[int | None, int | None]:
    """A process's RSS now and its peak RSS, in bytes."""

    found: dict[str, int] = {}
    try:
        for line in (proc / str(pid) / "status").read_text().splitlines():
            if line.startswith(("VmRSS:", "VmHWM:")):
                found[line[:5]] = int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return found.get("VmRSS"), found.get("VmHWM")


def _total(values: list[int | None]) -> int | None:
    # A process that ended between the scan and the read left nothing to count.
    present = [value for value in values if value is not None]
    return sum(present) if present else None

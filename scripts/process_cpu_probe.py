"""Show which processes in a Pod use the CPU, where the image has no ps or top.

A Jupyter server and an Executor each do all their work in one Python
process, which tops out near one core whatever the Pod's limit is. The
Pod's total hides that: a server at 100% in a ten-core Pod reads as 10%.
This reads /proc twice, SECONDS apart, and prints the busiest processes
(100% is one core) and how often the Pod was throttled at its CPU limit
in between.

    python scripts/process_cpu_probe.py [SECONDS=5] [ROWS=5]

    kubectl exec -i <pod> -- python3 - 10 < scripts/process_cpu_probe.py

Only the standard library is used, so the file can be piped into any
Python. Run it while the load is on.
"""

import os
import sys
import time

# cgroup v2, then v1.
_CPU_STAT_FILES = ("/sys/fs/cgroup/cpu.stat", "/sys/fs/cgroup/cpu/cpu.stat")


def _process_ticks() -> dict[str, int]:
    """CPU ticks (user + system) each running process has used so far."""
    ticks: dict[str, int] = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/stat") as handle:
                # The command name may hold spaces; fields resume after it.
                fields = handle.read().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue  # the process ended
        ticks[pid] = int(fields[11]) + int(fields[12])
    return ticks


def _command(pid: str) -> str:
    try:
        with open(f"/proc/{pid}/cmdline") as handle:
            return handle.read().replace("\0", " ").strip()[:100] or "?"
    except OSError:
        return "?"


def _throttling() -> dict[str, int]:
    for path in _CPU_STAT_FILES:
        try:
            with open(path) as handle:
                return {
                    key: int(value)
                    for key, value in (line.split() for line in handle)
                }
        except (OSError, ValueError):
            continue
    return {}


def main() -> None:
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 5
    rows = int(sys.argv[2]) if len(sys.argv) > 2 else 5
    ticks_before, throttling_before = _process_ticks(), _throttling()
    started = time.monotonic()
    time.sleep(seconds)
    elapsed = time.monotonic() - started
    ticks_after, throttling_after = _process_ticks(), _throttling()

    per_second = os.sysconf("SC_CLK_TCK")
    usage = sorted(
        (
            (after - ticks_before[pid]) / per_second / elapsed * 100,
            pid,
        )
        for pid, after in ticks_after.items()
        if pid in ticks_before
    )
    print(f"{elapsed:.1f}s, 100% = one core")
    for percent, pid in reversed(usage[-rows:]):
        print(f"{percent:6.1f}%  pid {pid:<7} {_command(pid)}")
    print(f"{sum(percent for percent, _ in usage):6.1f}%  all processes")

    periods = throttling_after.get("nr_periods", 0) - throttling_before.get(
        "nr_periods", 0
    )
    throttled = throttling_after.get(
        "nr_throttled", 0
    ) - throttling_before.get("nr_throttled", 0)
    if periods:
        print(
            f"throttled in {throttled} of {periods} CPU periods"
            f" ({throttled / periods * 100:.0f}%)"
        )
    else:
        print("throttling: no CPU limit, or cpu.stat was not found")


if __name__ == "__main__":
    main()

"""Check that a volume can keep each user's files from other UIDs.

Run it as root in a throwaway Pod that mounts the Jupyter volume. It makes
a folder of its own there, gives it to one UID with mode 0700, and checks
that the owner can write it, another UID cannot read or list it, and root
still can. That is what per-user kernel UIDs need from the platform and
the storage. The folder is removed at the end.

    python scripts/uid_isolation_probe.py DIRECTORY

    python - /workspace/jupyter < scripts/uid_isolation_probe.py

Only the standard library is used, so the file can be piped into any
Python.
"""

import os
import shutil
import subprocess
import sys
import uuid

# In the range Executor numbers users from (100000 + n), so a platform
# that maps only low UIDs into the container fails here too.
OWNER = 100_001
OTHER = 100_002


def _as_uid(uid: int, code: str) -> str:
    done = subprocess.run(
        [sys.executable, "-c", code],
        user=uid,
        group=uid,
        extra_groups=[],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode:
        raise PermissionError(done.stderr.strip().splitlines()[-1])
    return done.stdout.strip()


def main() -> None:
    root = sys.argv[1]
    folder = os.path.join(root, f".uid-probe-{uuid.uuid4().hex[:8]}")
    home = os.path.join(folder, "user")
    file = os.path.join(home, "a")
    read = f"print(open({file!r}).read())"
    # (label, action, whether it must succeed, the result it must give)
    checks = [
        ("root chown", lambda: os.chown(home, OWNER, OWNER), True, None),
        ("root chmod 0700", lambda: os.chmod(home, 0o700), True, None),
        (
            "stored owner and mode",
            lambda: (
                f"{os.stat(home).st_uid} {os.stat(home).st_mode & 0o777:o}"
            ),
            True,
            f"{OWNER} 700",
        ),
        (
            "owner writes",
            lambda: _as_uid(OWNER, f"open({file!r}, 'w').write('x')"),
            True,
            None,
        ),
        (
            "stored file owner",
            lambda: str(os.stat(file).st_uid),
            True,
            str(OWNER),
        ),
        ("other UID reads", lambda: _as_uid(OTHER, read), False, None),
        (
            "other UID lists",
            lambda: _as_uid(OTHER, f"import os; print(os.listdir({home!r}))"),
            False,
            None,
        ),
        ("root reads", lambda: open(file).read(), True, "x"),
    ]

    capabilities = "unknown"
    with open("/proc/self/status") as status:
        for line in status:
            if line.startswith("CapEff:"):
                capabilities = line.split()[1]
    print(f"uid {os.getuid()}  gid {os.getgid()}  CapEff {capabilities}")
    if os.getuid() != 0:
        sys.exit("FAIL  not root: this Pod cannot switch a kernel's UID.")

    os.makedirs(home)
    failures = 0
    try:
        for label, action, must_succeed, expected in checks:
            try:
                result, error = action(), None
            except OSError as exc:
                result, error = None, exc
            passed = (error is None) == must_succeed and (
                expected is None or result == expected
            )
            failures += not passed
            detail = (
                f"refused: {error}"
                if error is not None
                else (result or "done")
            )
            print(f"{'OK  ' if passed else 'FAIL'}  {label:<22} {detail}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if failures:
        sys.exit(f"FAIL  {failures} of {len(checks)} checks failed.")
    print("PASS  this volume isolates UIDs and root keeps access.")


if __name__ == "__main__":
    main()

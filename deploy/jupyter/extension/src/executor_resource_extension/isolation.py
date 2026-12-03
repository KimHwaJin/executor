"""What a root Jupyter server checks and locks before it serves a volume.

Keeping users apart by UID works only on storage that stores each UID and
enforces it. A volume that maps every caller to one account would run
everything and isolate nothing, so the server proves it at start and
refuses to start otherwise.
"""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
from pathlib import Path

from executor_resource_extension.storage import MIN_USER_UID

# Below every UID Executor assigns, and never a system account.
_OWNER_UID = MIN_USER_UID - 2
_OTHER_UID = MIN_USER_UID - 1


class VolumeIsolationError(RuntimeError):
    pass


def verify_volume_isolation(root: str | Path) -> None:
    """Fail unless ``root`` keeps one UID's 0700 folder from another UID."""

    folder = Path(tempfile.mkdtemp(prefix=".isolation-check-", dir=root))
    try:
        private = folder / "user"
        private.mkdir()
        os.chown(private, _OWNER_UID, _OWNER_UID)
        os.chmod(private, 0o700)
        (private / "file").write_bytes(b"x")
        info = private.stat()
        if (info.st_uid, stat.S_IMODE(info.st_mode)) != (_OWNER_UID, 0o700):
            raise VolumeIsolationError(
                f"{root} does not store a folder's owner and mode."
            )
        os.chmod(folder, 0o711)
        if _can_list(private, _OTHER_UID):
            raise VolumeIsolationError(
                f"{root} lets one UID read another UID's private folder."
            )
        if not _can_list(private, _OWNER_UID):
            raise VolumeIsolationError(
                f"{root} keeps a UID out of its own folder."
            )
    except OSError as exc:
        raise VolumeIsolationError(
            f"{root} refused root an ownership change: {exc}"
        ) from exc
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def lock_unowned_folders(root: str | Path, pattern: str) -> None:
    """Close the folders matching ``pattern`` that no user UID owns yet.

    Folders written before users had UIDs of their own are readable by
    everyone. Their owners get them back at their next Execution; until
    then only the server reads them.
    """

    for path in Path(root).glob(pattern):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode) and info.st_uid < MIN_USER_UID:
            os.chmod(path, 0o700)


def _can_list(path: Path, uid: int) -> bool:
    child = os.fork()
    if child == 0:
        try:
            os.setgroups([])
            os.setgid(uid)
            os.setuid(uid)
            os.listdir(path)
        except BaseException:
            os._exit(1)
        os._exit(0)
    return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0

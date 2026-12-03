"""Start each kernel as the user who owns its working directory.

Executor gives a workspace to its user's UID before it starts a kernel
there, so the directory's owner says whose code the kernel runs. A root
server drops the kernel to that UID: the kernel then reads only that
user's folder, and neither the server's memory nor another kernel's
connection key. Any other server starts kernels as itself, as Jupyter
does by default.
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from jupyter_client.provisioning import (  # ty: ignore[unresolved-import]
    LocalProvisioner,
)

from executor_resource_extension.storage import (
    MIN_USER_UID,
    RuntimeStorage,
    StoragePathError,
)

# Root-owned and closed to listing; each entry belongs to one kernel's UID.
KERNEL_ROOT = Path(tempfile.gettempdir()) / "executor-kernels"


class UserKernelProvisioner(LocalProvisioner):
    _directory: int | None = None

    async def pre_launch(self, **kwargs: Any) -> dict[str, Any]:
        if os.geteuid() != 0:
            return await super().pre_launch(**kwargs)
        manager = self.parent
        root = Path(manager.parent.root_dir)
        try:
            # Not resolved, and opened without following a link: the path
            # may have been swapped for a link into another user's folder
            # since Executor prepared it.
            relative = Path(kwargs["cwd"]).relative_to(root)
            self._directory = RuntimeStorage(root).open_directory(
                relative.as_posix()
            )
        except (KeyError, ValueError, OSError) as exc:
            raise RuntimeError(
                "A kernel starts only in a prepared workspace."
            ) from exc
        uid = os.fstat(self._directory).st_uid
        if uid < MIN_USER_UID:
            self._close_directory()
            raise RuntimeError(
                "A kernel starts only in a workspace that belongs to a user."
            )
        connections = _private_directory(KERNEL_ROOT / "connections", 0o711)
        home = _private_directory(KERNEL_ROOT / "homes", 0o711) / str(uid)
        _private_directory(home, 0o700, uid)
        manager.connection_file = str(
            connections / f"kernel-{self.kernel_id}.json"
        )
        kwargs = await super().pre_launch(**kwargs)
        os.chown(manager.connection_file, uid, uid, follow_symlinks=False)
        kwargs["env"] = {
            **kwargs["env"],
            "HOME": str(home),
            # Temporary files stay out of the /tmp that all kernels share.
            "TMPDIR": str(home),
            "USER": "jovyan",
            "LOGNAME": "jovyan",
        }
        # The directory that was checked, not the path it was found at.
        kwargs["cwd"] = f"/proc/{os.getpid()}/fd/{self._directory}"
        kwargs["user"] = kwargs["group"] = uid
        kwargs["extra_groups"] = []
        return kwargs

    async def launch_kernel(self, cmd: list[str], **kwargs: Any) -> Any:
        try:
            return await super().launch_kernel(cmd, **kwargs)
        finally:
            self._close_directory()

    def _close_directory(self) -> None:
        if self._directory is not None:
            os.close(self._directory)
            self._directory = None


def _private_directory(path: Path, mode: int, uid: int = 0) -> Path:
    """Create ``path`` for ``uid``, or check that nobody else made it."""

    try:
        path.mkdir(mode=mode, parents=uid == 0)
        os.chown(path, uid, uid, follow_symlinks=False)
        path.chmod(mode)
    except FileExistsError:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid:
            raise StoragePathError(
                f"{path} exists and does not belong to UID {uid}."
            ) from None
    return path

"""Files on the Jupyter volume, reached without following a symbolic link.

User code owns its workspace and can put a link anywhere in it, so every
path is walked one directory at a time from the root with ``O_NOFOLLOW``
and the file is used through the descriptor that walk opened. A path that
crosses a link is refused, also when the link appears after a check.

A server running as root also keeps users apart: each user's folder
belongs to that user's UID alone (mode 0700), and what the server creates
in it takes that UID. Any other server leaves ownership as it is.
"""

from __future__ import annotations

import errno
import hashlib
import json
import mimetypes
import os
import secrets
import stat
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, BinaryIO

ARTIFACT_DIRECTORIES = (
    "plots",
    "models",
    "metrics",
    "reports",
    "logs",
    "other",
)
# Only root can give a file away, so only a root server keeps users apart.
_ISOLATES = os.geteuid() == 0
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_LINK_ERRORS = frozenset({errno.ELOOP, errno.ENOTDIR, errno.EMLINK})
# Executor numbers users from here up; anything lower is a system account
# or the UID that older releases ran every kernel under.
MIN_USER_UID = 100_000


class StoragePathError(ValueError):
    pass


class RuntimeStorage:
    def __init__(self, root_dir: str | Path) -> None:
        self._root = Path(root_dir).resolve()

    def prepare_workspace(
        self, workspace_path: str, owner_path: str, owner_uid: int
    ) -> dict[str, str]:
        """Create the workspace inside its user's folder.

        As root, the folder at ``owner_path`` and the workspace in it are
        given to ``owner_uid``, the folder is closed to everyone else, and
        the folders above it can be passed through but not listed.
        """

        workspace = _parts(workspace_path)
        owner = _parts(owner_path)
        if workspace[: len(owner)] != owner or workspace == owner:
            raise StoragePathError("Workspace must be inside its owner path.")
        if type(owner_uid) is not int or owner_uid < MIN_USER_UID:
            raise StoragePathError(
                f"Owner UID must be an integer of {MIN_USER_UID} or more."
            )
        for relative in (
            "notebooks",
            "reports",
            *(f"artifacts/{name}" for name in ARTIFACT_DIRECTORIES),
        ):
            os.close(
                self._walk(
                    (*workspace, *relative.split("/")),
                    create=True,
                    owner=(len(owner), owner_uid),
                )
            )
        return {
            "workspace_path": "/".join(workspace),
            "notebook_path": "/".join(
                (*workspace, "notebooks", "execution.ipynb")
            ),
        }

    def snapshot(self, workspace_path: str) -> dict[str, Any]:
        workspace = _parts(workspace_path)
        files: list[tuple[tuple[str, ...], os.stat_result]] = []
        with self._directory(workspace) as directory:
            with suppress(FileNotFoundError, StoragePathError):
                _collect_files(directory, (*workspace, "artifacts"), files)
        manifest = (*workspace, "artifacts", "manifest.jsonl")
        return {
            "files": [
                {
                    "path": _checked("/".join(path)),
                    "size_bytes": info.st_size,
                    "modified_ns": info.st_mtime_ns,
                }
                for path, info in sorted(files, key=lambda item: item[0])
                if path != manifest
            ],
            "manifest_size": next(
                (info.st_size for path, info in files if path == manifest), 0
            ),
        }

    def snapshot_with_manifest(
        self, workspace_path: str, start: int
    ) -> dict[str, Any]:
        # Keep the original read order, including truncation handling.
        manifest = self.read_manifest(workspace_path, start)
        return {
            **self.snapshot(workspace_path),
            "manifest": manifest["content"],
        }

    def prepare_notebook(
        self,
        *,
        workspace_path: str,
        execution_id: str,
        runtime_profile: str,
        cells: object,
    ) -> dict[str, Any]:
        workspace = _parts(workspace_path)
        if not isinstance(cells, list) or not cells:
            raise StoragePathError("Notebook cells must be a non-empty array.")
        notebook_cells: list[dict[str, Any]] = []
        for item in cells:
            if not isinstance(item, dict):
                raise StoragePathError("Notebook cell must be an object.")
            sequence = item.get("sequence")
            operation_id = item.get("operation_id")
            step_id = item.get("step_id")
            source = item.get("source")
            if (
                type(sequence) is not int
                or sequence < 0
                or not isinstance(operation_id, str)
                or not operation_id
                or not isinstance(step_id, str)
                or not step_id
                or not isinstance(source, str)
                or not source.strip()
            ):
                raise StoragePathError("Notebook cell contract is invalid.")
            notebook_cells.append(
                {
                    "cell_type": "code",
                    "execution_count": None,
                    "id": hashlib.sha256(
                        f"{execution_id}:{step_id}".encode()
                    ).hexdigest()[:16],
                    "metadata": {
                        "executor": {
                            "operation_id": operation_id,
                            "sequence": sequence,
                            "step_id": step_id,
                        }
                    },
                    "outputs": [],
                    "source": source,
                }
            )
        notebook_cells.sort(
            key=lambda value: value["metadata"]["executor"]["sequence"]
        )
        notebook = {
            "cells": notebook_cells,
            "metadata": {
                "executor": {"execution_id": execution_id},
                "kernelspec": {
                    "display_name": runtime_profile,
                    "language": "python",
                    "name": runtime_profile,
                },
                "language_info": {"name": "python"},
            },
            "nbformat": 4,
            "nbformat_minor": 5,
        }
        notebook_path = "/".join((*workspace, "notebooks", "execution.ipynb"))
        body = _json_body(notebook)
        modified = self._write(notebook_path, body, create_parents=True)
        return {
            "notebook_path": notebook_path,
            "size_bytes": len(body),
            "modified_ns": modified,
            "checksum_sha256": hashlib.sha256(body).hexdigest(),
            "prepared_cell_count": len(notebook_cells),
            "total_cell_count": len(notebook_cells),
        }

    def project_notebook(
        self, *, notebook_path: str, notebook: object
    ) -> dict[str, Any]:
        if _parts(notebook_path)[-2:] != ("notebooks", "execution.ipynb"):
            raise StoragePathError(
                "Notebook projection path must target notebooks/execution.ipynb."
            )
        if not isinstance(notebook, dict):
            raise StoragePathError("Notebook projection must be an object.")
        cells = notebook.get("cells")
        if (
            not isinstance(cells, list)
            or notebook.get("nbformat") != 4
            or not isinstance(notebook.get("metadata"), dict)
        ):
            raise StoragePathError("Notebook projection contract is invalid.")
        body = _json_body(notebook)
        modified = self._write(notebook_path, body)
        return {
            "notebook_path": notebook_path,
            "size_bytes": len(body),
            "modified_ns": modified,
            "cell_count": len(cells),
            "checksum_sha256": hashlib.sha256(body).hexdigest(),
        }

    def read_notebook(self, notebook_path: str) -> dict[str, Any]:
        with self.open_file(notebook_path) as handle:
            try:
                notebook = json.load(handle)
            except ValueError as exc:
                raise StoragePathError("Notebook is not valid JSON.") from exc
        if not isinstance(notebook, dict):
            raise StoragePathError("Notebook must be a JSON object.")
        return {"notebook": notebook}

    def write_text(self, path: str, content: str) -> dict[str, str]:
        self._write(path, content.encode("utf-8"))
        return {"path": path}

    def delete_files(self, paths: list[str]) -> dict[str, int]:
        """Remove regular files; one already gone counts as missing."""

        if not isinstance(paths, list) or not all(
            isinstance(path, str) for path in paths
        ):
            raise StoragePathError("Paths must be a list of strings.")
        deleted = missing = 0
        for path in paths:
            *parents, name = _parts(path)
            try:
                with self._directory(parents) as directory:
                    info = os.stat(
                        name, dir_fd=directory, follow_symlinks=False
                    )
                    if stat.S_ISDIR(info.st_mode):
                        raise StoragePathError("Path is not a file.")
                    os.unlink(name, dir_fd=directory)
            except FileNotFoundError:
                missing += 1
            else:
                deleted += 1
        return {"deleted": deleted, "missing": missing}

    def delete_workspace(self, workspace_path: str) -> dict[str, bool]:
        """Remove one Execution's workspace and everything in it.

        Only a folder directly inside an ``executions`` folder is accepted,
        so a wrong path cannot take a session, a project or a user.
        """

        *parents, name = _parts(workspace_path)
        if len(parents) < 2 or parents[-1] != "executions":
            raise StoragePathError(
                "Workspace must be a folder inside an 'executions' folder."
            )
        try:
            with self._directory(parents) as directory:
                _remove_tree(directory, name)
        except FileNotFoundError:
            return {"deleted": False}
        return {"deleted": True}

    def file_metadata(self, path: str) -> dict[str, Any]:
        with self.open_file(path) as handle:
            info = os.fstat(handle.fileno())
            digest = hashlib.sha256()
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        name = _parts(path)[-1]
        return {
            "path": path,
            "name": name,
            "size_bytes": info.st_size,
            "modified_ns": info.st_mtime_ns,
            "media_type": mimetypes.guess_type(name)[0],
            "checksum_sha256": digest.hexdigest(),
        }

    def open_file(self, path: str) -> BinaryIO:
        """Open a regular file for reading; the caller closes it."""

        *parents, name = _parts(path)
        with self._directory(parents) as directory:
            # O_NONBLOCK: opening a FIFO that user code left must not hang.
            descriptor = _open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, directory
            )
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise StoragePathError("Path is not a file.")
        return os.fdopen(descriptor, "rb")

    def read_manifest(self, workspace_path: str, start: int) -> dict[str, Any]:
        if start < 0:
            raise StoragePathError("Manifest offset must be non-negative.")
        workspace = _parts(workspace_path)
        with self._directory(workspace):
            pass
        try:
            handle = self.open_file(
                "/".join((*workspace, "artifacts", "manifest.jsonl"))
            )
        except FileNotFoundError:
            return {"start": 0, "end": 0, "content": ""}
        with handle:
            size = os.fstat(handle.fileno()).st_size
            effective_start = start if start <= size else 0
            handle.seek(effective_start)
            content = handle.read().decode("utf-8")
        return {"start": effective_start, "end": size, "content": content}

    def open_directory(self, path: str) -> int:
        """Open an existing directory; the caller closes the descriptor."""

        return self._walk(_parts(path))

    @contextmanager
    def _directory(
        self, parts: tuple[str, ...] | list[str], *, create: bool = False
    ) -> Iterator[int]:
        descriptor = self._walk(parts, create=create)
        try:
            yield descriptor
        finally:
            os.close(descriptor)

    def _walk(
        self,
        parts: tuple[str, ...] | list[str],
        *,
        create: bool = False,
        owner: tuple[int, int] | None = None,
    ) -> int:
        """Open the directory at ``parts`` below the root, link by link.

        ``owner`` is (the number of leading parts that name the user's
        folder, that user's UID); it is applied only by a root server.
        """

        descriptor = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for depth, part in enumerate(parts, start=1):
                created = False
                if create:
                    with suppress(FileExistsError):
                        os.mkdir(part, dir_fd=descriptor)
                        created = True
                child = _open(part, _DIRECTORY, descriptor)
                try:
                    if _ISOLATES and owner is not None:
                        _own(child, depth - owner[0], owner[1])
                    elif _ISOLATES and created:
                        _inherit_owner(child, descriptor)
                except BaseException:
                    os.close(child)
                    raise
                os.close(descriptor)
                descriptor = child
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor

    def _write(
        self, path: str, body: bytes, *, create_parents: bool = False
    ) -> int:
        """Publish atomically and return the written file's mtime in ns."""

        *parents, name = _parts(path)
        with self._directory(parents, create=create_parents) as directory:
            temporary = f".{name}.{secrets.token_hex(8)}"
            descriptor = _open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                directory,
            )
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(body)
                    handle.flush()
                    # The umask may have narrowed the new file's mode.
                    os.fchmod(handle.fileno(), 0o644)
                    if _ISOLATES:
                        _inherit_owner(handle.fileno(), directory)
                    os.fsync(handle.fileno())
                    modified = os.fstat(handle.fileno()).st_mtime_ns
                # A link at the target is replaced, not followed.
                os.replace(
                    temporary, name, src_dir_fd=directory, dst_dir_fd=directory
                )
                return modified
            except BaseException:
                with suppress(FileNotFoundError):
                    os.unlink(temporary, dir_fd=directory)
                raise


def _checked(raw_path: str) -> str:
    if not raw_path:
        raise StoragePathError("Path must not be empty.")
    if "\\" in raw_path:
        raise StoragePathError("Path must use forward slash separators.")
    if any(unicodedata.category(char) == "Cc" for char in raw_path):
        raise StoragePathError("Path contains a control character.")
    return raw_path


def _parts(raw_path: str) -> tuple[str, ...]:
    if _checked(raw_path).startswith("/"):
        raise StoragePathError("Path must be relative to the Jupyter root.")
    parts = tuple(raw_path.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        raise StoragePathError(
            "Path must not contain an empty, '.' or '..' segment."
        )
    return parts


def _open(name: str, flags: int, directory: int) -> int:
    try:
        return os.open(name, flags | os.O_CLOEXEC, 0o644, dir_fd=directory)
    except OSError as exc:
        if exc.errno in _LINK_ERRORS:
            raise StoragePathError(
                "Path crosses a symbolic link or a file."
            ) from exc
        raise


def _own(directory: int, below_owner: int, uid: int) -> None:
    """Set what a directory on the way to a workspace must have.

    Above the user's folder: passable, not listable. The folder itself:
    the user's alone. Below it: the user's. Unchanged directories, the
    usual case, cost one ``fstat`` and no write.
    """

    info = os.fstat(directory)
    mode = stat.S_IMODE(info.st_mode)
    if below_owner < 0:
        if mode != 0o711:
            os.fchmod(directory, 0o711)
        return
    if (info.st_uid, info.st_gid) != (uid, uid):
        os.fchown(directory, uid, uid)
    if below_owner == 0 and mode != 0o700:
        os.fchmod(directory, 0o700)


def _inherit_owner(descriptor: int, parent: int) -> None:
    info = os.fstat(parent)
    os.fchown(descriptor, info.st_uid, info.st_gid)


def _remove_tree(parent: int, name: str) -> None:
    """Remove ``name`` below ``parent``; a link is removed, never followed."""

    try:
        directory = os.open(name, _DIRECTORY, dir_fd=parent)
    except OSError as exc:
        if exc.errno not in _LINK_ERRORS:
            raise
        os.unlink(name, dir_fd=parent)
        return
    try:
        with os.scandir(directory) as entries:
            names = [entry.name for entry in entries]
        for child in names:
            _remove_tree(directory, child)
    finally:
        os.close(directory)
    os.rmdir(name, dir_fd=parent)


def _collect_files(
    parent: int,
    path: tuple[str, ...],
    files: list[tuple[tuple[str, ...], os.stat_result]],
) -> None:
    """Add the regular files below ``path``; links are left out."""

    directory = _open(path[-1], _DIRECTORY, parent)
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                child = (*path, entry.name)
                with suppress(FileNotFoundError, StoragePathError):
                    if entry.is_dir(follow_symlinks=False):
                        _collect_files(directory, child, files)
                    elif entry.is_file(follow_symlinks=False):
                        files.append(
                            (child, entry.stat(follow_symlinks=False))
                        )
    finally:
        os.close(directory)


def _json_body(value: dict[str, Any]) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )

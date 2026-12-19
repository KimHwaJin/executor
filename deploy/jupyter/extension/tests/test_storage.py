from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from executor_resource_extension.storage import (
    RuntimeStorage,
    StoragePathError,
)

UID = 100_001


class RuntimeStorageTests(unittest.TestCase):
    def test_prepares_user_notebook_without_runtime_output_metadata(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = RuntimeStorage(root)
            workspace = "users/u1/projects/p1/sessions/s1/executions/e1"
            storage.prepare_workspace(workspace, "users/u1", UID)

            result = storage.prepare_notebook(
                workspace_path=workspace,
                execution_id="e1",
                runtime_profile="basic",
                cells=[
                    {
                        "sequence": 0,
                        "operation_id": "o1",
                        "step_id": "s1",
                        "source": "print('hello')",
                    }
                ],
            )
            notebook_path = root / result["notebook_path"]
            notebook = json.loads(notebook_path.read_text(encoding="utf-8"))
            if os.name == "posix":
                self.assertEqual(
                    stat.S_IMODE(notebook_path.stat().st_mode), 0o644
                )
                # Reproduce already-generated private notebooks on the PV.
                notebook_path.chmod(0o600)

            self.assertEqual(notebook["cells"][0]["source"], "print('hello')")
            self.assertEqual(notebook["cells"][0]["outputs"], [])
            self.assertFalse((root / workspace / "outputs").exists())
            projected = {
                **notebook,
                "cells": [
                    {
                        **notebook["cells"][0],
                        "outputs": [
                            {
                                "output_type": "stream",
                                "name": "stdout",
                                "text": "hello\n",
                            }
                        ],
                    }
                ],
            }
            projection = storage.project_notebook(
                notebook_path=result["notebook_path"], notebook=projected
            )
            persisted = json.loads(notebook_path.read_text(encoding="utf-8"))
            self.assertEqual(projection["cell_count"], 1)
            # The save reports what a metadata read of the file would.
            self.assertEqual(
                {
                    key: projection[key]
                    for key in (
                        "name",
                        "size_bytes",
                        "modified_ns",
                        "media_type",
                        "checksum_sha256",
                    )
                },
                {
                    key: value
                    for key, value in storage.file_metadata(
                        result["notebook_path"]
                    ).items()
                    if key != "path"
                },
            )
            self.assertEqual(
                persisted["cells"][0]["outputs"][0]["text"], "hello\n"
            )
            if os.name == "posix":
                self.assertEqual(
                    stat.S_IMODE(notebook_path.stat().st_mode), 0o644
                )
            self.assertFalse(
                (root / workspace / "notebooks/.ipynb_checkpoints").exists()
            )

    def test_prepares_snapshots_and_hashes_runtime_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = RuntimeStorage(root)
            workspace = "users/u1/projects/p1/sessions/s1/executions/e1"
            prepared = storage.prepare_workspace(workspace, "users/u1", UID)
            checkpoint_directory = (
                root / workspace / "notebooks/.ipynb_checkpoints"
            )
            reports_directory = root / workspace / "reports"
            datasets_directory = root / workspace / "artifacts/datasets"
            models_directory = root / workspace / "artifacts/models"
            plot = root / workspace / "artifacts/plots/chart.png"
            plot.write_bytes(b"plot")

            snapshot = storage.snapshot(workspace)
            metadata = storage.file_metadata(
                f"{workspace}/artifacts/plots/chart.png"
            )
            checkpoint_directory_exists = checkpoint_directory.is_dir()
            reports_directory_exists = reports_directory.is_dir()
            datasets_directory_exists = datasets_directory.is_dir()
            models_directory_exists = models_directory.is_dir()
            legacy_checkpoint_directory_exists = (
                root / workspace / "checkpoints"
            ).exists()

        self.assertEqual(
            prepared["notebook_path"], f"{workspace}/notebooks/execution.ipynb"
        )
        self.assertFalse(checkpoint_directory_exists)
        self.assertTrue(reports_directory_exists)
        self.assertFalse(datasets_directory_exists)
        self.assertTrue(models_directory_exists)
        self.assertFalse(legacy_checkpoint_directory_exists)
        self.assertEqual(
            snapshot["files"][0]["path"],
            f"{workspace}/artifacts/plots/chart.png",
        )
        self.assertEqual(metadata["size_bytes"], 4)
        self.assertEqual(
            metadata["checksum_sha256"],
            "0f3850ab36e9d43a8615d62d179e484003562531b41a9f517c5f4e7313b00222",
        )

    def test_reads_only_appended_manifest_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = RuntimeStorage(root)
            workspace = "users/u1/projects/p1/sessions/s1/executions/e1"
            storage.prepare_workspace(workspace, "users/u1", UID)
            manifest = root / workspace / "artifacts/manifest.jsonl"
            manifest.write_text("one\ntwo\n", encoding="utf-8")

            result = storage.read_manifest(workspace, 4)

        self.assertEqual(result, {"start": 4, "end": 8, "content": "two\n"})

    def test_rejects_paths_outside_jupyter_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            storage = RuntimeStorage(directory)
            for path in ("../escape", "/etc/passwd", "a//b", "a/./b", ""):
                with self.subTest(path=path):
                    with self.assertRaises(StoragePathError):
                        storage.prepare_workspace(path, "users", UID)
                    with self.assertRaises(StoragePathError):
                        storage.file_metadata(path)
                    with self.assertRaises(StoragePathError):
                        storage.open_file(path)

    def test_opens_only_regular_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = RuntimeStorage(root)
            file_path = root / "users/u1/artifacts/plots/chart.png"
            file_path.parent.mkdir(parents=True)
            file_path.write_bytes(b"png")
            os.mkfifo(root / "users/u1/pipe")

            with storage.open_file(
                "users/u1/artifacts/plots/chart.png"
            ) as opened:
                content = opened.read()
            with self.assertRaises(StoragePathError):
                storage.open_file("users/u1/artifacts/plots")
            with self.assertRaises(StoragePathError):
                storage.open_file("users/u1/pipe")
            with self.assertRaises(FileNotFoundError):
                storage.open_file("users/u1/missing")

        self.assertEqual(content, b"png")

    def test_reads_and_writes_text_and_notebooks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = RuntimeStorage(root)
            workspace = "users/u1/projects/p1/sessions/s1/executions/e1"
            storage.prepare_workspace(workspace, "users/u1", UID)
            notebook = {"cells": [], "metadata": {}, "nbformat": 4}
            storage.project_notebook(
                notebook_path=f"{workspace}/notebooks/execution.ipynb",
                notebook=notebook,
            )

            read = storage.read_notebook(
                f"{workspace}/notebooks/execution.ipynb"
            )
            written = storage.write_text(
                f"{workspace}/reports/summary.md", "# 요약"
            )
            report = (root / workspace / "reports/summary.md").read_text(
                encoding="utf-8"
            )
            (root / workspace / "notebooks/execution.ipynb").write_text("[")
            with self.assertRaises(StoragePathError):
                storage.read_notebook(f"{workspace}/notebooks/execution.ipynb")
            with self.assertRaises(FileNotFoundError):
                storage.write_text(f"{workspace}/missing/summary.md", "x")

        self.assertEqual(read, {"notebook": notebook})
        self.assertEqual(written, {"path": f"{workspace}/reports/summary.md"})
        self.assertEqual(report, "# 요약")


class SymbolicLinkTests(unittest.TestCase):
    """User code can plant links in its workspace; none is followed."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.storage = RuntimeStorage(self.root)
        self.own = "tenants/a/users/alice/executions/e1"
        self.storage.prepare_workspace(self.own, "tenants/a/users/alice", UID)
        other = "tenants/b/users/bob/executions/e2"
        self.storage.prepare_workspace(other, "tenants/b/users/bob", UID + 1)
        self.secret = self.root / other / "artifacts/other/secret.csv"
        self.secret.write_text("bob-secret")
        self.other_notebook = self.root / other / "notebooks/execution.ipynb"
        self.other_notebook.write_text("{}")

    def test_linked_files_are_not_listed_or_read(self) -> None:
        link = self.root / self.own / "artifacts/plots/x.csv"
        link.symlink_to(self.secret)
        (self.root / self.own / "artifacts/plots/real.csv").write_text("mine")

        snapshot = self.storage.snapshot(self.own)

        self.assertEqual(
            [file["path"] for file in snapshot["files"]],
            [f"{self.own}/artifacts/plots/real.csv"],
        )
        for read in (self.storage.open_file, self.storage.file_metadata):
            with self.assertRaises(StoragePathError):
                read(f"{self.own}/artifacts/plots/x.csv")

    def test_linked_directories_are_not_entered(self) -> None:
        (self.root / self.own / "artifacts/linked").symlink_to(
            self.secret.parent, target_is_directory=True
        )

        snapshot = self.storage.snapshot(self.own)

        self.assertEqual(snapshot["files"], [])
        with self.assertRaises(StoragePathError):
            self.storage.open_file(f"{self.own}/artifacts/linked/secret.csv")
        with self.assertRaises(StoragePathError):
            self.storage.write_text(
                f"{self.own}/artifacts/linked/secret.csv", "overwritten"
            )
        self.assertEqual(self.secret.read_text(), "bob-secret")

    def test_linked_manifest_is_not_read(self) -> None:
        manifest = self.root / self.own / "artifacts/manifest.jsonl"
        manifest.symlink_to(self.secret)

        self.assertEqual(self.storage.snapshot(self.own)["manifest_size"], 0)
        with self.assertRaises(StoragePathError):
            self.storage.read_manifest(self.own, 0)

    def test_linked_notebook_is_not_read_and_is_replaced_by_a_write(
        self,
    ) -> None:
        notebook_path = f"{self.own}/notebooks/execution.ipynb"
        (self.root / notebook_path).symlink_to(self.other_notebook)

        with self.assertRaises(StoragePathError):
            self.storage.read_notebook(notebook_path)
        self.storage.project_notebook(
            notebook_path=notebook_path,
            notebook={"cells": [], "metadata": {}, "nbformat": 4},
        )

        self.assertFalse((self.root / notebook_path).is_symlink())
        self.assertEqual(self.other_notebook.read_text(), "{}")

    def test_linked_workspace_is_not_prepared(self) -> None:
        (self.root / "tenants/a/users/mallory").symlink_to(
            self.root / "tenants/b/users/bob", target_is_directory=True
        )

        with self.assertRaises(StoragePathError):
            self.storage.prepare_workspace(
                "tenants/a/users/mallory/executions/e3",
                "tenants/a/users/mallory",
                UID,
            )
        self.assertFalse(
            (self.root / "tenants/b/users/bob/executions/e3").exists()
        )


@unittest.skipUnless(
    os.name == "posix", "POSIX file modes do not model NTFS ACLs"
)
class NotebookPermissionTests(unittest.TestCase):
    def test_sets_read_permissions_before_replace_regardless_of_umask(
        self,
    ) -> None:
        document = {"cells": [], "metadata": {"title": "노트북"}}
        replace = os.replace
        for original_mode in (None, 0o600, 0o644, 0o744):
            with (
                self.subTest(original_mode=original_mode),
                tempfile.TemporaryDirectory() as directory,
            ):
                root = Path(directory)
                path = root / "execution.ipynb"
                if original_mode is not None:
                    path.write_bytes(b"old notebook")
                    path.chmod(original_mode)
                unrelated = root / "private-data.csv"
                unrelated.write_bytes(b"private")
                unrelated.chmod(0o600)
                original_directory_mode = stat.S_IMODE(root.stat().st_mode)

                def checked_replace(
                    source: str,
                    target: str,
                    *,
                    src_dir_fd: int,
                    dst_dir_fd: int,
                    mode: int | None = original_mode,
                    root: Path = root,
                    path: Path = path,
                ) -> None:
                    temporary = root / source
                    self.assertEqual(
                        stat.S_IMODE(temporary.stat().st_mode), 0o644
                    )
                    self.assertEqual(
                        json.loads(temporary.read_bytes()), document
                    )
                    if mode is None:
                        self.assertFalse(path.exists())
                    else:
                        self.assertEqual(path.read_bytes(), b"old notebook")
                    replace(
                        source,
                        target,
                        src_dir_fd=src_dir_fd,
                        dst_dir_fd=dst_dir_fd,
                    )

                old_umask = os.umask(0o077)
                try:
                    with patch(
                        "executor_resource_extension.storage.os.replace",
                        side_effect=checked_replace,
                    ) as replaced:
                        RuntimeStorage(root).write_text(
                            "execution.ipynb", json.dumps(document)
                        )
                    replaced.assert_called_once()
                finally:
                    os.umask(old_umask)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o644)
                self.assertEqual(json.loads(path.read_bytes()), document)
                self.assertEqual(stat.S_IMODE(unrelated.stat().st_mode), 0o600)
                self.assertEqual(
                    stat.S_IMODE(root.stat().st_mode), original_directory_mode
                )
                self.assertEqual(list(root.glob(".execution.ipynb.*")), [])

    def test_failed_write_does_not_publish_or_leave_temporary_files(
        self,
    ) -> None:
        for operation in ("fchmod", "fsync", "replace"):
            for existing in (False, True):
                with (
                    self.subTest(operation=operation, existing=existing),
                    tempfile.TemporaryDirectory() as directory,
                ):
                    root = Path(directory)
                    path = root / "execution.ipynb"
                    if existing:
                        path.write_bytes(b"old notebook")
                        path.chmod(0o600)
                    with (
                        patch(
                            f"executor_resource_extension.storage.os.{operation}",
                            side_effect=PermissionError(
                                "injected write failure"
                            ),
                        ),
                        self.assertRaises(PermissionError),
                    ):
                        RuntimeStorage(root).write_text(
                            "execution.ipynb", "{}"
                        )
                    if existing:
                        self.assertEqual(path.read_bytes(), b"old notebook")
                        self.assertEqual(
                            stat.S_IMODE(path.stat().st_mode), 0o600
                        )
                    else:
                        self.assertFalse(path.exists())
                    self.assertEqual(list(root.glob(".execution.ipynb.*")), [])

    def test_deletes_files_and_counts_the_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = RuntimeStorage(root)
            workspace = "users/u1/projects/p1/sessions/s1/executions/e1"
            storage.prepare_workspace(workspace, "users/u1", UID)
            kept = root / workspace / "artifacts/plots/kept.png"
            gone = root / workspace / "artifacts/plots/gone.png"
            kept.write_bytes(b"k")
            gone.write_bytes(b"g")

            result = storage.delete_files(
                [
                    f"{workspace}/artifacts/plots/gone.png",
                    f"{workspace}/artifacts/plots/never.png",
                ]
            )

            self.assertEqual(result, {"deleted": 1, "missing": 1})
            self.assertTrue(kept.exists())
            self.assertFalse(gone.exists())
            with self.assertRaises(StoragePathError):
                storage.delete_files([f"{workspace}/artifacts/plots"])
            with self.assertRaises(StoragePathError):
                storage.delete_files([f"{workspace}/../e2/x"])

    def test_delete_files_removes_a_link_not_its_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = RuntimeStorage(root)
            workspace = "users/u1/projects/p1/sessions/s1/executions/e1"
            storage.prepare_workspace(workspace, "users/u1", UID)
            outside = root / "outside.txt"
            outside.write_text("keep")
            link = root / workspace / "artifacts/other/link.txt"
            link.symlink_to(outside)

            storage.delete_files([f"{workspace}/artifacts/other/link.txt"])

            self.assertFalse(link.is_symlink())
            self.assertEqual(outside.read_text(), "keep")

    def test_deletes_only_an_execution_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            storage = RuntimeStorage(root)
            session = "users/u1/projects/p1/sessions/s1"
            workspace = f"{session}/executions/e1"
            sibling = f"{session}/executions/e2"
            storage.prepare_workspace(workspace, "users/u1", UID)
            storage.prepare_workspace(sibling, "users/u1", UID)
            (root / workspace / "artifacts/plots/a.png").write_bytes(b"a")
            outside = root / "outside"
            outside.mkdir()
            (outside / "keep.txt").write_text("keep")
            (root / workspace / "artifacts/other/out").symlink_to(
                outside, target_is_directory=True
            )

            self.assertEqual(
                storage.delete_workspace(workspace), {"deleted": True}
            )
            self.assertEqual(
                storage.delete_workspace(workspace), {"deleted": False}
            )

            self.assertFalse((root / workspace).exists())
            self.assertTrue((root / sibling).is_dir())
            self.assertEqual((outside / "keep.txt").read_text(), "keep")
            for refused in (session, "users/u1", f"{session}/executions"):
                with self.assertRaises(StoragePathError):
                    storage.delete_workspace(refused)
            self.assertTrue((root / sibling).is_dir())


if __name__ == "__main__":
    unittest.main()

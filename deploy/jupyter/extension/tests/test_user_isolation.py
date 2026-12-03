"""Per-user ownership on the volume; needs root, like the server itself."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from executor_resource_extension import isolation
from executor_resource_extension.isolation import (
    VolumeIsolationError,
    lock_unowned_folders,
    verify_volume_isolation,
)
from executor_resource_extension.storage import (
    MIN_USER_UID,
    RuntimeStorage,
    StoragePathError,
)

ALICE = MIN_USER_UID + 1
BOB = MIN_USER_UID + 2
OWNER = "tenants/a/users/alice"
WORKSPACE = f"{OWNER}/projects/p/executions/e1"


def _owner_and_mode(path: Path) -> tuple[int, int]:
    info = path.lstat()
    return info.st_uid, stat.S_IMODE(info.st_mode)


def _reads_as(uid: int, path: Path) -> bool:
    child = os.fork()
    if child == 0:
        try:
            os.setgroups([])
            os.setgid(uid)
            os.setuid(uid)
            path.read_bytes()
        except BaseException:
            os._exit(1)
        os._exit(0)
    return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]) == 0


class OwnerPathTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.storage = RuntimeStorage(directory.name)

    def test_workspace_must_be_inside_its_owner_path(self) -> None:
        for workspace, owner in (
            (WORKSPACE, "tenants/a/users/bob"),
            (WORKSPACE, "tenants/a/users/ali"),
            (OWNER, OWNER),
        ):
            with self.subTest(workspace=workspace, owner=owner):
                with self.assertRaises(StoragePathError):
                    self.storage.prepare_workspace(workspace, owner, ALICE)

    def test_owner_uid_must_be_a_user_uid(self) -> None:
        for uid in (0, 1000, MIN_USER_UID - 1, "100001", True):
            with self.subTest(uid=uid):
                with self.assertRaises(StoragePathError):
                    self.storage.prepare_workspace(
                        WORKSPACE,
                        OWNER,
                        uid,  # ty: ignore[invalid-argument-type]
                    )


@unittest.skipUnless(os.geteuid() == 0, "only root can give files away")
class RootServerTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.root.chmod(0o755)
        self.storage = RuntimeStorage(self.root)
        self.storage.prepare_workspace(WORKSPACE, OWNER, ALICE)

    def test_user_folder_is_the_users_alone(self) -> None:
        self.assertEqual(_owner_and_mode(self.root / OWNER), (ALICE, 0o700))
        for above in ("tenants", "tenants/a", "tenants/a/users"):
            self.assertEqual(_owner_and_mode(self.root / above), (0, 0o711))
        for below in ("projects", "projects/p/executions/e1/artifacts/plots"):
            self.assertEqual((self.root / OWNER / below).stat().st_uid, ALICE)

    def test_another_user_cannot_read_what_the_user_can(self) -> None:
        self.storage.write_text(f"{WORKSPACE}/reports/summary.md", "mine")
        report = self.root / WORKSPACE / "reports/summary.md"

        self.assertEqual(report.stat().st_uid, ALICE)
        self.assertTrue(_reads_as(ALICE, report))
        self.assertFalse(_reads_as(BOB, report))

    def test_server_written_notebook_belongs_to_the_user(self) -> None:
        self.storage.prepare_notebook(
            workspace_path=WORKSPACE,
            execution_id="e1",
            runtime_profile="default",
            cells=[
                {
                    "sequence": 0,
                    "operation_id": "op",
                    "step_id": "s",
                    "source": "1",
                }
            ],
        )

        notebook = self.root / WORKSPACE / "notebooks/execution.ipynb"
        self.assertEqual(notebook.stat().st_uid, ALICE)

    def test_folder_from_before_user_uids_is_taken_over(self) -> None:
        legacy = self.root / "tenants/a/users/carol"
        (legacy / "old").mkdir(parents=True)
        os.chown(legacy, 1000, 1000)
        legacy.chmod(0o755)

        lock_unowned_folders(self.root, "tenants/*/users/*")

        self.assertEqual(_owner_and_mode(legacy), (1000, 0o700))
        self.assertEqual(_owner_and_mode(self.root / OWNER), (ALICE, 0o700))

        self.storage.prepare_workspace(
            "tenants/a/users/carol/executions/e2", "tenants/a/users/carol", BOB
        )

        self.assertEqual(_owner_and_mode(legacy), (BOB, 0o700))

    def test_volume_that_enforces_uids_passes_and_is_left_clean(self) -> None:
        before = sorted(self.root.iterdir())

        verify_volume_isolation(self.root)

        self.assertEqual(sorted(self.root.iterdir()), before)

    def test_volume_that_maps_every_uid_to_one_is_refused(self) -> None:
        # What all_squash looks like from inside: the other UID reads too.
        with patch.object(isolation, "_can_list", return_value=True):
            with self.assertRaises(VolumeIsolationError):
                verify_volume_isolation(self.root)

    def test_volume_that_refuses_chown_is_refused(self) -> None:
        # What root_squash looks like from inside.
        with patch.object(os, "chown", side_effect=PermissionError("squash")):
            with self.assertRaises(VolumeIsolationError):
                verify_volume_isolation(self.root)

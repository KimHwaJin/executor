"""Jupyter image configuration; deployment values come from runtime environment variables."""

import os
import sys
from pathlib import Path

from executor_resource_extension.isolation import (
    lock_unowned_folders,
    verify_volume_isolation,
)

root_dir = os.environ["JUPYTER_ROOT_DIR"]
# Kernels inherit this process's environment. Take the token out so user
# code cannot read it from os.environ and call this server's API with it.
# A kernel under its own UID cannot read /proc/<server pid>/environ either;
# under JUPYTER_SHARED_KERNEL_UID it still can.
token = os.environ.pop("JUPYTER_TOKEN", None)
if os.geteuid() == 0:
    # Refuse to serve a volume that would not keep users apart, then close
    # the user folders written before each user had a UID of its own.
    verify_volume_isolation(root_dir)
    lock_unowned_folders(root_dir, "tenants/*/users/*")

c = get_config()  # type: ignore[unresolved-reference]  # noqa: F821
c.ServerApp.root_dir = root_dir
c.ServerApp.ip = "0.0.0.0"
c.ServerApp.port = 8888
c.ServerApp.open_browser = False
c.ServerApp.allow_remote_access = True
c.ServerApp.allow_root = True
# A terminal would be a shell with the server's own rights.
c.ServerApp.terminals_enabled = False
# Starts a kernel under the UID that owns its workspace (root server only).
c.KernelProvisionerFactory.default_provisioner_name = (
    "executor-user-provisioner"
)
c.LabServerApp.notebook_starts_kernel = False
if token is not None:
    # A second load of this file finds the variable gone; keep the first value.
    c.PasswordIdentityProvider.token = token
# Only the kernelspecs registered into the server environment at build time.
kernelspecs = Path(sys.prefix, "share", "jupyter", "kernels")
c.KernelSpecManager.allowed_kernelspecs = {
    path.name for path in kernelspecs.iterdir()
}
c.MappingKernelManager.default_kernel_name = "default"

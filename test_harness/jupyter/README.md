# Executor Jupyter Test Harness

## Execution journals

The extension runs each Step through `POST /executor/kernels/{kernel_id}/executions`
and records its output in a journal that any Executor replica can follow over
`.../executions/{request_id}/stream`. It reports a stopped or restarted kernel as
`LOST`. Update/reinstall the extension and restart the Jupyter server **before**
deploying the matching Executor; an old extension rejects the start request with 404.
See [execution-loss handling](../../docs/runtime-execution-loss-detection.md).

This directory owns the JupyterLab image used by Executor Runtime Targets. Image build,
kernel-package maintenance, authentication, workspace mounting, and the resource observation
extension are documented here rather than in the Executor service README.

The extension source, `jupyter_server_config.py`, `start-jupyter.sh` and the extension
activation file live only in [`deploy/jupyter`](../../deploy/jupyter); this harness builds and
installs them from there, so the tested extension is the delivered one.

## Image layout

The final image is built from a pinned uv and Python 3.12 Bookworm Slim image and runs JupyterLab
as the non-root `jovyan` user (UID/GID 1000). Python 3.11 and 3.10.x are copied from matching uv
Bookworm Slim build stages, so every stage uses the same Debian generation.
Three isolated virtual environments are created:

| Environment | Python | Purpose | Package definition |
| --- | --- | --- | --- |
| Jupyter server | 3.12 | JupyterLab and server process | `deploy/jupyter/environments/server` |
| `default` kernel | 3.11 | General data analysis | `deploy/jupyter/environments/default` |
| `3102311` kernel | 3.10.x | Project-specific environment | `deploy/jupyter/environments/3102311` |

The harness has no package lists of its own. Docker and native setup both run `uv export --frozen`
on the deployment `pyproject.toml`/`uv.lock` and install the exported pins with `uv pip install`,
so a package tested here is exactly the one delivered. Exported pins also install from a mirror
other than the one the lock was made with. To add a package, change the deployment project and its
lock as described in [`deploy/jupyter/README.md`](../../deploy/jupyter/README.md).

Only the `default` and `3102311` kernelspecs are exposed. The default kernel is `default`.
`3102311` remains the stable kernelspec ID; in the Docker image the actual Python patch version
comes from the selected `PYTHON310_IMAGE` and may be any supported Python 3.10.x release.
The two kernel environments are independent.

The harness mirrors the deployment image's Debian 12 Bookworm base and kernel layout.

## Build

Run the build from the repository root because the Dockerfile uses the repository as its build
context:

```bash
docker build --tag executor-jupyter:local --file test_harness/jupyter/Dockerfile .
```

The Dockerfile uses pinned Python 3.10, 3.11 and 3.12 uv images. In a closed network, import all
three images into the internal registry and point package resolution at Nexus:

```bash
docker build \
  --build-arg PYTHON310_IMAGE=harbor.example.com/library/uv:python3.10-bookworm-slim \
  --build-arg PYTHON311_IMAGE=harbor.example.com/library/uv:python3.11-bookworm-slim \
  --build-arg PYTHON312_IMAGE=harbor.example.com/library/uv:python3.12-bookworm-slim \
  --build-arg UV_DEFAULT_INDEX=https://nexus.example.com/repository/pypi-group/simple/ \
  --tag executor-jupyter:local \
  --file test_harness/jupyter/Dockerfile .
```

uv does not read `pip.conf`; Docker builds use the `UV_DEFAULT_INDEX` build argument. Never place
repository credentials in the Dockerfile or build argument. The example assumes anonymous access
inside the trusted network.

For the local Compose topology:

```bash
docker compose -f docker-compose.runtime.yml build jupyter
```

Rebuild the image after changing a deployment environment lock, server configuration, startup script, or
resource extension. The image intentionally has no separate build-time validation stage.

## Runtime configuration

The image has two primary runtime settings:

- `JUPYTER_TOKEN` is required and has no image default. Inject it through the deployment secret.
- `JUPYTER_ROOT_DIR` is the Jupyter contents root and defaults to `/workspace/pv`.

Mount the shared workspace at the same in-container path configured by `JUPYTER_ROOT_DIR`:

```bash
docker run --detach --publish 8888:8888 \
  --env JUPYTER_ROOT_DIR=/workspace/pv \
  --env JUPYTER_TOKEN="${JUPYTER_TOKEN}" \
  --volume /host/workspace:/workspace/pv \
  executor-jupyter:local
```

`HOME` is `/home/jovyan`; it stores user and Jupyter configuration, not execution workspaces.
Changing `HOME` does not change the contents root. Executor does not mount or need this physical
root; it uses Runtime-relative paths through authenticated Jupyter APIs.

Opening a notebook in JupyterLab does not automatically start a kernel:
`LabServerApp.notebook_starts_kernel=False` is set in the image configuration. Users can select a
kernel when they want to execute cells, and existing notebook sessions can still be reused.
Executor continues to create its execution kernels explicitly through the Jupyter API.
Rebuild and redeploy the Runtime image after changing this setting, then reload JupyterLab.

## Resource endpoint

The authenticated server extension exposes aggregate container resource observations without
starting a monitoring kernel:

```bash
curl --fail \
  --header "Authorization: token ${JUPYTER_TOKEN}" \
  http://127.0.0.1:8888/executor/resource-status
```

It automatically resolves the current process's controller paths from `/proc/self/cgroup` and
`/proc/self/mountinfo`, including separate/combined v1 mounts, v2 and hybrid layouts.
v2 reads `cpu.stat`, `cpu.max`, `memory.current`, `memory.max`, and `cgroup.procs`.
v1 reads `cpuacct.usage` (nanoseconds), `cpu.cfs_quota_us` / `cpu.cfs_period_us`,
`memory.usage_in_bytes`, `memory.limit_in_bytes`, and `cgroup.procs`.
The response shape and `schema_version: "1.0"` are unchanged; metric `source` is `CGROUP_V1`
or `CGROUP_V2` (null when discovery fails). v1 memory has `estimated: true`, reflecting the
kernel's approximate memory accounting, not a psutil fallback. CPU usage needs two samples.
No host mount-root fallback or privileged/hostPath access is used when discovery fails.
`EXECUTOR_RESOURCE_CGROUP_ROOT` overrides discovery: supply a v2 leaf, or a directory whose
v1 controller subdirectories point directly to the intended container cgroups. Normally omit it.
`JUPYTER_RESOURCE_CPU_CORES` and `JUPYTER_RESOURCE_MEMORY_BYTES` provide capacity when the cgroup
has no readable finite limit. If a usage file is unavailable, that resource's usage and
utilization are null and a safe error code explains why; there is no secondary measurement source.
The response contains only aggregate values and never returns process command lines, environment
variables, or credentials.

## Runtime storage endpoints

The authenticated extension prepares workspaces, creates the initial notebook, snapshots
Runtime-produced artifacts, computes file metadata and SHA-256 on the Jupyter side, and reads
append-only artifact manifests. Executor reads a notebook through `notebooks/read`, writes one
through the `prepare` and `project` endpoints below, and writes Agent-authored text through
`files/write`; it does not use Jupyter's Contents API, which follows symbolic links.

Every path is relative to the Jupyter root and is opened one directory at a time without
following a symbolic link, so a link that user code plants in its workspace cannot make these
endpoints read or write another user's file. A path that crosses a link answers `422`; an
Artifact snapshot leaves links out.
File scans and hashing run in a worker thread so they do not block Jupyter's server event loop;
Executor applies `JUPYTER_STORAGE_TIMEOUT_SECONDS` (default 300) to these potentially slower calls.

The extension exposes Executor-only notebook preparation and file-content operations:

- `POST /executor/storage/notebooks/prepare`
- `POST /executor/storage/notebooks/project`
- `GET /executor/storage/files/content?path=...` (optional HTTP `Range` header)

`prepare` atomically creates stable Executor-managed code cells before their Operation runs;
`project` atomically replaces that notebook with the latest sealed shared-volume results. Neither
operation uses NbModelClient, YDoc, RTC, or Jupyter checkpoints, so an already open JupyterLab
document may require a reload. Complete Step outputs are not stored separately by this extension.
Agents never receive the Jupyter token and do not call extension-internal endpoints.
The file-content operation streams the current whole file (`200`) when Range is omitted, or an
inclusive single byte range (`206`). Invalid ranges return `416` and the current file size.
Executor uses it for registered PV Artifact downloads; it rejects absolute paths, traversal,
symbolic links, and non-files. This route is internal and is not a replacement for the public Artifact API.

The handler opens the file **before** obtaining its size (`fstat`). Size, SHA-256, range validation
and body reads use that same descriptor, held until download completion/disconnect. SHA-256 is
calculated by a full-file bounded scan before headers, including for Range requests; plan storage
I/O and setup timeouts accordingly. No additional persistent metadata/download copy is written.
Atomic replacement of the path keeps POSIX readers on the originally opened file. In-place writes
are only detected on a best-effort basis; this is not a filesystem snapshot or a lock on manual
Jupyter/analysis-tool saves. Windows open-file replacement behavior depends on filesystem/sharing
rules and is not given the POSIX guarantee. Download after saving when using those writers.

Deploy the updated Executor **and** rebuilt Jupyter extension/image together. The old `start`/`end`
query bounds are removed; old clients are rejected rather than silently receiving a full file.
An old extension lacking current-file download metadata is also rejected by the new Executor.

### Notebook permissions and nbviewer

On POSIX systems, Executor-managed notebooks are written with mode `0644`: the owner can read
and write, and other users can read. This lets a separate nbviewer process, including
UID 65534 (`nobody`), read the notebook on a shared PV. Notebook execution does not require an
executable file bit. Only grant access to this PV to services allowed to read its notebook code
and outputs; preferably mount it read-only in nbviewer.

The extension sets `0644` on the temporary file before the atomic replacement, both for initial
creation and subsequent projection. A previous `0600` notebook becomes `0644` when rewritten.
If setting permissions or saving fails, the existing notebook is not replaced. This policy does
not change directory permissions, ownership, other artifacts, or shared result files. All parent
directories must also allow nbviewer's user to traverse them (`x` permission). On Windows,
access is still controlled by NTFS ACLs; the POSIX permission operation is skipped.

To deploy this change, rebuild and redeploy the **Jupyter image**, or reinstall the updated
extension in the actual Jupyter server environment and restart Jupyter. Updating only the
Executor service image does not update the Jupyter extension.

Existing files are not scanned or changed at startup. For an already-generated `0600` notebook,
an operator can run the following as its owner inside the Jupyter container, replacing the
example with the exact absolute path of the affected file:

```bash
stat -c '%a %u:%g %n' '/actual/jupyter/root/users/u/projects/p/sessions/s/executions/e/notebooks/execution.ipynb'
chmod 0644 '/actual/jupyter/root/users/u/projects/p/sessions/s/executions/e/notebooks/execution.ipynb'
stat -c '%a %u:%g %n' '/actual/jupyter/root/users/u/projects/p/sessions/s/executions/e/notebooks/execution.ipynb'
```

Do not recursively change permissions on the whole PV. A one-time `chmod` alone is insufficient
if the old extension remains deployed: its next atomic rewrite can recreate the file as `0600`.

Regression tests cover new files, replacement of existing files, restrictive umasks, preservation
of unrelated permissions, and failures during publication. The opt-in Linux/root test
`deploy/jupyter/extension/tests/test_notebook_shared_read.py` additionally checks a UID 1000:GID 100 writer
and a UID 65534:GID 65534 reader, including nbformat validation and nbconvert HTML rendering.
Run this identity-switching test only in a disposable container; it is skipped by default on
non-Linux or non-root hosts and is not an image build step.

## Verification

After starting the image, verify the server, kernelspecs, and resource endpoint:

```bash
curl --fail \
  --header "Authorization: token ${JUPYTER_TOKEN}" \
  http://127.0.0.1:8888/api/status

curl --fail \
  --header "Authorization: token ${JUPYTER_TOKEN}" \
  http://127.0.0.1:8888/api/kernelspecs

curl --fail \
  --header "Authorization: token ${JUPYTER_TOKEN}" \
  http://127.0.0.1:8888/executor/resource-status

```

The kernelspec response must advertise `default` and `3102311` only. Runtime Target registration and
scheduling remain Executor service concerns and are documented in the repository root README.

## Native installation without Docker

The repository also provides one Python entry point for Linux, macOS, and Windows PowerShell. It
uses uv-managed CPython, creates three isolated environments under `test_harness/jupyter/.native`, installs the
same locked packages and Executor extension as the image, and exposes only the `default` and `3102311`
kernels. WSL is not required on Windows.

Prerequisites:

- `uv` available on `PATH`;
- network access to the configured Python package index during setup;
- 64-bit Windows when using binary analysis packages;
- Microsoft Visual C++ Redistributable on Windows when required by pasted packages;
- package-specific system libraries required by the approved packages;
- `libgomp` on Linux, normally provided by `libgomp1` or the equivalent distribution package.

The setup command is the same in POSIX shells and PowerShell. From the repository root:

```text
uv run python test_harness/jupyter/native.py setup
```

The command installs uv-managed Python 3.12, 3.11 and exact Python 3.10.11 when they are absent. It does not
alter the system Python installation. Re-run it after changing a deployment environment lock or the Jupyter
extension. Existing
`.native/basic` and `.native/ml` directories from the previous layout are ignored and reported; verify the new
`.native/default` and `.native/3102311` environments before removing those legacy directories manually.

### Windows installation through an internal Nexus

The default setup command can download managed Python distributions and packages from public
repositories. For a closed Windows network, distribute `uv.exe` and the official 64-bit Python
3.12, 3.11 and exact 3.10.11 installers through an approved internal channel, install all three
Python versions, and publish every package pinned by the three `deploy/jupyter/environments/*/uv.lock`
files to a Nexus PyPI repository.

Resolve the installed Python executables and run the bootstrap script directly with Python 3.12.
Supplying all three executable paths prevents `native.py` from running `uv python install`, while
`--index-url` replaces the public PyPI default for every package installation:

```powershell
$Python312 = py -3.12 -c "import sys; print(sys.executable)"
$Python311 = py -3.11 -c "import sys; print(sys.executable)"
$Python310 = py -3.10 -c "import sys; assert sys.version_info[:3] == (3, 10, 11); print(sys.executable)"
$NexusIndex = "https://nexus.example/repository/pypi-group/simple"

# Use the Windows certificate store when Nexus is signed by an internal corporate CA.
$env:UV_SYSTEM_CERTS = "true"

& $Python312 test_harness\jupyter\native.py setup `
  --python-312 $Python312 `
  --python-311 $Python311 `
  --python-310 $Python310 `
  --index-url $NexusIndex
```

Do not put Nexus credentials in the repository or in this command. Use the authentication method
approved for the internal Nexus installation. Do not set `UV_OFFLINE=true` when Nexus must remain
reachable: uv offline mode disables Nexus access as well. If Nexus has no upstream access, preload
its hosted PyPI repository with Windows x64 wheels and their transitive dependencies before setup.

### Windows REST diagnostics

After starting one or more native Jupyter servers, use the PowerShell diagnostic to validate every
REST endpoint required by the Executor Worker. The default checks ports 8888, 8889, and 8890 with
the token from `JUPYTER_TOKEN`:

```powershell
$env:JUPYTER_TOKEN = "local-test-token"
.\test_harness\jupyter\scripts\windows_rest_diagnostics.ps1
```

The script checks status, kernelspecs, resource observation, workspace preparation, Artifact
snapshots, kernel creation/get/interrupt/deletion, notebook write/read, Jupyter checkpoint creation,
file metadata, and manifest reads. It uses the same long
`users/.../projects/.../sessions/.../executions/...` hierarchy as a real Execution, prints the
relative checkpoint path length to expose Windows path-length failures, and deletes the unique
workspace afterward. Keep the workspace for inspection or test a subset of endpoints with:

```powershell
.\test_harness\jupyter\scripts\windows_rest_diagnostics.ps1 `
  -Endpoints "http://127.0.0.1:8888", "http://127.0.0.1:8889" `
  -Token "server-specific-token" `
  -KeepWorkspace
```

The diagnostic defaults to the `default` kernel. Run it once more with `-Profile 3102311` to
verify the exact Python 3.10.11 kernel on the same Windows server:

```powershell
.\test_harness\jupyter\scripts\windows_rest_diagnostics.ps1 `
  -Endpoints "http://127.0.0.1:8888" `
  -Token "server-specific-token" `
  -Profile 3102311
```

Run the script separately for servers with different tokens. A failure identifies the HTTP method,
path, status when available, and endpoint without printing credentials or response bodies.

Set a token in the current shell and start the server. POSIX:

```bash
export JUPYTER_TOKEN='replace-with-a-local-secret'
uv run python test_harness/jupyter/native.py run \
  --root-dir ./test_harness/jupyter/workspace \
  --host 127.0.0.1 \
  --port 8888
```

PowerShell:

```powershell
$env:JUPYTER_TOKEN = 'replace-with-a-local-secret'
uv run python test_harness/jupyter/native.py run `
  --root-dir .\test_harness\jupyter\workspace `
  --host 127.0.0.1 `
  --port 8888
```

The token remains an environment value and is not written into Jupyter configuration. Prefer the
environment variable over `--token`, because command-line arguments may be visible in local process
inspection.

In a second shell, use the same token and verify standard status, exact kernelspecs, resource
observation, workspace creation, and Artifact snapshot endpoints:

```text
uv run python test_harness/jupyter/native.py verify --endpoint http://127.0.0.1:8888
```

Use `--` to pass additional JupyterLab options to `run`, for example:

```text
uv run python test_harness/jupyter/native.py run --port 8888 -- --ServerApp.base_url=/jupyter
```

On Linux, the server extension itself resolves the current process's v1/v2 controller paths. On
Windows and macOS, or when cgroup files are unavailable, resource usage and utilization are null
with safe error codes. Configure capacity explicitly when desired:

```text
uv run python test_harness/jupyter/native.py run --cpu-cores 4 --memory-bytes 8589934592
```

Missing usage measurements do not make the Jupyter target unhealthy. Executor falls back to its
configured slot-based scheduling when every candidate lacks a fresh resource observation.

## Harness tests

From the repository root, the native runner helpers are included in the Executor test command:

```text
uv run pytest -q
```

The server extension has its own dependency boundary and test environment:

```text
uv run --project deploy/jupyter/extension --with pytest \
  pytest -q deploy/jupyter/extension/tests
```

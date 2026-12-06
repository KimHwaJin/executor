# Runtime Target Operations

Executor uses two strict Runtime scheduling pools: `INTERACTIVE` for user-driven analysis and
`BATCH` for promoted Workflow runs. Pool selection is persisted on the Execution. The scheduler
never falls back across pools. Jupyter is currently the only implemented Runtime Driver; adding a
future driver does not change Execution, scheduling, Attempt, or fleet-management contracts.

Storage access follows the same pool boundary. Artifact downloads, notebook reads/writes,
and materialized text/report writes use the Execution's persisted `runtime_pool`, not the
preferred Target's current pool. The original Target is preferred only if it remains an
eligible member of that pool. Fallback candidates are enabled ACTIVE/DRAINING Targets of
the same Runtime type and pool, ordered by name. A missing/moved/disabled original Target
does not widen the search. If that pool has no reachable storage endpoint, the operation
fails even when another pool is healthy. Available execution slots are not a storage filter.

All Targets within a pool must expose the same PV and root-relative paths; INTERACTIVE and
BATCH may use different PVs. Executor does not inspect Kubernetes PVC identities. Download
file/range errors remain terminal, and no server switch occurs after download headers.

## Local topology

All local Jupyter containers use the self-contained `executor-jupyter:local` image. Its server and
default kernel use Python 3.11, while the `3102311` kernel uses Python 3.10.x. Both image stages
use Debian bookworm. The local containers currently mount the same
`./test_harness/jupyter/workspace:/workspace/pv` shared-PV contract,
and expose only the `default` and `3102311` Python kernels. Executor does not mount this Jupyter storage.
Production operators must mount the same shared PVC on every Jupyter target in a pool.

| Service | Pool | Host endpoint | Default token variable |
|---|---|---|---|
| `jupyter` | INTERACTIVE | `http://127.0.0.1:8888` | `JUPYTER_TOKEN` |
| `jupyter-secondary` | INTERACTIVE | `http://127.0.0.1:8889` | `JUPYTER_SECONDARY_TOKEN` |
| `jupyter-batch-primary` | BATCH | `http://127.0.0.1:8890` | `JUPYTER_BATCH_PRIMARY_TOKEN` |
| `jupyter-batch-secondary` | BATCH | `http://127.0.0.1:8891` | `JUPYTER_BATCH_SECONDARY_TOKEN` |

Start the full fleet:

```bash
docker compose -f docker-compose.runtime.yml up -d --wait
```

Compose starts the containers but does not register the BATCH endpoints automatically. This
matches production, where operators deploy or terminate Jupyter through the internal platform and
then update Executor through `runtime_target_upsert`, `runtime_target_set_state`, and
`runtime_target_disable`.

## Jupyter Runtime extension

The custom image installs `executor_resource_extension` in the Jupyter server environment. It is
enabled at image build time and exposes authenticated resource and storage endpoints:

```http
GET /executor/resource-status
POST /executor/storage/workspaces/prepare
POST /executor/storage/artifacts/snapshot
POST /executor/storage/files/metadata
POST /executor/storage/files/write
POST /executor/storage/files/delete
POST /executor/storage/workspaces/delete
POST /executor/storage/manifests/read
POST /executor/storage/notebooks/read
Authorization: token <JUPYTER_TOKEN>
```

`workspaces/prepare` takes `workspace_path`, the `owner_path` of the user's folder
(`tenants/{tenant}/users/{user}`) that contains it, and the `owner_uid` Executor assigned to that
(tenant, user) pair. A root server gives the folder to that UID alone (mode `0700`) and starts the
kernel under it, so one user's code cannot read another user's files; see "사용자 격리" in the
[Jupyter image guide](../deploy/jupyter/README.md).

`files/delete` unlinks the listed regular files and reports `deleted` and `missing`.
`workspaces/delete` removes one Execution workspace and accepts only a folder directly inside an
`executions` folder; neither follows symbolic links. Executor calls them only for an operator's
purge request ([Executor Maintenance](executor-maintenance.md#purging-finished-executions)).

The resource endpoint uses the existing Jupyter authentication and returns aggregate resource data only:

```json
{
  "schema_version": "1.0",
  "process_count": 2,
  "cpu": {
    "used_cores": 0.15,
    "capacity_cores": 2.0,
    "utilization": 0.075,
    "source": "CGROUP_V2",
    "estimated": false,
    "errors": []
  },
  "memory": {
    "used_bytes": 138850304,
    "capacity_bytes": 4294967296,
    "utilization": 0.032329,
    "source": "CGROUP_V2",
    "estimated": false,
    "errors": []
  },
  "observed_at": "2026-08-12T05:35:54.730705+00:00"
}
```

CPU is a rate calculated between consecutive requests, so `used_cores` and `utilization` are null
on the first request. Memory `used_bytes` is the working set: cgroup usage minus inactive file
cache, which the kernel reclaims before any OOM kill. The collector uses cgroup v2 only. CPU and memory are collected independently;
if a usage file is missing or unreadable, that resource returns null usage and utilization with a
safe error code. No alternative measurement source is used. A finite cgroup capacity overrides the
configured capacity values:

```env
JUPYTER_RESOURCE_CPU_CORES=2
JUPYTER_RESOURCE_MEMORY_BYTES=4294967296
```

Authentication failure returns HTTP 403. A partial measurement does not make the Jupyter server
unhealthy; `source`, `estimated`, and safe error codes describe the result. `source` is always
`CGROUP_V2` and `estimated` is always false. Local Compose healthchecks require the standard
Jupyter status and resource endpoints. Shared-PVC attachment is an operator-owned deployment
contract and is not discovered or compared by Executor.

The endpoint is the Runtime Driver observation contract. Persisting these observations on Runtime
Targets and using them in load-aware target selection is a separate Executor scheduler change;
the current scheduler still admits work by PostgreSQL reservations and configured target slots.

## Kernel profiles

Both the local Jupyter harness and the separately deliverable deployment image install the
independent `pyproject.toml` and `uv.lock` projects under `deploy/jupyter/environments/`. Both
images expose the same two kernelspecs:

| Profile | Python | Purpose |
|---|---|---|
| `default` | 3.11 | General data loading, tabular analysis, statistics, machine learning, visualization, and EDA |
| `3102311` | 3.10.11 | Independent project-specific environment |

The local `default` environment includes NumPy, pandas, SciPy, PyArrow, Polars, DuckDB, OpenPyXL,
Matplotlib, Seaborn, Plotly, statsmodels, and scikit-learn. The `3102311` environment is independent rather than
`default` plus extra packages. Its approved package list is intentionally supplied separately.

The deployment image runs `uv sync --locked` on each project. The harness installs the pins that
`uv export --frozen` produces from the same lock, which also works against a different package
mirror. Neither image exposes an implicit `python3` kernelspec.

## Probe diagnostics

Target registration and explicit probe calls persist one bounded, credential-safe health result.
The error prefix identifies the failed phase:

- `RUNTIME_STATUS_UNAVAILABLE`: `/api/status` could not be called or parsed by the driver.
- `RUNTIME_STATUS_INVALID`: the driver did not return a non-negative active session count.
- `RUNTIME_PROFILES_UNAVAILABLE`: supported Runtime profiles could not be read.
- `RUNTIME_PROFILE_MISMATCH`: none of the reported profiles occur in `RUNTIME_ALLOWED_PROFILES`.
- `RUNTIME_RESOURCE_UNAVAILABLE`: health succeeded but the optional resource probe failed.
- `RUNTIME_RESOURCE_SKIPPED`: resource probing was skipped because health had already failed.

Runtime Driver messages are redacted and bounded before persistence. Unknown exception text is not
stored. `resources.last_error=RUNTIME_RESOURCE_SKIPPED` is secondary evidence; inspect
`health.last_error` for the initiating failure. A failed health probe marks the target `OFFLINE`,
while a resource-only failure leaves a healthy target active with stale resource data.

## Scheduling contract

PostgreSQL reservation and Runtime Target capacity are the only execution admission controls.
Executor does not hold a process-local semaphore for the lifetime of an Execution. This lets newly
registered targets contribute capacity without restarting Executor and keeps multi-Pod behavior
consistent. If no target slot is available, the Execution remains durably `QUEUED`; reconciliation
tries it again after capacity changes. Cancellation remains available while work is queued.

An eligible target must:

- have the exact requested `RuntimePool` and `runtime_type`;
- be enabled and `ACTIVE`;
- advertise the requested `runtime_profile`, restricted by `RUNTIME_ALLOWED_PROFILES`;
- have capacity after running/waiting Attempts, retained retries, and unresolved session cleanup
  reservations are counted.

Admission keeps the atomic PostgreSQL reservation and the latest Runtime observation separate:

- `active_execution_count` is the distinct DB reservation count;
- `active_session_count` is the last successful Runtime session observation and is never replaced
  with zero or null by a failed probe;
- `session_count_observed_at` and `session_count_fresh` describe whether that observation is usable;
- `admission_used_count` is `max(active_execution_count, active_session_count)` while the
  observation is fresh, otherwise it is the DB reservation count;
- `available_capacity` and `admission_blocked` are derived from `admission_used_count`.

Session observations expire after `RUNTIME_SESSION_COUNT_MAX_AGE_SECONDS`. Runtime HTTP calls are
performed before the registry transaction; scheduling reads only persisted observations while
holding the Target row lock. Redis Stream entries are not reservations.

The periodic probe also reads each driver's resource observation and stamps it with the Executor's
own clock, taken before the request. Scheduling sends a new Execution to the Target with the most
memory still open to new kernels:

```text
admissible = memory capacity x RUNTIME_MEMORY_ADMISSION_LIMIT
           - observed memory in use
           - reserve of every kernel started after the observation
```

A kernel started after the observation is missing from it, so until the next probe it counts at
its profile's reserve (`RUNTIME_PROFILE_MEMORY_RESERVE_BYTES`, otherwise
`RUNTIME_KERNEL_MEMORY_RESERVE_BYTES`). A burst therefore spreads over Targets instead of
following one stale reading. A Target whose admissible memory is below the reserve of the
Execution's profile is not admitted (`MEMORY_LIMIT`). Targets at or above
`RUNTIME_CPU_BUSY_LIMIT` CPU utilization rank after calmer ones, and Targets with no fresh
observation (`RUNTIME_RESOURCE_MAX_AGE_SECONDS`) or no reported memory rank last, ordered by
slot usage: their memory is unknown, so they stay eligible. Ties use the slot-usage ratio,
reservation count, and stable target name.
A resource-only probe failure leaves an otherwise healthy target `ACTIVE`, marks resource data
stale, and does not erase its last successful observation.

Cleanup `PENDING` or `FAILED` with a retained Runtime session ID continues to reserve a slot. The
maintenance loop retries these deletions after `RUNTIME_CLEANUP_RETRY_INTERVAL_SECONDS`; successful
cleanup clears the session ID and releases capacity. A fresh observed session count above DB
reservations blocks admission and emits an operational warning, but does not automatically
quarantine or delete an unowned Runtime session.

Executor starts with an empty Runtime Fleet. `/readyz` covers PostgreSQL and Worker
admission, so the control API remains reachable while no target is registered. Use
`runtime_target_list` or `GET /api/v1/runtime-targets` to inspect the status and capacity of each
pool. Executions remain durably queued until a compatible ACTIVE target is registered.

## Scale up

1. Deploy the new Jupyter server with one of the approved kernel environments and the shared PVC.
2. Call `runtime_target_upsert` with `runtime_type=JUPYTER`, a stable name,
   `connection_config={"endpoint": "..."}`, credential, `pool=BATCH`, and configured capacity.
3. Confirm the response is `ACTIVE`, supported profiles are populated, and
   `runtime_target_list(pool=BATCH)` includes the new target and capacity.

One endpoint has at most one registration, so a Runtime's capacity is never counted twice.
Endpoints are compared after normalization: lowercase host, default port (80/443) and trailing `/`
removed. Credentials, query, and fragment are rejected. Registering another name on an endpoint
that is already registered, enabled or disabled, returns `409 RUNTIME_TARGET_ENDPOINT_CONFLICT`
naming the existing Target. Update that Target by its name instead, or disable and purge it first.
4. Queued BATCH work is picked up automatically by PostgreSQL reconciliation.

## Drain and scale down

1. Call `runtime_target_set_state` with `DRAINING`. New work stops immediately.
2. Wait until `drain_complete=true`; running work and retained retry sessions continue to reserve
   capacity until completed or expired.
3. Call `runtime_target_disable` to disable the registry record while preserving history.
4. Terminate the Jupyter deployment through the internal platform.
5. Optionally remove its registration using REST
   `DELETE /api/v1/runtime-targets/{target_id}` (the operator comes from `X-User-Id`; DELETE is idempotent, so there is no idempotency key).
   Completed history and files survive; unfinished work, retry-retained kernels
   (including expired but not cleaned kernels) and unconfirmed cleanup block
   deletion. No live probe is required. `drain_complete` alone is not proof of
   kernel cleanup. See [purge contract](../dev_docs/executor-api.md#runtime-서버).

Re-registering the same name/endpoint after purge requires a fresh registration
idempotency key and produces a new UUID. Historical executions keep the old UUID. Downloads
and notebook storage access can use another eligible target of the same type and
pool, including this new registration, provided it mounts the existing shared
storage at the correct root. Purging the last target does not remove files but
prevents access until an eligible target is available. It never deletes a Pod,
PV or externally created kernel, and never automatically resumes old work.

Do not terminate the platform deployment first unless accepting an infrastructure failure for its
active Executions.

## Local E2E

### One native Jupyter server without Docker

When Executor and Jupyter run on the same machine, they still use separate storage boundaries.
Configure only Executor's Runtime policy and Agent/Executor shared root. Do not configure a default Jupyter
endpoint, token, target name, or pool on the Executor process:

```env
RUNTIME_ENABLED=true
RUNTIME_ALLOWED_PROFILES=default,3102311
RUNTIME_DEFAULT_MAX_CONCURRENT_EXECUTIONS=1
LOCAL_TEST_STORAGE_ROOT=C:/absolute/path/to/executor/shared_dir
```

Use the equivalent absolute POSIX path on Linux or macOS. Jupyter must use the custom image or have
the Executor extension installed. Its root is Jupyter-owned storage, not
`STORAGE_ROOT`. The
cross-platform native bootstrap is documented in
[`test_harness/jupyter/README.md`](../test_harness/jupyter/README.md). It is the required setup path for a
cloned repository without Docker and works in Windows PowerShell without WSL.

After native setup, start Jupyter through the repository runner so the exact kernels, extension,
root, and token contract remain aligned:

```bash
export JUPYTER_TOKEN='change-me-local-only'
uv run python test_harness/jupyter/native.py run \
  --root-dir /absolute/path/to/executor/test_harness/jupyter/workspace \
  --host 127.0.0.1 \
  --port 8888
```

PowerShell uses `$env:JUPYTER_TOKEN = 'change-me-local-only'` and a Windows `--root-dir` path.

After PostgreSQL, Redis, Jupyter, and Executor are running, execute the self-contained smoke test.
The script explicitly registers and probes its target before submitting an Execution:

```bash
uv run python scripts/single_jupyter_smoke.py
```

The script registers/probes the configured Jupyter Runtime Target through MCP, submits a two-Step SINGLE
Execution, waits for `SUCCEEDED`, and verifies the `.ipynb` plus a generated Artifact. Override
`EXECUTOR_MCP_URL`, `SINGLE_JUPYTER_ENDPOINT`, `SINGLE_JUPYTER_TOKEN`,
`SINGLE_JUPYTER_KERNEL`, or `SINGLE_JUPYTER_TIMEOUT_SECONDS` when testing non-default endpoints.

### Two-pool Compose scenario

The smoke test saturates both BATCH Jupyter slots, verifies a subsequently submitted INTERACTIVE
Execution still completes, then observes two running plus one durably queued BATCH job. It also
verifies that all jobs succeed on the correct pool:

```bash
uv run executor-service
uv run python scripts/jupyter_batch_pool_smoke.py
```

The future Workflow batch service should submit successful promoted plans with
`trigger_type=BATCH` and SINGLE operation mode. Executor derives `runtime_pool=BATCH`; callers do
not choose a pool directly. Workflow scheduling and report generation remain outside this
Executor repository.

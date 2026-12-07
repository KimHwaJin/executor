# Execution failure and recovery

PostgreSQL is the source of truth for recovery state. Workers find work by reading PostgreSQL every
second (and at once after a local commit); Redis carries only Agent-facing events and never decides
an Execution outcome. Workers claim `QUEUED` rows transactionally,
renew leases while a Jupyter cell is running, and reconcile expired leases.

## Failure classification

`execution_get` and Attempt history expose failure, retry, and Runtime session cleanup state.

| Failure type | Meaning | Default retry |
|---|---|---|
| `TOOL_ERROR` | A Runtime step returned a code error | `FROM_FAILED_STEP` while its session is retained |
| `RUNTIME_UNAVAILABLE` | The assigned Runtime Driver/Target became unavailable | `FROM_START` with a new session |
| `RUNTIME_SESSION_LOST` | The assigned retained Runtime session no longer exists | `FROM_START` only after an explicit retry |
| `WORKER_SHUTDOWN` | Executor stopped while a step was running | `FROM_START` with a new session |
| `LEASE_EXPIRED` | A running Worker stopped renewing its PostgreSQL lease | `FROM_START` with a new session |
| `INTERNAL_ERROR` | Executor validation or internal processing failed | `NOT_RETRYABLE` until reviewed |
| `INFRASTRUCTURE_ERROR` | Reserved for non-Jupyter infrastructure failures | Policy is assigned at the failure site |
| `STEP_TIMEOUT` | One Step exceeded `step_timeout_seconds` | `FROM_FAILED_STEP` when the session is retained |
| `OPERATION_TIMEOUT` | Total Operation time exceeded `operation_timeout_seconds` | `FROM_FAILED_STEP` when the session is retained |
| `OPERATION_WAIT_TIMEOUT` | A MULTI wait deadline passed before any Operation completed (a completed last Operation decides the outcome instead) | `NOT_RETRYABLE` |
| `EXECUTION_TIMEOUT` | The Execution ran past `EXECUTION_MAX_RUNTIME_SECONDS`; `finalized_by` is `MAX_RUNTIME` | `NOT_RETRYABLE` |
| `QUEUE_TIMEOUT` | No worker claimed the Execution within `EXECUTION_QUEUE_TIMEOUT_SECONDS` | `NOT_RETRYABLE` |

A Target that is unreachable before any code runs (connection failure or a
`502`/`503`/`504` from a proxy while preparing the workspace or starting the
kernel) does not fail the Execution. The Worker returns it to `QUEUED`, marks
the Target `OFFLINE` at once, and another Target starts it; the health probe
brings the Target back. After two such returns the next one fails the
Execution with `RUNTIME_UNAVAILABLE`. A retained-session retry stays pinned to
its Target and is not moved.

A successful or cancelled Execution has no `failure_type` and uses `NOT_RETRYABLE`.
`retry_strategy` is the single source of truth for whether and how an Execution can be retried.
Explicit retry is currently restricted to `SINGLE`. MULTI Tool failures return to
`WAITING_FOR_OPERATION` and accept a correction Operation. MULTI Runtime-state loss remains
non-retryable because a new kernel cannot reconstruct prior in-memory cell state safely.

Waiting MULTI Executions are checked by one Pod every `EXECUTION_HEARTBEAT_SECONDS`, with no
limit on how many wait. Deadlines (`operation_wait_expires_at`, `execution_expires_at`), a missing
or disabled Target, and a missing session reference are settled from the database without a
Runtime call. For the rest, each Target is asked once for its kernel list (`GET /api/kernels`),
all Targets at the same time; a session absent from its Target's list fails
`RUNTIME_SESSION_LOST`. A Target that does not answer leaves only its own sessions for the next
pass, with a `MULTI_SESSION_PROBE` diagnostic on each.

Step and Operation timeouts run a bounded Runtime abort workflow. Executor first records
`runtime_abort_status=PENDING`, requests a driver-specific abort, and waits up to
`RUNTIME_ABORT_TIMEOUT_SECONDS` for positive idle confirmation. Only `IDLE_CONFIRMED` permits
same-session `FROM_FAILED_STEP` recovery or a MULTI correction Operation. If the session is missing
or idle cannot be confirmed, Executor deletes it and records `SESSION_MISSING` or
`SESSION_DELETED`; recovery can then start only from sequence zero where policy permits it. If
deletion fails, both abort and cleanup are `FAILED`, the Runtime reservation remains, and retry is
blocked until maintenance cleanup succeeds.

For an in-flight user cancellation, the interrupted execution job only preserves files written by
the current cell as `INCOMPLETE` evidence. A PostgreSQL cancellation lease selects exactly one
replacement cancellation job to interrupt and delete the Runtime session and commit the
`CANCELLED` state and event. Claiming cancellation increments the Execution fence, so the former
execution Worker cannot write a late result. Duplicate reconciliation does not replace a live
local cancellation job. The cancellation claim waits for the active execution Worker to preserve
current-cell evidence and release its lease; a lost execution Worker is handled by lease expiry.
If the cancellation owner then disappears, another Worker may take over only after its cancellation
lease expires. Worker shutdowns that do not originate from `CANCEL_REQUESTED` remain owned by the
execution job and are classified as `WORKER_SHUTDOWN`.

## Retry strategies

- `FROM_FAILED_STEP` requires the same retained session, Runtime Target, and an unexpired retention
  window. Successful predecessor Steps remain unchanged. The retry creates a new Attempt and starts
  at `retry_from_sequence`.
- `FROM_START` clears the stale session and target assignment, resets every Step to `PENDING`, selects
  an eligible target again, starts a new session, and executes from sequence zero.
- `NOT_RETRYABLE` rejects `execution_retry`.

Both SINGLE strategies retry the same accepted Operation rather than creating another one. The
Operation returns from `FAILED` to `QUEUED`, then records the latest terminal result and current
Attempt ID. Immutable Attempt and Step Attempt rows preserve every previous try. Consequently a
single Operation can have multiple terminal Outbox events; their `event_id` values identify the
individual notifications.

If a retained target is temporarily `OFFLINE` between the retry request and Worker claim, Executor
keeps the Execution `QUEUED` and pinned to that target and session. A recovered `ACTIVE` or
operator-controlled `DRAINING` target can resume the failed Step. Executor confirms the retained
session still exists before executing code. A missing session records `RUNTIME_SESSION_LOST` with a
`FROM_START` strategy, but does not automatically run on another target; the caller must explicitly
retry. A missing or disabled target similarly records `RUNTIME_UNAVAILABLE` and requires an
explicit `FROM_START` retry. If the retention window expires while the target is unavailable, the
queued retry returns to `FAILED`, session cleanup is attempted, and
an `execution.completed` failure event is emitted if that queued retry attempt was closed.

## Worker shutdown and lease expiry

During application shutdown the Worker first stops Redis intake and queue reconciliation, rejects
new claims, and waits up to `EXECUTION_DRAIN_TIMEOUT_SECONDS` for its active jobs to finish. Their
heartbeats continue during this drain window. If the jobs finish, no shutdown failure is recorded.

After the drain deadline, each remaining in-flight job is cancelled. A job whose Step code is
already running on its kernel is handed over to another Worker (see below): the kernel is left
alone and no failure is recorded. Any other job attempts to interrupt and delete its session,
records a `WORKER_SHUTDOWN` failure, and commits the Attempt and Outbox event before database
disposal. Kernel cleanup is bounded by `EXECUTION_SHUTDOWN_CLEANUP_SECONDS` (20 seconds by
default), so an unresponsive Jupyter server does not prevent the database failure state from
being committed.

An ungraceful process loss cannot run that shutdown path. The surviving Worker that locks an expired
lease hands a running Step over in the same way. Without one, it records `LEASE_EXPIRED`,
increments `recovery_count`, marks the retry strategy `FROM_START`, and performs best-effort
abandoned-session deletion. Re-running reconciliation is idempotent because only `RUNNING` rows
with expired leases and no pending handover are eligible.

On process startup, this database fencing pass completes before the Worker reports `ACCEPTING` or
starts Redis intake. Missing owner/expiry fields on a `RUNNING` row are treated as an incomplete
lease and recovered by the same path. Runtime session deletion runs after the database barrier in a
background maintenance task; the persisted `PENDING` cleanup reservation continues consuming
Runtime capacity until cleanup is confirmed. Concurrent starting Pods use `FOR UPDATE SKIP LOCKED`,
so exactly one process records each recovery and its terminal events.

## Step handover between workers

The Jupyter extension runs each Step under a request ID and appends every output message to a
journal on the Jupyter server. Code is submitted at most once per request ID. A Worker reads the
journal over a WebSocket (`?after=N`), which replays earlier entries, marks `caught_up`, and then
streams live entries until a terminal entry.

Before submitting, the Worker records the request ID and the artifact baseline in
`execution_step_runs`, and marks the run submitted once the extension accepts it. That row is what
makes a Step transferable.

A handover starts when:

- a Worker shuts down (scale-in, rolling update) with the Step still running:
  reason `EXECUTOR_SHUTDOWN`, paused since the moment it let go;
- a Worker stops heartbeating and its lease expires (crash, OOM, partition):
  reason `EXECUTOR_UNRESPONSIVE`, paused since its last heartbeat.

In one transaction the Execution lease is cleared, its fencing token is incremented, an
`execution_handovers` row is written and `execution.step_handover_started` is emitted. Work
admission dispatches the released Step on the next poll of a Worker with a free slot, ahead of
new runs and oldest pause first; the journal keeps its output while it waits. The same Attempt continues; no retry or `recovery_count` increment is
recorded. A pending abort (timeout or cancellation) is not handed
over and keeps its failure path.

The Worker that claims the handover deletes the row, takes a new fence, skips Runtime preparation,
and follows the journal from the start into its own result directory. When the replay reaches
`caught_up` it emits `execution.step_handover_completed` with `paused_seconds` and whether the
Step finished while nobody was watching. The Step then completes normally. Step and Operation
deadlines stay absolute from their original start, so time spent in handover counts against them.
The journal is released only after the Step result is committed.

The previous owner is fenced out: its writes fail on the new token, and it never interrupts or
deletes a kernel it no longer owns.

The extension writes the terminal entry to a separate file beside the journal. It writes the whole
entry to a temporary file, fsyncs it off the event loop, and renames it into place. Followers see
the end only after that rename. If any of those steps fails, the Step ends as `LOST`, and a
restarted extension that finds no end file also reports `LOST`, so a refused `COMPLETED` never
appears later.

Every Step after an Execution's first one runs only on the first Step's kernel process. The
extension reports the process as `instance_id` when it accepts a request, and again when the same
request ID is resent. The Executor stores it in `executions.runtime_instance_id`. Later Steps send
it as `expected_instance_id`, and the extension refuses a restarted kernel with
`409 kernel_instance_changed` without sending the code. The Executor treats a start response
without a non-empty `instance_id` as damaged and asks again with the same request ID.

If the kernel itself is lost (the extension reports `LOST` or the journal returns 404), the Step
fails with `RUNTIME_SESSION_LOST`. A stream that cannot reconnect within
`JUPYTER_STREAM_RECONNECT_SECONDS` fails as a Runtime driver error. Either way, output received so
far is kept and the code is never replayed; an explicit retry is required. See [Runtime execution loss detection](runtime-execution-loss-detection.md).

## Runtime session cleanup

`runtime_session_cleanup_status` is one of:

- `NOT_REQUIRED`: there was no session to clean up, or a Tool-error session is intentionally retained;
- `PENDING`: lease recovery committed and cleanup is about to run;
- `SUCCEEDED`: the driver accepted session deletion and the current Execution session ID is cleared;
- `FAILED`: cleanup could not be confirmed; the historical Attempt retains its session ID.

Runtime cleanup progress is persisted in PostgreSQL and exposed through Execution/Attempt query
responses. It is not a separate public Redis event.

`runtime_abort_status` is one of `NOT_REQUIRED`, `PENDING`, `IDLE_CONFIRMED`, `SESSION_DELETED`,
`SESSION_MISSING`, or `FAILED`. It is stored on both the current Execution and immutable Attempt
history. Lease recovery and cancellation resolve a previously `PENDING` abort rather than leaving
an unknown state indefinitely. External consumers observe the final Step, Operation, and Execution
boundary events and query cleanup details when needed.

## Long-running cells

`JUPYTER_REQUEST_TIMEOUT_SECONDS` applies only to Jupyter REST operations such as health checks and
kernel creation. Cell execution uses the Jupyter WebSocket without an application-level receive
deadline, so a five-day cell is not cancelled by the 30-second REST timeout. WebSocket ping/pong
still detects a broken connection, which becomes `RUNTIME_UNAVAILABLE`.

The Executor heartbeat runs in a separate asynchronous task and continues to renew the PostgreSQL
lease while `execute_cell` is waiting for Jupyter output. When a renewal finds the lease taken
(typically after PostgreSQL was unreachable for longer than `EXECUTION_LEASE_SECONDS`), the job
stops at once instead of following its Step to the end: it frees its dispatcher slot, writes
nothing, and leaves the kernel, the handover and the outcome to the Worker that now owns the
Execution.

## Verification

Unit tests cover Tool and infrastructure retry state, Attempt read models, and idempotent lease
reconciliation. Local real-Jupyter tests are:

```bash
uv run python scripts/jupyter_retry_smoke.py
uv run python scripts/jupyter_retry_offline_recovery_smoke.py
uv run python scripts/jupyter_worker_recovery_smoke.py
JUPYTER_GATEWAY_ENDPOINT=http://127.0.0.1:8888 \
JUPYTER_GATEWAY_TOKEN=change-me-local-only \
uv run python scripts/jupyter_timeout_abort_smoke.py
```

The OFFLINE recovery smoke temporarily replaces the registered server endpoint with an unreachable
address, verifies the retry remains queued with the original server and kernel IDs, restores the
endpoint, and verifies the failed Step resumes on that kernel.

The Worker recovery smoke starts a long cell, stops the Worker, verifies classified cleanup, starts
a new Worker, retries from sequence zero, and checks immutable Attempt history.

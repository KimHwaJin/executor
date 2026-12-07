# Executor Maintenance

Executor-wide maintenance admission is stored in PostgreSQL. It is different from both a local
Worker shutdown drain and a Runtime Target drain:

- Executor maintenance drain blocks new Runtime allocation across every Executor Pod.
- Local Worker drain is an internal process-shutdown state exposed by `/workerz`.
- Runtime Target drain removes one registered Runtime server from new scheduling.

## REST API

Maintenance operations are operator-facing REST endpoints and are not exposed as MCP Tools.

```text
GET  /api/v1/maintenance
POST /api/v1/maintenance/drain
POST /api/v1/maintenance/activate
```

Both mutations require the standard `idempotency_key` body. The operator is the admin key's
`X-User-Id` header:

```json
{
  "idempotency_key": "maintenance-drain-20260826-1"
}
```

The response groups the persistent admission state, PostgreSQL workload counts, Runtime cleanup
counts, audit fields, and `safe_to_shutdown`:

```json
{
  "admission": {
    "state": "DRAINING",
    "accepting_new_executions": false,
    "version": 1
  },
  "workload": {
    "queued_execution_count": 2,
    "active_execution_count": 0,
    "cancel_requested_count": 0
  },
  "cleanup": {
    "unresolved_cleanup_count": 0,
    "active_runtime_session_count": 0
  },
  "active_run": null,
  "safe_to_shutdown": true,
  "created_by_client": null,
  "created_by": null,
  "updated_by_client": "ops-console",
  "updated_by": "operator-100",
  "created_at": "2026-08-26T00:00:00Z",
  "updated_at": "2026-08-26T00:01:00Z"
}
```

Queued Executions do not make shutdown unsafe because their specifications and state are durable
and no Runtime is allocated. Active, cancellation-in-progress, unresolved cleanup, or an owned
Runtime session makes `safe_to_shutdown=false`.

## Admission behavior

Drain does not reject `execution_submit`. A submitted Execution remains `QUEUED`; every Worker
checks and share-locks the singleton maintenance row in the same transaction that claims a new
Execution. Therefore, after the drain response commits, no Worker can begin a new Runtime
allocation. Redis notifications may be acknowledged because PostgreSQL remains the source of
truth and reconciliation resumes the queued work after activation.

Already-running work is not interrupted. A MULTI Execution that already owns a Runtime session may
continue or finalize while admission is draining. Cancellation and Runtime cleanup also remain
available.

Global drain deliberately does not make `/readyz` fail. The API must remain reachable for status,
cancellation, and activation. `/readyz` fails for a local process shutdown drain; `/workerz`
continues to describe only that local Worker.

## Current boundary

Maintenance Runs provide durable asynchronous stopping of active work:

```text
POST /api/v1/maintenance/runs
GET  /api/v1/maintenance/runs/{maintenance_run_id}
GET  /api/v1/maintenance/runs/{maintenance_run_id}/targets
```

Create a Run with the supported action:

```json
{
  "idempotency_key": "maintenance-stop-20260826-1",
  "action": "STOP_ACTIVE_EXECUTIONS"
}
```

Creation atomically changes global admission to `DRAINING`, captures the active Execution IDs, and
returns `202 Accepted` with a `maintenance_run_id` and target counts. Ordinary `QUEUED` Executions
without an owned Runtime session are not selected and remain queued for a later activation.

Every Run and target is stored in PostgreSQL. One Worker owns a Run through an expiring lease and
monotonic fencing token. It sends each target through the normal idempotent Execution cancellation
state machine, then observes cancellation and Runtime cleanup until all targets are stopped. If the
Worker disappears, another Worker claims the expired Run lease and continues only its unfinished
targets. This resumes the stop workflow; it does not resume interrupted user code.

Only one non-terminal Maintenance Run is allowed at a time. Target listing uses opaque cursor
pagination so a Run may safely contain many thousands of Executions. A Run remains `RUNNING` while
Runtime cleanup is unresolved; background cleanup and Run reconciliation can later complete it.
`GET /api/v1/maintenance` includes the current `active_run` reference so operators can rediscover
the Run ID after losing a client response or restarting Executor.

Unexpected Worker loss is reconciled independently of an operator-requested Maintenance Run. Each
new Worker fences expired `RUNNING` leases before accepting work, records `LEASE_EXPIRED`, and then
cleans the owned Runtime session asynchronously under the persisted cleanup reservation.

## Purging finished Executions

Nothing is purged automatically. An operator removes data of `SUCCEEDED`, `FAILED` and
`CANCELLED` Executions with one admin-only call:

```text
POST /api/v1/maintenance/execution-purges
```

```json
{
  "scope": "RECORDS",
  "tenant_id": "dtest-agent-service",
  "finished_before": "2026-09-01T00:00:00Z",
  "dry_run": true
}
```

| Scope | Removes | Keeps |
|---|---|---|
| `RECORDS` | Steps, Step attempts, events, diagnostics, the stored Step results under `executor/executions/{id}` | The Execution row (marked `records_purged_at`), its Attempts and Operations, Artifact rows and files |
| `ARTIFACTS` | Every PV Artifact file, including the Execution notebook, which is registered as a `NOTEBOOK` Artifact; the rows become `DELETED` | Steps, events, stored Step results and workspace files that are not Artifacts |
| `ALL` | The Execution, every record of it, its stored results and its whole workspace folder | Nothing |

Filters combine with AND: `tenant_id`, `user_id`, `project_id`, `session_id`, `execution_id`,
`finished_before`, `finished_after`, `statuses`. At least one of the first six is required, so
an empty body cannot select everything. `limit` (default 100, at most 500) bounds one call and
untried Executions go first in finish-time order. Storage failures move behind untried candidates for subsequent calls. `dry_run: true` returns
the same counts without removing anything.

The response reports `matched`, `eligible`, `purged`, `remaining` and `skipped` by reason:

- `runtime_session_held`: a kernel is kept for a retry or still awaits cleanup.
- `events_unpublished`: the Outbox has not yet published the Execution's events.
- `storage_unavailable`: filesystem or Runtime deletion failed. The database records remain eligible for retry. Some files may already be gone. Other candidates continue processing.

`ARTIFACTS` and `ALL` delete files through a Runtime Target, so they need a Jupyter image whose
extension has `POST /executor/storage/files/delete` and `/executor/storage/workspaces/delete`.
With an older image the call reports `storage_unavailable` and removes nothing. `RECORDS` needs
only the Executor. Each Execution is purged in its own transaction with files first, so an
interrupted call leaves every Execution either untouched or still selectable by the same request.

An Execution purged with `RECORDS` cannot be retried, and its Step, event and result reads return
empty lists. `ALL` also removes the Execution's rows from Maintenance Run target lists.

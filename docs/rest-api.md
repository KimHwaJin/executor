# Executor REST API

All endpoints are under `/api/v1`. Command endpoints return `202 Accepted`; PostgreSQL remains the
authoritative state store and execution happens asynchronously through the Worker stream.

| Method | Path | Purpose |
|---|---|---|
| POST | `/executions` | Create an Execution and its initial Operation |
| GET | `/executions` | Cursor-paginated Execution history |
| GET | `/executions/{execution_id}` | Current Execution detail |
| GET | `/executions/{execution_id}/result` | Consolidated Operations, Steps, Attempts, and Artifacts |
| POST | `/executions/{execution_id}/operations` | Append one Operation to a waiting MULTI Execution |
| POST | `/executions/{execution_id}/finalize` | Finalize a waiting MULTI Execution |
| POST | `/executions/{execution_id}/cancel` | Request cancellation |
| POST | `/executions/{execution_id}/retry` | Retry a retryable failed SINGLE Execution |
| GET | `/executions/{execution_id}/steps` | Current Step summaries |
| GET | `/executions/{execution_id}/steps/{step_id}` | One current Step with canonical result reference |
| GET | `/executions/{execution_id}/operations` | Operation history |
| GET | `/executions/{execution_id}/operations/{operation_id}` | One accepted Operation detail |
| GET | `/executions/{execution_id}/operations/{operation_id}/result` | Operation and all Step results |
| GET | `/executions/{execution_id}/operations/{operation_id}/steps` | Current Step summaries for one Operation |
| GET | `/executions/{execution_id}/attempts` | Attempt history |
| GET | `/executions/{execution_id}/attempts/{attempt_id}` | One immutable Attempt detail |
| GET | `/executions/{execution_id}/attempts/{attempt_id}/steps` | Immutable Step results for one Attempt |
| GET | `/executions/{execution_id}/events` | Integration event history |
| GET | `/executions/{execution_id}/diagnostics` | Cursor-paginated failure observations; [field contract](../dev_docs/execution-diagnostics.md) |
| GET | `/executions/{execution_id}/artifacts` | Artifact history |
| POST | `/executions/{execution_id}/artifacts` | Materialize Agent-authored text on Runtime storage |
| GET | `/artifacts` | Artifacts across Executions, newest first; see [Artifact list](#artifact-list) |
| GET | `/artifacts/{artifact_id}` | One registered Artifact and lineage |
| GET | `/artifacts/{artifact_id}/content` | Stream registered PV Artifact bytes with optional Range |
| GET | `/executions/{execution_id}/notebook` | Paginated Runtime-owned notebook summary or full cells |
| GET | `/executions/{execution_id}/notebook/cells/{cell_index}` | One complete Runtime-owned notebook cell |

## Authentication and identity

One ASGI middleware authenticates every request, REST and MCP alike. Only the probes
(`/healthz`, `/readyz`) and the API docs (`/docs`, `/redoc`, `/openapi`) skip it.
OpenAPI declares these headers on every route, so Swagger UI shows them as inputs and its
**Authorize** button sets `X-Api-Key`.

| Header | Rule |
|---|---|
| `X-Api-Key` | Required on every call. Matched by SHA-256 against `AUTH_CLIENTS`; missing or unknown is `401 UNAUTHENTICATED`. |
| `X-Tenant-Id` | Honored only for a `relay` key and only within its `allowed_tenants` (`["*"]` allows every valid tenant), otherwise `403 FORBIDDEN`. Format and reserved names (`dlq`, `work`) are `400 INVALID_IDENTITY` first. Without it the key's `tenant` applies; a key with neither is `400 INVALID_IDENTITY`. |
| `X-User-Id` | `^[a-z0-9][a-z0-9._-]{0,63}$`, lowercased first. Required for every write. |
| `X-Project-Id`, `X-Session-Id` | `^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$`, never `unscoped`; a session requires a project. |

An Execution is visible only when its tenant is the caller's tenant and, when `X-User-Id` is
sent, its `user_id` is that user. Anything else is `404`, so callers cannot probe other tenants.
A read without `X-User-Id` is a system call and sees the whole tenant. Artifact routes apply the
same rule through the Artifact's Execution.

`/workerz`, `/runtime-pools`, `/runtime-targets*`, `/maintenance*`, and `/event-streams*` need an `admin` key (`403` otherwise).
The same rule guards the MCP `runtime_target_*` tools.

```yaml
AUTH_CLIENTS:
  - name: pr-agentic-service
    key_sha256: ["<sha256 hex of the key>"]   # two entries during rotation
    tenant: dtest-agent-service
    relay: true
    allowed_tenants: ["*"]   # or a list of tenant names
  - name: ops
    key_sha256: ["<sha256 hex>"]
    admin: true
```

Write requests log `client`, `tenant_id`, and `user_id`; the key itself is never logged.

## Submit

```json
{
  "idempotency_key": "exec-1001",
  "lifecycle": {
    "operation_mode": "MULTI",
    "operation_wait_timeout_seconds": 600
  },
  "trigger": {
    "type": "INTERACTIVE"
  },
  "runtime": {"type": "JUPYTER", "profile": "basic"},
  "operation": {
    "operation_timeout_seconds": 600,
    "spec": {
      "schema_version": "1.0",
      "steps": [
        {
          "sequence": 0,
          "payload": {
            "type": "PYTHON_EXECUTE",
            "source": {"type": "INLINE", "content": "print('hello')"}
          },
          "step_timeout_seconds": 300
        }
      ]
    },
    "metadata": {}
  },
  "metadata": {}
}
```

The Execution's user, project, session, and tenant come from the identity headers above; a body
`context` or `tenant_id` is rejected with `422`. When project or session is absent, the Runtime
workspace uses the reserved path segment `unscoped`. The workspace lives under
`tenants/{tenant_id}/users/{user_id}/projects/{project}/sessions/{session}/executions/{id}`.

The tenant (`^[a-z][a-z0-9-]{1,62}[a-z0-9]$`, not `dlq` or `work`) is immutable and part of the
idempotency fingerprint. Its events go only to `{REDIS_EVENT_STREAM}.{tenant_id}`.

SINGLE rejects `operation_wait_timeout_seconds`. MULTI requires it and supports only INTERACTIVE
triggering. `operation_timeout_seconds` limits all Steps in that Operation; each
`step_timeout_seconds` limits just its Step.

## Event history and gap recovery

`GET /executions/{execution_id}/events`는 `event_sequence` 오름차순으로 공개 lifecycle
이벤트를 반환한다. Agent Subscriber가 Redis에서 순번 누락을 발견했을 때만
`after_sequence={last_event_sequence}`로 누락 구간을 조회한다. 응답이 여러 페이지면
`next_cursor`를 그대로 다음 요청의 `cursor`로 전달한다. 정상적인 연속 Redis 전달에는
이 API를 호출할 필요가 없다. 이벤트 Envelope와 payload는 영구 `execution_events`에서
반환되며, 단기 Outbox 전송 행이 정리된 오래된 이벤트는 `delivery=null`이다.

전체 이벤트 Envelope, 타입별 payload 및 소비 알고리즘은 다음 문서를 참고한다.

- [Redis Execution Event Contract 1.0](../dev_docs/executor-events.md)
- [Agent Execution Event Consumer Guide](../dev_docs/agent-execution-event-consumer-guide.md)

The command receipt includes Executor-owned IDs:

```json
{
  "execution_id": "...",
  "operation": {
    "operation_id": "...",
    "steps": [{"sequence": 0, "step_id": "..."}]
  },
  "state": {"status": "QUEUED", "version": 0},
  "created_by_client": "pr-agentic-service",
  "created_by": "7d1c2a8e-5b3f-4c9a-9e21-0f6a4b8c2d11",
  "updated_by_client": "pr-agentic-service",
  "updated_by": "7d1c2a8e-5b3f-4c9a-9e21-0f6a4b8c2d11",
  "created_at": "...",
  "updated_at": "..."
}
```

## Event Stream inspection

Admin keys can read the Redis event Streams as Redis holds them. PostgreSQL history above says
what Executor published; these say what the Stream contains and how far consumers got. They work
the same against Sentinel and a standalone Redis, use Executor's own Redis client and account,
and issue only `EXISTS`, `XINFO`, `XREVRANGE`, `XRANGE` and `XPENDING`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/event-streams` | Redis connection (`mode`, current `address`), retention, and every tenant's Stream with its consumer groups |
| GET | `/event-streams/{tenant_id}` | One Stream: length, first and last entry, groups with lag, pending and consumers |
| GET | `/event-streams/{tenant_id}/entries` | Entries newest first; `limit` (1-200, default 50), `before`, `execution_id`, `event_type` |
| GET | `/event-streams/{tenant_id}/groups/{group}/pending` | Unacknowledged entries oldest first; `limit` (1-100, default 50), `consumer`, `min_idle_ms` |

- Tenants come from PostgreSQL, not a Redis `SCAN`; a tenant whose Stream Redis does not hold is
  listed with `exists=false`, and its detail is `404 EVENT_STREAM_NOT_FOUND`, as is an unknown group.
- Page entries by passing `next_before` back as `before`. A request with `execution_id` or
  `event_type` reads at most 1000 entries, so it may return fewer than `limit` items together
  with a `next_before`; `next_before=null` means the Stream's start was reached.
- Entries are returned as stored, with `payload` parsed, and are not validated against the event
  contract. A pending entry that retention already trimmed has null event fields.
- Redis down, failing over or denying a command by ACL is `503 REDIS_UNAVAILABLE`.

## Append and finalize MULTI work

Append uses `POST /executions/{execution_id}/operations` with `idempotency_key`, the last observed
`expected_version`, optional `operation_timeout_seconds`, `spec`, and optional `metadata`.
The spec may contain one or more contiguous Steps. Executor runs every accepted Step and then
transitions to `WAITING_FOR_OPERATION`, where the Agent can inspect results and submit another
Operation.

Finalize uses `POST /executions/{execution_id}/finalize` with `idempotency_key` and
`expected_version`. Acceptance transitions to `FINALIZING`; the Worker asks the
selected Runtime Driver to persist its final execution record, releases the retained Runtime
session, and reaches a terminal state. The Jupyter driver writes the final notebook.

All list endpoints use opaque cursor pagination. Clients must return `next_cursor` unchanged.
OpenAPI is available at `/openapi`, Swagger UI at `/docs`, and ReDoc at `/redoc` unless
`DOCS_ENABLED=false`. The default is on for local runs and dev; stg and prd turn it off under
internal-network rules, and the routes then answer 404. Use the generated ReDoc HTML in
`dev_docs/` instead.

Execution history is always limited to the caller's tenant and, with `X-User-Id`, that user. It
can be further filtered by `project_id`, `session_id`, `trigger_type`, and `status`. Detail and
history items expose `tenant_id`, the Execution `context`, `trigger{type}`, and the submit `metadata` object, which `execution.completed`
also carries. Submit `metadata` holds at most 32 keys matching `^[a-z][a-z0-9_]{0,63}$` and
4096 serialized bytes. Executor accepts at most
`EXECUTION_MAX_STEPS_PER_OPERATION` Steps in one Operation and
`EXECUTION_MAX_STEPS_PER_EXECUTION` Steps across one Execution. The configured defaults are 100
and 1000. Going over either answers `422 INVALID_EXECUTION_SPEC`.

## Errors

Every error body is `{"error": {"code", "message", "details"}}`. `details` is always present
(`[]` when empty) and is filled when a request value is at fault: each entry has `location` (`body`, `header`, `query` or `path`, then the field path),
`message`, a stable snake_case `type`, and `context` with the numbers behind it (for example
`limit` and `actual`). Request-shape failures (`REQUEST_VALIDATION_ERROR`) and rule failures
(`INVALID_EXECUTION_SPEC`) both use 422 and this shape; 409 is kept for requests that are valid
but conflict with the current state or version. Unknown paths answer 404 `NOT_FOUND`, and a
known path with the wrong method answers 405 `METHOD_NOT_ALLOWED`. MCP Tool errors read `[CODE] message
details=[...]` with the same JSON. The full list of types is in
[dev_docs/errors.md](../dev_docs/errors.md).

Execution detail exposes notebook projection separately under `workspace.notebook_projection`.
The state begins as `NOT_STARTED`, becomes `PENDING` only while a projection is attempted, and
finishes as `SUCCEEDED` or `FAILED`. Code execution and its shared-volume result remain successful
even when this user-facing notebook projection fails.

## Artifact list

`GET /artifacts` lists Artifacts of the caller's tenant without naming an Execution, newest
first. It follows the Execution list's owner rule: with `X-User-Id` a caller sees only its own
Artifacts, and a system caller may pass `user_id`. Filters combine:

| Query | Meaning |
|---|---|
| `user_id`, `project_id`, `session_id` | Owner and scope of the producing Execution |
| `execution_id` | One Execution |
| `status` | `AVAILABLE`, `INCOMPLETE` or `DELETED`; omitted returns all |
| `created_after`, `created_before` | Artifact registration time, ISO 8601 (`after` inclusive) |
| `cursor`, `limit` | Cursor pagination, `limit` up to 1000 |

Each item names its Execution in `produced_by.execution_id`. Artifacts stay listed after a
`RECORDS` purge of their Execution (see [Executor Maintenance](executor-maintenance.md#purging-finished-executions));
an `ARTIFACTS` purge leaves the rows with `status=DELETED`.

## Result retrieval and report materialization

Redis events are wake-up notifications. Step events contain `output_summary`,
`result_available=true`, and a `result_ref`, but never full text or image payloads. After an
Operation or terminal event, the Agent calls the matching compact result endpoint. The Execution
Result contains only the Execution state/version, compact Operations and current Steps, Attempt
summaries, and Artifact summaries. The Operation Result uses the same compact Operation and Step
models. Step results return the bounded summary plus a `SHARED_PV` reference. The Agent safely
resolves the relative manifest path under its configured shared root and verifies every checksum
before using text, structured data, image, or binary files. There is no public Step output-body
REST API and no equivalent MCP Tool; Redis, PostgreSQL, and LLM Tool results remain bounded.
Direct current-Step detail is also REST-only in this contract; MCP clients use the compact Result
Tools. This is an intentional surface difference rather than an omitted Tool.

`POST /executions/{execution_id}/artifacts` accepts idempotent Agent-authored UTF-8 content from an
INLINE source or input-PV PATH. `DATASET` and `MODEL` are intentionally excluded from this
text-materialization command; Runtime code or the Artifact Manifest registers those outputs. A
REPORT defaults to `reports/final-report.md`; callers do not
choose an arbitrary Runtime target path. `append_to_notebook=true` also appends the Markdown as a
notebook cell. Materialization is allowed only after a successful Execution.

`GET /artifacts/{artifact_id}/content` is separate from Step-result retrieval. It streams a
registered PV Artifact without buffering the complete body and supports one `Range: bytes=...`
request. S3 content has a stable unsupported response until an S3 adapter or redirect policy is
configured. Raw Artifact byte download is intentionally REST-only; MCP returns metadata.

Omitting `Range` returns the **current complete file** (`200`), not the byte count captured when
the Artifact was registered. A valid single range returns `206`; an unsatisfiable/unsupported
range returns `416` with `Content-Range: bytes */<current-size>`. Empty files return an empty `200`
without Range. Length, range, SHA-256 and ETag come from one opened Runtime file, not DB metadata.
Artifact list/detail metadata remains the registration observation; downloading does not mutate
historical evidence, audit fields, or Execution events. No DB migration is required.

The managed `notebooks/execution.ipynb` is registered as an Execution-scoped
`NOTEBOOK`/`AVAILABLE` Artifact as soon as preparation first saves it. It is
downloadable during running, MULTI waiting, failure and cancellation as well as
success. Availability does not assert execution success or complete cell output.
Repeated Executor saves refresh the observed metadata under the same Artifact ID
without creating Step/Attempt snapshots. These producer references are null for
new notebook entries. Manual edits are read at download time without changing
Step-result evidence. Previously unregistered historical files are not backfilled.

The Runtime hashes that descriptor with bounded reads before sending headers, then streams the
requested bytes from the same descriptor. This preserves a full-file SHA-256/strong ETag but adds
one full-file read before **each** request (including small Range requests); no entire-file RAM
buffer or download copy is created. Atomic notebook replacement preserves an existing reader on
POSIX. Arbitrary in-place writes by users/tools are not snapshot-isolated: detected changes fail
setup or abort an incomplete stream. Finish saving before downloading such files. Multiple Range
requests open independently; compare ETags and discard/restart parts if they differ.

For BFF proxy requirements, error handling and examples, see
[`dev_docs/get-artifact-content.md`](../dev_docs/get-artifact-content.md).

Notebook reads are audit and convenience APIs, not the authoritative Agent result channel.
`view=SUMMARY` is the default and returns source previews and output summaries without raw output
bodies. `view=FULL` returns complete source and every notebook output for each cell in the requested
page. The single-cell endpoint is always full. Notebook pagination requires `1 <= limit <= 200`.

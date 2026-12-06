# Deferred Decisions

This document is the source of truth for Executor topics intentionally postponed until the Agent
and analysis teams agree on their contracts. Search for `Status: DEFERRED` to find open items.
When a decision is resumed, update its status, decision, owner, and affected implementation before
changing code.

Allowed statuses are `DEFERRED`, `DECIDED`, `IMPLEMENTING`, and `DONE`.

## DD-001: Materializing analysis Tool return values

- Status: DEFERRED
- Area: Agent code generation, analysis Tool contract, Jupyter runtime, Executor validation
- Deferred on: 2026-08-09
- Resume when: the Agent, Executor, and analysis teams agree on who inserts persistence behavior
  and how the approved plan maps to the final notebook cells

### Context

Analysis-provided preprocessing Tools return in-memory values such as DataFrames. They do not
accept a storage path and do not contain persistence code. The analysis team can identify which
Tool return values must be stored, but the platform contract for performing that storage is not
yet agreed.

### Agreed constraints

- Whether a preprocessing result must be stored is determined by a deterministic platform policy,
  not by an unconstrained LLM decision.
- Analysis Tools should not be forced to accept an Executor Asset ID or platform-specific storage
  path solely for persistence.
- The Agent-approved plan, executed notebook cells, ExecutionSteps, and final notebook must remain
  traceable without unexplained hidden user-code changes.
- Large datasets must be written through Jupyter shared storage or object storage; they must not be returned
  through MCP, HTTP, Redis, or Jupyter WebSocket payloads.
- A required output that cannot be materialized must not be reported as a fully successful stored
  result.

### Questions still open

- Whether persistence calls are compiled into Agent-produced cells, injected by an Executor-owned
  wrapper, implemented with a Jupyter extension/hook, or handled by another agreed mechanism.
- How one logical ExecutionPlan Step maps to visible notebook cells and platform-only bootstrap or
  post-processing operations.
- The machine-readable Tool output contract, including return selectors for scalar, tuple, mapping,
  model, and DataFrame outputs.
- Which component owns serializers and their version compatibility across the two kernel
  environments.
- How persistence failures affect Step state and dynamic replanning.

### Explicitly excluded until resumed

- No `executor_runtime` package is introduced.
- Executor does not serialize arbitrary in-memory Tool returns.
- Executor does not inject persistence cells or rewrite approved cells.
- Directory discovery and Artifact Manifest ingestion remain evidence-collection mechanisms; they
  do not turn an in-memory return value into a file.

## DD-002: Reusable Asset promotion and sharing scope

- Status: DEFERRED
- Area: Agent/API Asset catalog, Executor Artifact metadata, Jupyter shared-storage lifecycle
- Deferred on: 2026-08-09
- Depends on: DD-001
- Resume when: preprocessing storage policy and user-versus-project reuse policy are approved

### Context

Executor currently owns immutable execution evidence as `ExecutionArtifact`. The Agent/API service
is expected to own the user-facing `Asset` catalog. It is not yet decided whether processed data is
reusable across all projects owned by the same user or only within its source project.

### Agreed constraints

- Raw immutable daily source data is shared and stored in S3.
- Processed data is isolated by user and stored on Jupyter shared storage.
- Only successful results may become reusable Assets; failed or cancelled execution output is not
  promoted.
- Executor and Agent/API own separate database tables and exchange durable events rather than
  sharing tables.
- ExecutionArtifact lineage must retain the producing Execution, Attempt, Step, Tool, parent data,
  parameters, creator, timestamps, location, size, format, checksum, and status where available.
- Tools are not required to receive an Asset ID before execution.

### Questions still open

- Default catalog visibility: `USER` or `PROJECT`.
- Whether promotion is automatic from a resolved submission policy or initiated by a later explicit
  command.
- Physical promotion strategy for large files: atomic move, reflink/hard link where supported,
  copy, or stable canonical output path.
- Deduplication identity and how repeated executions link to an existing Asset.
- Cleanup interaction between execution-scoped output and promoted reusable data.

### Explicitly excluded until resumed

- No Asset promotion API or MCP Tool.
- No automatic move or copy into a reusable Asset directory.
- No user/project visibility rule in Executor.
- Agent/API Asset CRUD remains outside this repository.

## DD-003: Additional audit attribution

- Status: DEFERRED
- Area: public mutation contracts, background operations, audit attribution
- Deferred on: 2026-08-10, revised 2026-11-03 (body `actor` removed)
- Resume when: an external caller or operational requirement needs attribution beyond the
  calling user and API key client

### Current decision

- Requests carry no body `actor`. Audit columns record `*_by` from the `X-User-Id` header and
  `*_by_client` from the authenticated API key client name.
- Executor-created child records inherit the user and client of the command that caused them.
- Executor background maintenance that has no new external command leaves audit fields null
  while retaining its operational identity in logs and traces.

### Questions still open

- Which stable service-instance identity should be persisted for automatic health probes, recovery,
  reconciliation, and Outbox publication updates.
- Whether a batch schedule identity should be recorded separately from the owning user.

### Explicitly excluded until resumed

- No body-supplied attribution.
- No fabricated system user IDs for autonomous Executor maintenance.

## DD-004: REST idempotency key transport

- Status: DECIDED
- Area: REST mutation contracts, MCP Tool contracts, client retry behavior
- Decided on: 2026-10-22
- Revisit when: a third-party client, an API gateway that enforces idempotency, or a mutation
  without a request body appears

### Decision

- REST and MCP both carry `idempotency_key` in the request body and map to the same
  `Command.idempotency_key`. One Pydantic contract serves both transports, and validation,
  conflict detection and logging stay identical.
- Callers create the key before sending a command; Executor never issues one. The Agent/API
  service creates keys for interactive commands and the Batch service for batch commands.
- A retry of the same logical command reuses the same key and payload. Reusing a key with
  different content is rejected as a conflict.

### Why not the `Idempotency-Key` header

The header pays off when generic HTTP infrastructure handles idempotency: public APIs used by
many unknown clients, gateways that deduplicate by header, client libraries that add the header to
retries, or mutations without a body. Executor has none of these: its callers are the in-house
Agent and Batch services on a closed network, every mutation already has a body, and MCP has no
headers. A header would add a second transport form without removing the body field from MCP.

If one of the revisit conditions appears, accept the header as an alternative REST form,
normalise it into the same `Command.idempotency_key`, and reject requests whose header and body
values differ. Persistence and uniqueness rules do not change.

## DD-005: MULTI Runtime-state recovery and replay

- Status: DEFERRED
- Area: MULTI execution, Runtime checkpointing, Agent replanning, infrastructure recovery
- Deferred on: 2026-08-13
- Resume when: the Agent and Executor teams approve how a replacement Runtime reconstructs prior
  in-memory state

### Current decision

- A MULTI Tool error completes the current Operation as `FAILED`, returns the Execution to
  `WAITING_FOR_OPERATION`, and accepts a new correction Operation on the retained session.
- Loss of the retained Runtime session or other infrastructure failure that makes its state
  untrustworthy is terminal and `NOT_RETRYABLE`.
- `execution_retry` is restricted to SINGLE executions.

### Questions still open

- Whether recovery replays every previously successful Step, restores a Runtime-native checkpoint,
  or starts a completely new Execution.
- How to detect and prevent duplicate external side effects during replay.
- Whether replay uses the original code and inputs or a newly approved Agent plan.
- Which Artifacts and outputs from the abandoned Runtime remain authoritative.

### Explicitly excluded until resumed

- No automatic MULTI replay on a replacement Runtime.
- No inference that a new kernel can continue from prior in-memory variables.
- No reuse of SINGLE `FROM_START` semantics for MULTI.

## DD-006: Declaring and discovering Step-produced Artifacts

- Status: DEFERRED
- Area: Execution Step contract, Agent planning, analysis Tool contract, Jupyter workspace,
  Artifact registration
- Deferred on: 2026-08-21
- Related to: DD-001
- Resume when: the Agent, Executor, and analysis teams agree on how an executed Step identifies
  files that must become tracked Artifacts

### Context

Agent-authored content such as a final Markdown report can be materialized explicitly through an
Artifact command using `INLINE` or Agent/Executor shared-input `PATH` content. Runtime-produced
Artifacts are different: Python executed by a Step may create plots, models, datasets, metrics, or
other files inside the Jupyter execution workspace. Executor needs a deterministic way to know
which created files are intended Artifacts and which Step produced them.

Adding `declared_artifacts` to every Step is one candidate, but it has not been accepted. Static
declarations may not represent Tools that choose filenames dynamically, return in-memory values,
or create a variable number of outputs. Blindly scanning the whole workspace after each Step is
also ambiguous and can be expensive.

### Agreed constraints

- Artifact registration must retain Execution, Attempt, Step, Tool, storage, checksum, creator,
  timestamps, and available lineage references.
- Runtime-generated files remain on Runtime-owned Jupyter storage; large content must not pass
  through HTTP, MCP, Redis, or PostgreSQL JSON fields.
- Agent callers do not choose arbitrary Jupyter target directories. Executor owns canonical
  workspace directories such as `reports/` and `artifacts/<type>/`.
- A final report may use an explicit Artifact materialization command, but that does not determine
  how arbitrary Python Step outputs are discovered.
- Missing required output and Artifact registration failure must have explicit state semantics;
  they must not be silently reported as successful stored output.
- The design must not reintroduce unexplained hidden code cells or break traceability between the
  approved Step and the final notebook.

### Candidate approaches requiring review

- Static Step declarations containing expected Artifact type, name, media type, and canonical
  relative path.
- A Runtime-written Artifact Manifest that reports the actual dynamic files created by a Step.
- A standardized analysis Tool return/output contract interpreted by an agreed Runtime adapter.
- A narrow before/after directory-delta check used only as supporting evidence, not as the sole
  Artifact intent signal.
- A hybrid in which static declarations define required outputs and a Runtime Manifest resolves
  their actual paths and metadata.

### Questions still open

- Whether Artifact intent is declared by Agent planning policy, analysis Tool metadata, or both.
- How Python code learns its canonical Artifact output location without Tool-specific platform
  parameters or hidden source rewriting.
- How dynamic filenames, multiple outputs, optional outputs, and directory-shaped datasets are
  represented.
- Whether an undeclared file may be registered and whether an unfulfilled declaration fails only
  Artifact registration, the Step, the Operation, or the whole Execution.
- When checksum, file size, schema, and row/column metadata are collected and how retries remain
  idempotent.
- Whether report materialization and Runtime-produced Artifact registration share one public
  command contract or only the same underlying Artifact model.

### Explicitly excluded until resumed

- No `declared_artifacts` field is added to the public Step contract yet.
- No whole-workspace or whole-directory scan is treated as authoritative Artifact discovery.
- Executor does not infer Artifact intent only from filename extensions or newly created files.
- No arbitrary in-memory Tool return serialization is implemented; DD-001 remains authoritative.
- No automatic promotion from ExecutionArtifact to a reusable Agent-owned Asset is introduced.

## DD-007: Rebuilding a missing or damaged execution notebook

- Status: DEFERRED
- Area: shared execution results, notebook projection, maintenance and reconciliation
- Deferred on: 2026-08-24
- Resume when: an operational requirement or failure test demonstrates that a completed notebook
  must be repaired after its normal materialization has finished

### Context

Executor-managed notebooks are written through authenticated Jupyter operations rather than the
Jupyter Contents checkpoint flow. PostgreSQL retains authoritative fenced Execution metadata,
while each Step Attempt retains its source, terminal manifest, and complete native output files on
the Agent/Executor shared volume. Executor does not create Jupyter checkpoints; they are not a
recovery dependency.

The current execution path materializes or updates the notebook when a Step finishes. It does not
later detect or automatically repair an `execution.ipynb` file that an operator or external process
deletes, corrupts, or replaces after materialization.

### Agreed constraints

- Rebuilding means projecting the latest PostgreSQL-authoritative, correctly fenced Step Attempt
  manifests and files into a notebook; it does not execute code again.
- Rebuilding must not recreate datasets, models, reports, plots, or other Artifacts and must not
  require a live kernel.
- The reconstructed notebook covers Executor-managed cells. User-added or manually modified
  JupyterLab cells are not recoverable unless a separate user-edit persistence contract is adopted.
- A retry or correction selects the latest authoritative Attempt rather than restoring the first
  notebook version or a stale Jupyter checkpoint.
- Shared result retention must not expire content that an approved rebuild policy still promises to
  recover.

### Questions still open

- Whether verification and rebuild are an operator command, an internal maintenance endpoint, or
  an automatic reconciliation action.
- Which conditions trigger repair: missing file, invalid notebook JSON, checksum mismatch, stale
  fencing metadata, missing managed cells, or incomplete output projection.
- How a running MULTI Execution reconstructs prepared but unexecuted cells alongside terminal
  shared-volume output.
- Which event, audit, and idempotency records a maintenance rebuild produces.

### Explicitly excluded until resumed

- No public REST API or MCP Tool for notebook rebuild.
- No background notebook verification or automatic repair loop.
- No reintroduction of Jupyter notebook checkpoints as an Executor durability mechanism.
- No guarantee that arbitrary manual notebook edits survive reconstruction.

## DD-008: Execution deletion with independently retained Artifacts

- Status: PARTLY DECIDED
- Area: Execution lifecycle, Artifact ownership, history and file retention
- Deferred on: 2026-09-06
- Partly decided on: 2026-12-06
- Resume when: product requirements for deletion and retained Artifact discovery
  have been collected and approved

### Current decision

An operator-requested purge now exists: `POST /api/v1/maintenance/execution-purges`
(admin keys only), described in
[Executor maintenance](executor-maintenance.md#purging-finished-executions).

- It takes only finished Executions, selected by tenant, user, project, session,
  Execution ID, finish time or status, in bounded batches with a dry run.
- `RECORDS` deletes Steps, Step attempts, diagnostics, events and stored Step results,
  and marks the Execution `records_purged_at`. The Execution row, its Attempts and
  Operations, and its Artifacts stay, so Artifacts remain listed and downloadable.
- `ARTIFACTS` deletes Artifact files and marks the rows `DELETED`; `ALL` removes the
  Execution, its workspace and every record.
- Nothing is purged automatically.

The questions below that this does not answer stay open: user-facing deletion, a
retention schedule, and Artifacts managed independently of their Execution.

### Context

Users may want to delete Execution management history, including subordinate
Operations, Steps, Attempts, diagnostics and database events, while keeping
Artifacts independently discoverable and downloadable. This is a candidate
requirement, not an approved deletion API contract. The user explicitly asked
to record it as future work and defer implementation until requirements arrive.

Today Artifact rows cascade on Execution/Attempt deletion, and Artifact
downloads obtain Runtime information from the Execution. These dependencies
must be addressed before deleting history while retaining usable Artifacts.

### Questions still open

- Logical versus physical history deletion, allowed lifecycle states, and
  treatment of retained retry kernels and unresolved cleanup reservations.
- Whether an Artifact becomes independently managed, which source IDs and
  human-readable origin summaries survive, and how users discover results
  after their original Execution is gone.
- Whether and how user/project/session/Task context is retained as a snapshot.
- Retention of Agent/Executor shared-PV source snapshots, native cell outputs
  and manifests versus Jupyter-owned notebooks, reports and plot files.
- Outbox publication, already delivered Redis events,
  idempotency records, and maintenance-history references during deletion.
- Safe file ownership boundaries and protection of retained Artifacts, their
  supporting files, and caller-owned input source files.

### Explicitly excluded until resumed

- No user-facing Execution DELETE API and no background or scheduled cleanup; the
  operator purge above is the only deletion path.
- No Artifact ownership/schema refactoring based only on this discussion.
- Previously discussed endpoints and provenance fields remain proposals.

## DD-009: Execution timing metrics and timeout contract alignment

- Status: DEFERRED
- Area: Execution/Operation/Step timing, API contracts, persistence
- Deferred on: 2026-09-21
- Resume when: request timeout boundaries and lifecycle policies are agreed
- Decision: record elapsed-time measurement options first; decide implementation
  together with API timeout behavior. No new timing fields, migrations, or
  execution behavior changes are authorized by this discussion alone.
- Review: [Execution 시간 정책 검토](history/execution-time-contract-review.md).
- Open: distinguish total elapsed, scheduling wait, execution processing,
  Agent/retry wait, and runtime elapsed time; determine which existing timestamps
  suffice and which intervals require durable measurement. Do not label
  Executor-observed wall time as pure code computation time.

## DD-010: Execution-scoped Python package installation

- Status: DEFERRED
- Area: Execution request contract, Jupyter runtime image and extension, Agent error handling
- Deferred on: 2026-10-19
- Resume when: runtime package installation during Agent executions becomes a confirmed requirement
- Decision: do not grant write access to standard kernel venvs or copy kernels. If required,
  implement Executor-owned installation into an execution-local `.pkgs/` directory appended to
  `sys.path` through a `.pth` hook. No API, image, or execution behavior change is authorized by
  this review alone.
- Review: [실행 중 Python 패키지 추가 설치 검토](history/runtime-package-installation-review.md).
- Open: package allowlist ownership, per-profile constraints generation, duplicate dependency
  disk usage, `.pkgs/` cleanup policy, and whether mid-execution additions are in scope.

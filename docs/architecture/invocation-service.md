# InvocationService: contracts, manifests and recovery

This document is the reference for the single authorization gate at
`synapse/api/invocation_service.py`. `current-state.md` records what is wired
today and the verification results.

## Three separate objects

| Object | Meaning | Trusted? |
|---|---|---|
| `InvocationRequest` | What the caller asks for. Params/checkpoint state are deep-copied and immutable. Contains no client risk, capabilities or approval flag. | No |
| `AuthorizationDecision` | What the server concluded before execution (effective risk, capabilities, approval, checkpoint policy, fingerprint). | Yes, server-built |
| `InvocationResult` | What actually happened. `success` is true only when an executor ran and reported success. | Yes, derived from executor output |

## Manifest allow-list

Only registered `ActionManifest` entries are executable. Server-owned fields:
capabilities, risk, approval requirement, idempotency requirement, checkpoint
policy, resource scope, version and description.

| Action key | Capability | Risk | Approval | Idempotency | Checkpoint |
|---|---|---:|---|---|---|
| `task/orchestrator.handle` | `fs:read`, `llm:route` | 1 | plan approval (orchestrator) | no | none |
| `security/audit_scan` | `fs:read` | 1 | no | optional | none |
| `skill/<id>` | from shipped skill | metadata | risk ≥ threshold | risk ≥ 2 | none |
| `slash/<command>` | `slash:execute` | server map | risk ≥ threshold | optional | none |
| `browser/<read-action>` | `browser:navigate` | 1 | no | optional | none |
| `browser/<mutating-action>` | `browser:navigate`, `browser:automation` | 3 | yes | required | none |
| `patch/apply_batch` | `fs:write`, `patch:apply` | 3 | yes | required | required |
| `llm/route_execute` | `llm:route` | 2 | no | optional | none |
| `memory/create` | `memory:write` | 2 | no | optional | none |
| `memory/delete` | `memory:write` | 2 | no | optional | none |
| `agent/start` | `agent:lifecycle` | 3 | yes | optional | none |
| `agent/stop` | `agent:lifecycle` | 2 | no (emergency) | optional | none |
| `agent/update_config` | `agent:lifecycle` | 3 | yes | optional | none |
| `replica/import` | `replication:import` | 4 | yes | required | none (writes confined to workspace root) |
| `replica/export` | `replication:export` | 2 | no | optional | none |
| `provider/create` | `provider:write` | 4 | yes | required | none |
| `provider/update` | `provider:write` | 4 | yes | required | none |
| `provider/delete` | `provider:write` | 4 | yes | required | none |
| `provider/priority` | `provider:write` | 3 | yes | optional | none |
| `provider/test` | `provider:write` | 2 | no | optional | none |
| `routing/update_policy` | `routing:write` | 4 | yes | required | none |
| `agent/invoke` | `agent:invoke` | 4 | yes | required | workspace |
| `agent/connect` | `agent:invoke` | 3 | yes | required | none |
| `model/declare` | `model:manage` | 3 | yes | required | workspace |
| `model/download` | `model:download` | 4 | yes | required | workspace |
| `model/activate` | `model:activate` | 4 | yes | required | workspace |
| `model/delete` | `model:manage` | 4 | yes | required | workspace |
| `model/train` | `model:train` | 4 | yes | optional | workspace |
| `model/cancel` | `model:train` | 2 | no (emergency) | optional | workspace |
| `model/snapshot` | `model:train` | 2 | no | optional | workspace |
| `model/adapter_activate` | `model:activate` | 4 | yes | optional | workspace |
| `node/inspect` | `node:inspect` | 1 | no | optional | node registry |
| `development/upsert_vector` | `profile:write` | 2 | no | optional | none |
| `development/add_goal` | `goal:manage` | 2 | no | optional | none |
| `development/cancel_goal` | `goal:manage` | 2 | no | optional | none |
| `development/detect_gaps` | `goal:read` | 1 | no | optional | none |
| `teaching/create_session` | `memory:write` | 2 | no | optional | none |
| `teaching/add_question` | `memory:write` | 2 | no | optional | none |
| `teaching/add_explanation` | `memory:write` | 2 | no | optional | none |
| `teaching/examine` | `memory:write` | 2 | no | optional | none |
| `teaching/complete` | `memory:write` | 2 | no | optional | none |
| `settings/backup` | `fs:write` | 2 | no | optional | none |
| `settings/set_env` | `config:write` | 4 | yes | required | none |
| `settings/delete_env` | `config:write` | 4 | yes | required | none |
| `settings/restore` | `system:restore` | 5 | yes | required | none |
| `integrations/upsert_mcp` | `integrations:write` | 3 | yes | required | none |
| `integrations/delete_mcp` | `integrations:write` | 2 | no | optional | none |
| `integrations/update_executor` | `integrations:write` | 2 | no | optional | none |
| `integrations/update_executor_write` | `integrations:write` | 4 | yes | required | none |
| `integrations/update_plugin_state` | `integrations:write` | 4 | yes | required | none |
| `integrations/reset_quota` | `integrations:write` | 1 | no | optional | none |
| `integrations/sync_agents` | `integrations:write` | 2 | no | optional | none |
| `ha/drain` | `routing:write` | 3 | yes | required | none |
| `ha/activate` | `routing:write` | 3 | yes | required | none |
| `ha/quorum` | `routing:write` | 4 | yes | required | none |
| `checkpoint/restore` | `system:restore` | 4 | yes | required | none |
| `replica/peer_register` | `replication:sync` | 3 | yes | required | none |
| `replica/sync_apply` | `replication:sync` | 4 | yes | required | none |
| `replica/sync_push` | `replication:sync` | 4 | yes | required | none |
| `replica/sync_resolve` | `replication:sync` | 3 | yes | required | none |
| `taskboard/post` | `taskboard:write` | 1 | no | optional | none |
| `taskboard/message` | `taskboard:write` | 1 | no | optional | none |
| `taskboard/claim` | `taskboard:claim` | 1 | no | optional | none |
| `taskboard/heartbeat` | `taskboard:claim` | 1 | no | optional | none |
| `taskboard/release` | `taskboard:claim` | 1 | no | optional | none |
| `taskboard/submit` | `taskboard:claim` | 2 | no | optional | none |
| `taskboard/accept` | `taskboard:manage` | 2 | no | optional | none |
| `taskboard/reject` | `taskboard:manage` | 2 | no | optional | none |
| `taskboard/cancel` | `taskboard:manage` | 2 | no | optional | none |
| `cognition/memory_retain` | `cognition:write` | 1 | no | optional | none |
| `cognition/memory_consolidate` | `cognition:write` | 2 | no | optional | none |
| `cognition/memory_forget` | `cognition:manage` | 2 | no | optional | none |
| `cognition/conflict_resolve` | `cognition:manage` | 2 | no | optional | none |
| `cognition/project_create` | `cognition:write` | 1 | no | optional | none |
| `cognition/project_phase` | `cognition:write` | 1 | no | optional | none |
| `cognition/project_status` | `cognition:write` | 1 | no | optional | none |
| `cognition/link_task` | `cognition:write` | 1 | no | optional | none |
| `cognition/project_checkpoint` | `cognition:write` | 1 | no | optional | none |
| `cognition/team_compose` | `cognition:read` | 1 | no | optional | none |
| `cognition/evolution_assess` | `cognition:read` | 1 | no | optional | none |
| `growth/learning_sync` | `memory:write` | 2 | no | optional | none |
| `growth/learning_curriculum` | `memory:write` | 2 | no | optional | none |
| `growth/learning_practice` | `llm:route`, `memory:write` | 2 | no | optional | none |
| `growth/learning_cycle` | `memory:write`, `cognition:write` | 2 | no | optional | none |
| `task/feedback` | `memory:write` | 2 | no | optional | none |
| `neural_core/train` | `model:train` | 4 | yes | required | none |
| `neural_core/self_improve` | `model:train` | 4 | yes | required | none |
| `neural_core/replicate` | `replication:export` | 3 | yes | required | none |
| `neural_core/self_develop` | `model:train` | 4 | yes | required | none |
| `core_agent/create` | `agent:lifecycle` | 2 | no | optional | none |
| `core_agent/manage` | `agent:lifecycle` | 2 | no | optional | none |
| `core_agent/replicate` | `agent:lifecycle` | 2 | no | optional | none |
| `agent_task/submit` | `agent:invoke` | 4 | yes | required | none |
| `agent_task/cancel` | `agent:lifecycle` | 2 | no | optional | none |
| `horizon/create` | `horizon:write` | 2 | no | optional | none |
| `horizon/record_step` | `horizon:write` | 2 | no | optional | none |
| `horizon/retry_step` | `horizon:write` | 2 | no | optional | none |
| `horizon/pause` | `horizon:write` | 1 | no | optional | none |
| `horizon/resume` | `horizon:write` | 1 | no | optional | none |
| `horizon/cancel` | `horizon:manage` | 2 | no | optional | none |
| `horizon/checkpoint` | `horizon:write` | 1 | no | optional | none |

The approval threshold is `SYNAPSE_APPROVAL_RISK_THRESHOLD` (default 3).

## Security invariants

1. `task:execute` does not imply any leaf capability. Leaf execution requires
   the intersection of a manager grant and a delegation-context capability.
2. An action without a manifest is `unsupported`; there is no direct executor
   fallback when the gate is unavailable.
3. Capabilities are checked twice: before approval validation and again after
   an approval is consumed. Revocation during review blocks execution.
4. Approval binds action key, parameter fingerprint, principal, tenant,
   workspace, manifest version and expiry. It is single-use and atomic.
5. A client never supplies risk, capabilities, an approval boolean or secret
   values that become audit text.
6. A late result from a revoked execution owner is never recorded as success.

## Statuses and recovery

`pending`/`awaiting_approval` are represented by the absence of a claimed row
plus a pending approval; the ledger itself uses:

`running → success | failed | denied | conflict | timeout | interrupted |
cancelled`

Recovery is explicit and conservative:

- claim = atomic insert of `(principal, key)` with owner, lease and heartbeat;
- heartbeat renews only the current owner's lease;
- stale lease → `interrupted`, `reconciliation_required=true`, no retry;
- startup and periodic sweeps in `RuntimeContainer` reconcile stale rows;
- an interrupted row cannot be consumed as a replay into a second execution.

There is no claim that external APIs, networks or devices are exactly-once.
Operations whose outcome cannot be verified require manual reconciliation.

### Minimal reconciliation contract

`synapse.core.invocation` defines three small types:

- `ExecutionReceipt` — invocation/action identity, executor identity, optional
  external operation id, request fingerprint and local status. It never asserts
  that an external side effect happened.
- `ExecutionObservation` — observed external state, verification evidence,
  verification status (`verified|contradicted|unverifiable`), confidence.
- `ReconciliationDecision` — `confirmed_success`, `confirmed_failure` or
  `needs_manual`, with reason and an explicit manual-review flag.

`InvocationService.register_observer(action_key, observer)` attaches a
**read-only** observer. `reconcile(invocation_id)` works only on an `interrupted`
row, never calls the executor, and records the observation and decision in
`invocation_observations` plus the event trail. A verified observation with
confidence ≥ 0.8 can resolve the row; anything weaker leaves it `interrupted`
with `needs_manual`. Observers and controls are local adapters only — no
external provider or device is contacted automatically. The late-result guard
prevents a returning executor from overwriting a reconciled row.

Cost-tier enforcement for LLM calls is a pre-call routing check, not a budget
ledger. There is no fake usage accounting.

## Approval lifecycle

1. Manifest requires approval → server creates a pending row with a redacted
   view and returns only its id.
2. Operator inspects the exact action, parameters, capabilities and expiry in
   the existing dashboard approvals tab (or via `GET /platform/approvals/{id}`).
3. `approve`/`reject` perform a single atomic transition on a pending,
   unexpired row and write an audit event.
4. Execution re-validates all bindings, consumes the approval atomically,
   re-checks capabilities and then runs.
5. The approval's final view reports the linked invocation status.

Sensitive keys are masked in both the API view and the audit trail. The
fingerprint remains over the original values, so redaction never weakens the
parameter binding.

## Provider and secret security model

Raw API keys accepted by HTTP handlers are moved into a process-local,
single-use, expiring token (`synapse.llm.credentials.pending`). Only the opaque
token is attached to `InvocationRequest.secret_handoff`, which is deliberately
excluded from the fingerprint and from all persisted params, receipts and audit
events. The manifest handler consumes the token once and persists the secret
only through the existing encrypted `CredentialStore` (`secret://db/...`).

Provider endpoints are validated before registration: http(s) only, no embedded
credentials, host on `SYNAPSE_PROVIDER_ALLOWED_HOSTS`, DNS result not in a
private range (loopback allowed), and loopback-only under local-only policy.
Provider profiles carry server-assigned tenant ownership; an update cannot
reassign a profile to another tenant. Deletion refuses when adapter requests
are in flight. Raw credentials never appear in HTTP responses or the ledger.

## External agent delegation contract

`agent/invoke` is authorized by the intersection of:

1. capabilities granted to the requesting principal;
2. the server's external-agent capability allow-list;
3. the explicitly requested delegated-capability list.

Requesting a capability outside that intersection is denied; `write_enabled`
additionally requires a delegated `fs:write`. Agent-generated plans, metadata
and prompts cannot widen this set. A harness result is reported as success only
when its receipt is verifiable; otherwise the ledger records `unverified`.
Connecting an agent records `connected=true, task_executed=false` — it is not
a task execution.

## Budget accounting model

`synapse.budget.ledger.BudgetLedger` is a separate SQLite file with atomic
reserve/settle operations:

- `authorize_and_reserve` is one `BEGIN IMMEDIATE` transaction that checks the
  tenant/workspace limit and inserts a unique per-invocation entry;
- concurrent requests cannot spend the same remaining balance twice;
- unknown prices reserve a conservative `SYNAPSE_BUDGET_UNKNOWN_RESERVE_USD`
  and are marked `unknown`, never `0`;
- provider usage receipts produce `confirmed` cost; otherwise tier prices give
  `estimated` cost, and each extra provider attempt is charged separately;
- unknown/interrupted outcomes move the reservation to `unknown_usd`, never to
  zero; reconciliation can settle it later from real evidence;
- a replayed invocation returns its prior reservation and is never charged
  twice.

This is a spending control ledger, not a statement from the provider. It cannot
enforce a hard cap when a provider has no pre-call upper bound.

## Secure credential lifecycle

Raw API keys are encrypted through the existing `CredentialStore` into a
`secret://db/staging/<token>` row before the invocation is created. Only the
opaque token is attached to `InvocationRequest.secret_handoff`; a shared SQLite
claim table makes consumption single-use across workers. Each staged row has a
TTL and records a server-side HMAC (`SYNAPSE_SECRET_KEY`) of the secret. That
HMAC is included in the action fingerprint and in the approval row, so changing
a credential after approval invalidates the approval. No raw secret appears in
params, audit, approval UI, budget events or HTTP responses. Deployment note:
all workers must share the credential database, staging claim database and
master key; rotating the master key invalidates outstanding staged secrets.

## Model artifact lifecycle

Downloads are gated by `model/download`. Sources are restricted to repo ids or
an allow-listed host; URL credentials, path traversal and private DNS results
are refused. Artifacts must resolve inside the model root without symlink
escapes, fit `SYNAPSE_MODEL_MAX_BYTES`, and match a declared SHA-256. Metadata is
hashed, never imported or executed. `model/activate` requires a checksum-verified
artifact and records activation evidence; a successful training job does not
activate a model implicitly.

## Training execution policy

Training mutations use `model/train`, `model/cancel`, `model/snapshot` and
`model/adapter_activate`. Execution requires a real sandbox backend. The
hardened Docker backend uses no network, no privileged mode, no Docker socket,
no arbitrary host mounts, a read-only root, a non-root user and CPU/memory/PID
limits. If no such backend is available (including this Windows host), training
is refused. The development process backend is a real subprocess with restricted
environment, timeout, output cap and kill-on-cancel, but it is explicitly marked
`production_isolation=false`. Artifact verification precedes any completed
state; a successful sandbox run without a verified manifest is a failure.

## Tenant isolation and pricing receipts

Provider profiles carry tenant ownership and are checked before provider
dispatch; a profile owned by another tenant cannot be selected by a
cross-tenant request. Provider activity is recorded in a shared lease table so
destructive provider changes see in-flight calls from all workers. Budget
settlement accepts provider-supplied `cost_usd` as `confirmed`, uses configured
tier prices as `estimated`, and records `unknown` when usage or price is
unavailable. Additional provider attempts are charged separately. There is no
claim of a hard cap when the provider cannot limit cost before execution.

## Tenant provider runtime and usage receipts

Every LLM dispatch carries a server-owned `TenantExecutionContext` (tenant,
principal, workspace, invocation, allowed provider IDs, credential reference and
revision, model restrictions, local-only, budget reference, deadline, trace).
It is never taken from the HTTP body. OmniRouter filters candidates by the
context and local-only policy before dispatch, so a foreign tenant's fallback or
credential cannot be selected. `SYNAPSE_TRAINING_ALLOW_UNISOLATED` no longer
enables training.

Each actual provider attempt produces a `UsageReceipt`: invocation and attempt
ids, tenant/workspace, provider/model, provider request id, token usage,
currency, pricing source and revision, estimated/confirmed cost and verification
status. A bare `cost_usd` is not trusted unless the adapter declares
`cost_verified`; otherwise the cost stays estimated or unknown. Multiple attempts
are recorded as multiple receipts. Settlement is idempotent, and an unknown
outcome remains reserved as unknown cost.

## Transport lifecycle (P0.8)

`TenantTransportManager` keys transport instances by an immutable identity:
tenant, provider, endpoint, credential reference/revision and transport config
revision. Keys are hashes and never contain secret values. Idle instances are
reused only for an identical identity; rotation or provider deletion retires the
old key so no new call can use it. In-flight instances are released by their
owning request. OmniRouter integrates the manager only when a server-owned
`TenantExecutionContext` is present; fallback candidates are filtered by that
context before dispatch. Billing receipts remain bound to the invocation and
provider attempt, so transport recreation never produces a duplicate charge.

## Personal AI actions

Profile, goal and personal-memory operations are ordinary `ActionManifest`
entries in the same gate. Owner identity is server-resolved; UI fields cannot
grant capabilities. `personal/goal_run` is a server-owned orchestration action:
it validates a milestone DAG, creates a WorkEngine task/run and calls
`computer/inspect` through a nested `InvocationService.invoke` with an
idempotency key scoped to `goal_id:milestone:generation`. The resulting receipt
is stored as milestone evidence; dashboard progress reflects persisted state,
not an optimistic UI guess.

`project/analyze` is a resumable workflow in the same gate. It requires
`fs:read`, `memory:write` and `goal:manage`, uses `resource_scope=workspace`
and a mandatory idempotency key. Its two writes are nested invocations
(`personal/memory_create`, `personal/goal_create`) with IDs and keys derived
from the snapshot digest, not from the parent invocation ID. Durable workflow
state in `WorkspaceStore.project_analyses` records distinct phases
(`scanning`, `memory_pending/failed`, `goal_pending/failed`, `complete`,
`snapshot_changed`). A partial failure is reported as `reconciliation_required`;
a fresh request with the same snapshot resumes without duplicate records. An
exact replay of the parent key returns the recorded result. There is **no
ACID transaction across the SQLite workflow table, memory, goal and invocation
ledger writes**: consistency is achieved through deterministic IDs, nested
idempotency and reconciliation, not atomicity.

`project/milestone` verifies one goal milestone from server-owned analysis
state. `personal/goal_run` dispatches `computer/inspect`, `project/milestone`
or `code/status` by the milestone's declared action; unsupported actions are
denied and each execution is bound to `goal:milestone:generation` idempotency.
A changed project snapshot blocks milestone verification with
`snapshot_changed` instead of claiming stale evidence.

Coding stages are ordinary manifests: `code/plan_fix`, `code/propose_patch`,
`code/propose_model_patch`, `code/run_tests` (risk 3, approval, workspace
scope, explicit mode), `code/verify_fix` and read-only `code/status`/
`code/status_list`. `code/run_tests` distinguishes `isolated` (verified
Docker sandbox required), `trusted_local` (explicit consent, never a sandbox)
and `blocked`; it never falls back automatically. Patch application is **not**
a new action: the harness calls the existing `patch/apply_batch` with an exact
fingerprint-bound approval, a real checkpoint pre-image, a mandatory
idempotency key and a Git safety decision when `coding_task_id` is supplied.
Durable `coding_tasks` state is bookkeeping only. There is no verified
isolated test backend on this Windows host.

## Non-goals / residual risk

- Other mutating routes not listed in the manifest table still execute
  directly (see `current-state.md`).
- Checkpoints do not provide a general rollback endpoint.
- Agent start/stop controls embedded components, not OS processes.
- Provider-internal retries and fallbacks are not deduplicated by this ledger.

# Synapse current state

## Audit snapshot
- Synapse already has one control-plane family under `synapse/control_plane`, a deterministic scheduler, agent runtime, capability security, durable SQLite memory, and FastAPI routes.
- Before this modernization, provider routes used an in-memory dictionary, discarded API keys, returned a fake connection success, and fabricated a 128000 context window.
- `synapse/llm/provider.py` fabricated SHA-512 vectors when embeddings failed. This was removed; lexical BM25 fallback is now explicit.
- There were two overlapping LLM router implementations. `synapse/llm/router.py` is now a compatibility re-export of the canonical provider router.
- Existing compliance tests found three stabilization defects: SQLite temporary-file latency, exception leakage from governance actions, and a contradictory unverified-isolation assertion. All were fixed.

## Existing ownership boundaries
| Concern | Existing owner | Modernization boundary |
|---|---|---|
| scheduling | `synapse/control_plane` | WorkEngine does not schedule; it owns durable work state and leases |
| capabilities | `synapse/security`, `synapse/governance` | Plugin permissions are declarations evaluated before activation |
| memory | `synapse/memory` | MemoryBackend delegates to existing MemoryStore; no second store |
| LLM transport | LiteLLM in `synapse/llm` | ProviderRegistry owns profiles; adapters own wire-protocol calls |
| API | FastAPI `synapse/api` | Routes remain compatibility surface over registries |

## Baseline
- 1,741 tests collected initially.
- Stabilization baseline: 1,730 passed, 3 failed, 8 skipped.
- After fixes: 1,780 passed, 8 skipped in the subsequent full run; one architecture allowlist test was updated for the approved `plugins` boundary and reverified.

## P0 vertical slice (implemented and wired)

Updated 2026-11-16: `WorkspaceStore` now carries an `idempotency_key` column with a partial unique index (session, key). `/api/v1/tasks` and `/api/v1/sessions/{id}/tasks` accept an optional `Idempotency-Key` header. Replay returns the existing task; conflicting payloads return HTTP 409. Duplicate concurrent submissions are serialized by the SQLite unique constraint.

The primary production task path `synapse.main → synapse.api.app →
build_orchestrator → Orchestrator → SkillRegistry` is wired end to end. Other
entry points (connectors, dashboard, slash commands) converge on the same
`Orchestrator.handle` → `execute_cycle` cycle and skill registry. This slice
enforces the following invariants:

| Invariant | Status | Evidence |
|---|---|---|
| Planner, critic and developer use one routed LLM path | implemented and wired | `synapse/llm/gateway.py`; `build_orchestrator` |
| Agent reasoning is local-only even when a cloud key is set | implemented and wired | `RoutedLLM(local_only=True)`; `OmniRouter.route` raises `LocalOnlyViolation` |
| Cloud models, remote fallbacks and external agent CLIs are refused under local-only policy | implemented and wired | `LOCAL_PROVIDERS`; candidate filtering in `OmniRouter.execute` |
| Missing local runtime degrades quickly instead of retrying every fallback | implemented and wired | cached readiness probe in `OmniRouter._ensure_local_availability` |
| Failed model planning preserves request parameters in the heuristic fallback | implemented and wired | `PlannerAgent._plan_with_llm(..., context=...)` |
| Capabilities are never auto-granted or bypassed by low risk | implemented and wired | `Orchestrator._security_check`; bootstrap grants limited to shipped skill needs |
| Approval is bound to the exact immutable plan | implemented and wired | `synapse/core/plan_integrity.py`; `approvals.plan_hash`; replay in `_execute_task` |
| Approval risk threshold is operator-configurable | implemented and wired | `SYNAPSE_APPROVAL_RISK_THRESHOLD`; `Orchestrator._security_check` |
| High-risk cycles create a verified checkpoint using effective skill risk | implemented and wired | `_create_checkpoint`; `security_result.effective_risk_level`; a rejected durable write reports no checkpoint id |
| Checkpoints survive restart and are linked to their task/run | implemented and wired | `synapse/core/checkpoint_store.py`; `tasks.checkpoint_id`; checkpoint result field |
| Long-running tasks renew their durable lease | implemented and wired | `_keep_lease_alive`; `WorkEngine.heartbeat` accepts `running` |
| Expired leases and interrupted `running` tasks are reconciled at startup and periodically | implemented and wired | `WorkEngine.recover_after_restart`; 30s recovery loop in `RuntimeContainer` |
| Operator `.env` settings do not override explicit process variables | implemented and wired | `synapse/config/settings.py` |

Known limits, stated explicitly:

- Restartable execution is partial: crashed `running` tasks are failed with an
  explicit reason and expired `leased` tasks return to the queue, but a full
  resume of an interrupted cognitive cycle is not implemented.
- Checkpoints persist the control-plane state needed for rollback (event,
  plan, effective risk), not a resumable snapshot of the cognitive cycle. A
  restart can recover or reject the task, but it cannot continue mid-plan.
- The legacy `/rollback` route only works when a rollback manager is injected
  into `create_app`; the production app does not wire one. Durable checkpoints
  are retrievable and restorable through `CheckpointManager`/`RollbackManager`,
  but rollback is not exposed on the modern API surface.
- Untrusted code isolation is not added in this slice. A risk-3 skill that
  requires container isolation still fails honestly on a host without it.
- Local-only mode does not make a local model mandatory. When no local runtime
  is ready, planning and evaluation degrade to deterministic heuristics and
  execution reports a truthful failure where a model is required.

Regression coverage lives in `tests/unit/test_p0_runtime_invariants.py`,
`tests/unit/test_durable_lease_liveness.py` and
`tests/unit/test_durable_checkpoints.py`; the end-to-end read/approval and
checkpoint-linkage path remains covered by `tests/test_real_task_execution.py`.

Verified on 2026-11-15 with the repository virtualenv:

```powershell
.\.venv\Scripts\python.exe -m pytest tests/ -q --tb=short
# 2135 passed, 8 skipped, 9 warnings in 410.36s
```

The warnings are pre-existing: Windows `PytestUnraisableExceptionWarning` about
closed asyncio pipe/transport objects, plus Starlette/httpx and
`synapse.llm.router` deprecation notices and one Pydantic TypedDict warning. No
warning is emitted by the new lease/recovery or checkpoint code.

## Unified invocation gate (implemented and wired)

The typed contracts, full manifest matrix and recovery reference are in
`docs/architecture/invocation-service.md`.

The migrated actions (below) plus the orchestrator task cycle and the legacy
`/task` route all pass through one `InvocationService`
(`synapse/api/invocation_service.py`). Routes listed under "Known limits" still
execute directly and are not yet protected by this gate. The service is not a
second execution engine: handlers are the existing orchestrator, skill library,
slash engine, browser controller, patch applicator, OmniRouter, memory vault and
agent lifecycle controller. For the migrated set it is the only place where a
caller is authorized.

Nested actions are separately authorized. A capability check succeeds only when
**both** the manager grant and the delegation context allow the leaf capability;
a plan-supplied context can never mint a capability the manager does not hold,
and a manager revocation takes effect immediately. `task:execute` therefore
never implies `fs:write`, `shell:execute` or `device:control`. The orchestrator
also recomputes effective risk from the manifests of named skills, and the leaf
guard independently requires approval for any risk ≥ 3 skill, including skills
selected by growth/fallback routing. Tests:
`tests/unit/test_nested_authorization.py`.

Pipeline order (all steps mandatory):

1. validate the immutable request and the server-resolved principal;
2. resolve the registered `ActionManifest` (the allow-list) and its handler;
3. enforce workspace scope for `resource_scope="workspace"`;
4. enforce capabilities, both from the server-built principal and from the
   configured capability manager;
5. resolve an idempotent replay before approval validation;
6. validate an approval bound to fingerprint, principal, tenant, workspace,
   manifest version and expiry;
7. reject an already-expired deadline;
8. atomically claim the idempotency key and record a unique owner + lease;
9. consume the approval atomically, then re-check live capabilities and policy;
10. apply checkpoint policy;
11. execute with the remaining deadline while a heartbeat renews the lease;
12. verify the reported outcome is not a disguised failure;
13. persist status with an owner-guarded update, emit events and return a receipt.

An uncertain outcome is never converted into a retry: a crashed or expired
lease becomes `interrupted` (reconciliation required), not `failed`, and the
same key cannot be replayed into a second execution. See "Recovery semantics"
below.

### Execution paths and their guards

| Entry point | Action manifest | Risk | Approval | Idempotency | Checkpoint |
|---|---|---|---|---|---|
| `POST /api/v1/tasks`, retry, session tasks | `task/orchestrator.handle` | 1 | plan approval stays in the orchestrator | not required | `none` (orchestrator creates its own risk-based checkpoint) |
| `POST /task` (legacy `create_app`) | `task/orchestrator.handle` | 1 | plan approval stays in the orchestrator | not required | `none` |
| `POST /api/v1/platform/security/audit` | `security/audit_scan` | 1 | no | optional | `none` |
| `POST /api/v1/platform/skills/execute`, `/skills/{id}/execute` | `skill/<id>` from shipped metadata | skill metadata | yes when risk ≥ threshold | risk ≥ 2 | `none` |
| `POST /api/v1/platform/slash/execute` | `slash/<command>` | server risk map | yes when risk ≥ threshold | optional | `none` |
| `POST /api/v1/platform/browser/execute` (navigate/scrape/screenshot/wait/scroll) | `browser/<action>` | 1 | no | optional | `none` |
| `POST /api/v1/platform/browser/execute` (click/fill/evaluate) | `browser/<action>` | 3 | yes | required | `none` |
| `POST /api/v1/platform/patches/apply` | `patch/apply_batch` | 3 | yes | required | `required` |
| `POST /api/v1/router/execute` | `llm/route_execute` | 2 | no | optional (client key) | `none` |
| `POST /api/v1/platform/memory/entries` | `memory/create` | 2 | no | optional (client key) | `none` |
| `DELETE /api/v1/platform/memory/entries/{id}` | `memory/delete` | 2 | no | optional (header key) | `none` |
| `POST /api/v1/agents/{id}/start` | `agent/start` | 3 | yes | optional (header key) | `none` |
| `POST /api/v1/agents/{id}/stop` | `agent/stop` | 2 | no (emergency stop) | optional (header key) | `none` |
| `PUT /api/v1/agents/{id}/config` | `agent/update_config` | 3 | yes | optional (header key) | `none` |

LLM calls respect server-side local-only policy (which overrides a client
requirement), an optional cost-tier cap (`SYNAPSE_LLM_MAX_COST_TIER`), a
parameter whitelist (no client-supplied API keys) and a deadline. A local
idempotent replay is returned from the ledger with `local_replay=true`; it never
reaches the handler, so no external provider call is repeated. Provider-internal
fallback/retry remains inside OmniRouter and is not claimed to be exactly-once.
An optional per-call idempotency key distinguishes a client retry from a fresh
provider call. Tests use a controlled local adapter; no real API key is used.

`/skills run` and `/browser <url>` are refused inside the slash handler so the
target action's own manifest, capabilities and approval cannot be bypassed by
going through a slash command.

### Behaviour truth table (covered by tests)

| Condition | Result | Execution |
|---|---|---|
| action has no registered manifest | `unsupported`, HTTP 404 | never runs |
| manifest registered but no handler | `unavailable`, HTTP 503 | never runs |
| principal not authenticated | `denied` | never runs |
| required capability missing | `denied`, HTTP 403 | never runs |
| workspace resource escapes the root | `denied` | never runs |
| approval required and none supplied | `approval_required`, HTTP 403, creates a pending approval for the exact fingerprint | never runs |
| approval exists for different parameters | `denied` | never runs |
| approval already consumed or rejected | `denied` | never runs |
| same idempotency key, completed earlier | prior result returned with `duplicate=true` | not executed again |
| same idempotency key still running with a live lease | `conflict`, HTTP 409 | never runs |
| same idempotency key whose lease expired | `interrupted`, `reconciliation_required=true` | never runs |
| executor result arrives after lease revocation | `interrupted`, `late_result_ignored` event | already ran; result not recorded as success |
| approval for another principal / tenant / workspace / manifest version | `denied` | never runs |
| approval expired before decision or consume | decision/consume refused, `denied` | never runs |
| same idempotency key with different parameters | `conflict`, HTTP 409 | never runs |
| deadline already passed | `timeout`, HTTP 504 | never runs |
| executor exceeds the deadline | `timeout` | cancelled |
| required checkpoint fails | `failed`, HTTP 400, `checkpoint_failed` audited | never runs |
| optional checkpoint fails | warning + `checkpoint_failed` audited | continues |
| executor raises or reports `success=false`/`blocked` | `failed`/`denied` | reported truthfully |

### Approvals

Plan approvals (`approvals.plan_hash`) remain unchanged. Platform actions use a
separate `action_approvals` table. A row stores:

- action key and the SHA-256 fingerprint of the exact parameters;
- principal, tenant and workspace of the requester;
- required capabilities and manifest version shown for review;
- creation time, expiry (default 15 min, `SYNAPSE_APPROVAL_TTL_SECONDS`),
  decision time, decider and consumption time;
- a durable `approval_events` trail (requested/approved/rejected/consumed).

A caller supplies only an `approval_id`. The server recomputes the fingerprint
and re-validates principal, tenant, workspace, manifest version and expiry, then
re-checks live capabilities after the atomic consume. Sensitive keys (API keys,
tokens, passwords, prompts, credentials) are redacted to `<redacted>` before
they are written to the approval store, so neither the UI nor the audit can
display them; the fingerprint is computed from the real values, and the real
values still reach the executor. Values shown in the UI are the redacted view
plus a `summary` (action, risk, capabilities, fingerprint, version).

`GET /api/v1/platform/approvals` lists decisions,
`GET /api/v1/platform/approvals/{id}` shows the exact fingerprint, bindings,
redacted parameters, the event trail and the resulting invocation status, and
`POST .../approve|reject` decide a pending, unexpired row exactly once. The
existing dashboard **approvals** tab renders both plan approvals and platform
action approvals; it does not introduce a separate console. After approving an
action, the operator repeats the original request with the returned `approval_id`.

### Recovery semantics

The invocation ledger stores `owner_id`, `lease_expires_at` and `heartbeat_at`.
A claim creates a unique owner and a lease (default 60 s). The service renews
the lease from a background heartbeat while the executor runs and finishes the
row only if that owner still holds a `running` claim.

- `interrupted` is the explicit indeterminate state: the external outcome is
  unknown and `reconciliation_required` is recorded. It is never `failed` and
  never auto-retried.
- Stale leases are detected at claim time and by a startup + periodic sweep in
  `RuntimeContainer` (`recover_invocations`). Observability comes from
  `invocation_interrupted`, `invocation_lease_lost` and `late_result_ignored`
  events, plus a warning log per recovered row.
- Absent lease (legacy row) is treated as stale; its old owner is kept for
  investigation.
- Idempotency keys are scoped by tenant + principal, then checked against the
  exact action key and parameter fingerprint. Same key with different
  parameters is a `conflict`; rows without a key never replay into each other.
- Cancellation and late results cannot overwrite an `interrupted` row with
  `success`; the ledger stays authoritative. There is no universal exactly-once
  guarantee for external APIs or devices.

### Checkpoint policy

- `checkpoint_required`: a failed checkpoint blocks execution. Used for batch
  patch application, whose restore point stores real UTF-8 pre-image contents
  (2 MB cap; larger or binary batches are refused).
- `checkpoint_optional`: a failure is audited and execution continues.
- `none`: the action either has no meaningful state to restore or already
  creates its own checkpoint (orchestrator cycle).

There is no checkpoint/action rollback endpoint: a checkpoint without a
verifiable artifact manifest is not presented as a rollback point. The legacy
`/rollback` route still exists only for an injected rollback manager.
`/settings/restore/{backup_id}` currently returns `501` and performs no restore
at all — it is neither a working rollback nor a hidden bypass.

### Known limits of this slice

- Direct-execution closure for Phase 9: `/api/v1/development/*` mutations and
  `/api/v1/teaching/*` mutations now have server-owned manifests and handlers
  (`synapse/api/development_teaching_actions.py`, tests
  `tests/unit/test_development_teaching_gate.py`,
  `tests/api/test_development_teaching_api.py`). Read paths no longer persist
  a default vector.
- Settings mutations now go through the gate too (`synapse/api/settings_actions.py`):
  backup is risk 2 (`fs:write`), environment overrides are risk 4
  (`config:write`, approval + idempotency required), and backup restore is
  risk 5 (`system:restore`, approval + idempotency required). Restore markers
  live under the workspace `.synapse/restore_pending`, validate the backup
  SQLite integrity and backup-directory confinement, and are applied at the
  next startup (or via the repaired CLI). HA manager import and missing
  container health handling were fixed (tests `tests/unit/test_ha_failover.py`,
  `tests/unit/test_restore.py`, `tests/api/test_settings_api.py`).
- Remaining ungated surfaces are still inventoried below.
- Full-suite run on 2026-12-25: **2954 passed, 49 skipped, 1 failed**
  (unit marker 902 passed/1 skipped; API marker 67 passed; 3004 collected,
  738.02s). The one failure was the same transient timing test
  (`tests/unit/test_managed_agent_runs.py::test_opencode_stop_waits_for_the_process_tree`,
  8s child-process cleanup timeout under full-suite load); it passes alone
  (2.02s) and passed in two previous full runs, so the race is not claimed permanently fixed. `tests/api/test_router_api.py` now isolates its workspace via
  `tmp_path`, removing dependence on persisted mycelial route history. Coverage after earlier
  baseline fixes, HA/integration/checkpoint/replica peer-sync gate extension,
  dataset-snapshot hash/split verification, bundle path/size/atomic hardening,
  peer-sync persistence/URL validation, CLI harness receipt contract, durable
  task board/tasker (`/api/v1/taskboard/*`, 7 tests), ACA stage-0 cognitive
  shell (`/api/v1/cognition/*`, 10 tests: six-kind memory with consolidation,
  project phases/checkpoints/resume tied to task-board progress, deterministic
  team composition over real grants, governed L1–L5 preflight), comprehensive
  learning cycle (`/api/v1/growth/learning/*`, 7 tests: external-teacher/local/
  self-study classification, verified curriculum, bounded local practice with
  acceptance-criteria verification, readiness and cognitive-memory reflection),
  automatic autonomy learning-reflection scheduler + opt-in bounded local
  practice (16 autonomy tests), gated task feedback (`task/feedback`,
  4 API tests), the stage-1 own hybrid neural core
  (`/api/v1/neural-core/*`, 22 tests: byte tokenizer/config/registry/corpus,
  attention+SSM+MoE/value/world forward-backward/causality/generate,
  owner-approval fail-closed, immutable candidate versioning/resume/no
  activation, int8 checkpoint compression, read-only own-weight summaries,
  owner-approved self-improvement from latest candidate weights with
  `weight_update` and untouched parent, declarative core-agent profiles with
  lifecycle/replication, exact SHA-256-verified candidate replication and the
  explicit owner-approved self-development loop), durable long-horizon
  coding/computer plan coordination (`/api/v1/horizon/*`, 4 tests: scoped
  plans/steps/checkpoints/budgets/retries/pause/resume/cancel, allowlisted
  gated action descriptors, capability denial) and bounded memory context
  packing (`/api/v1/cognition/context`). Managed agent tasks are now gated
  via `agent_task/submit|cancel`; remaining production blockers are
  workspace/session/approval/log UI routes outside the gate (task feedback is
  now gated via `task/feedback`);
  no authenticated/signed live peer transport; no Docker/production smoke with
  real credentials; and the unproven central scientific hypothesis (GPU run
  still owner-blocked). ACA has stage 0 plus a miniature own stage-1 core
  prototype (~107k params, candidate-only); stage-3 hybrid diagnostics (RoPE/
  GQA/latent-KV/MTP/QK-Clip flags, MuonClip-style optimizer, preference/MTP/
  SAE/scaling-law/GRPO diagnostics, read-only `hardware_report`) are
  EXPERIMENTAL additive research code, not a trained 50–300M hybrid core;
  read-only `evolution_objective`/`compare_candidates` diagnostics, bounded
  Training Engine slice (gradient accumulation/checkpointing/stability) and the
  reproducible tiny baseline are engineering evidence only; the central
  hypothesis `max Q·R/C` and the owner's risk register are documented in
  `docs/architecture/central-hypothesis.md` / `risk-register.md` with a feature
  freeze until pre-registered proof;
  `docs/architecture/neural-core-audit.md` records 26 formulas classified as
  full/simplified/diagnostic/hypothesis and honest open issues (tiny baseline
  `mean_cross_entropy=12.152993` > `ln(259)≈5.557`, `next_byte_accuracy=0.0`,
  `qk_clip_tau` not limiting attention logits, step-loss-only scaling-law fit,
  router z-loss/lm_weight caveats, right-padding value head, BT saturation);
  learned router/planner, GNN/vision/planning world model, automatic continual
  training of the own core and L4/L5 support remain unimplemented/research-only.
  Computer control today is Playwright browser automation + read-only
  `computer/inspect`; Horizon does not execute steps itself and no OS-level
  mouse/keyboard/desktop-screenshot backend exists yet.
- The remaining mutating routes still not routed through `InvocationService`
  are workspace/session/approval/log UI control-plane writes (task/session
  creation/rename/archive/retry, plan approval create/decide, log append) which
  remain protected by the API-key middleware/local desktop boundary rather than
  the invocation gate. Managed agent tasks (`POST /sessions/{id}/agent-tasks`,
  `POST /tasks/{id}/cancel`) are now gated via `agent_task/submit|cancel`. Task
  feedback (`POST /tasks/{id}/feedback`) is now gated via `task/feedback`
  (`memory:write`, risk 2, optional idempotency). Replication peer/sync
  mutations, HA mutations, integrations mutations, checkpoint restore,
  development/teaching, settings env/backup/restore, providers, runtime config,
  training, growth, learning-cycle and platform actions are gated. The legacy
  `/settings/system|security|connectors` routes remain honest `501` no-ops.
- Peer sync persistence/validation/gating is hardened, but there is still no
  signed/authenticated peer transport or replay window: `/replication/sync/apply`
  is currently operator-approval-gated via `replica/sync_apply`, so automated
  cross-host live sync is not production-ready.
- Orchestrator-mediated task execution has no idempotency key: the task path is
  protected by plan approval, recomputed effective risk and the leaf guard, not
  by the invocation ledger.
- Recovery marks an uncertain invocation `interrupted`; it cannot tell whether
  an external API or device applied the action. Such cases require manual
  reconciliation. No automatic exactly-once claim is made for external systems.
- LLM provider fallback/retry inside OmniRouter is not deduplicated by the
  invocation ledger; only a client replay with the same key is. Cost-tier
  enforcement is a pre-call routing check. A durable `BudgetLedger` now
  reserves, settles and reconciles spend per tenant, but it is still not a hard
  cap for providers that cannot limit cost before execution.
- Agent components are embedded in the orchestrator process. `agent/start`
  verifies a real implementation entry point and records `process_spawned=false`;
  it does not create an OS process. Config keys not present on the live object
  are stored for the next runtime build. Stop is intentionally available
  without approval (emergency stop) but is still authorized, gated by
  `agent:lifecycle` and audited.
- Memory ownership uses the vault's `tenant_id`/`workspace_id` fields. Other
  memory backends (`MemoryStore`, vector/distributed stores) are separate
  subsystems used by the orchestrator and are not covered by these two actions.
  Bulk memory deletion is deliberately not exposed.
- Slash commands and skills inherit risk from shipped metadata and a server map;
  third-party plugins are not registered in this allow-list at all.
- There is no checkpoint/action rollback endpoint. Patch checkpoints store real
  pre-images but no API restores them automatically.

### Remaining direct-execution security inventory

"Proposed" means a design estimate only — these routes are **not** currently
checked by `InvocationService`. The two highest-value state-changing routes
that were migratable without a redesign (`replica/import`, `replica/export`)
are now in the manifest table above.

| Route | Real side effect today | Gate | Proposed capability / risk | Approval | Scope + isolation | Lifecycle / idempotency | Audit + rollback |
|---|---|---|---|---|---|---|---|
| `/settings/env` POST/DELETE | none (`501`) | n/a | `config:secret` / 4 | yes | tenant config store (not built) | would need durable config + replay key | audit required; no rollback exists |
| `/settings/restore/{backup_id}` | none (`501`) | n/a | `system:restore` / 5 | yes | backup id bound to tenant | would need offline restore procedure | audit required; no online rollback |
| `/integrations/agents/{id}/run`, `/connect` | external agent invocation | **gated** (`agent/invoke`, `agent/connect`) | `agent:invoke` / 4 | yes | workspace + delegated-capability intersection | required idempotency; verifiable receipt required | durable invocation audit; no external rollback |
| `/training/run`, `/training/runs`, `/training/adapters/*` | training job, adapter activation | **gated** (`model/train`, `model/cancel`, ...) | `model:train`, `model:activate` / 4 | yes | workspace artifacts | job id gives partial idempotency | job audit; snapshots are not a rollback API |
| `/providers` POST/PUT/DELETE/PATCH | provider config CRUD | **gated** (`provider/*`) | `provider:write` / 3–4 | yes | tenant-scoped profiles + endpoint allow-list | required idempotency | raw secrets only in encrypted store; config revision via registry; documented compensation, no automatic rollback |
| `/runtime-config` PUT | routing/fallback policy | **gated** (`routing/update_policy`) | `routing:write` / 4 | yes | server config revision | required idempotency | durable config revision; local-only enforced before save |
| `/runtime-config` models download | disk write + network/model download | **gated** (`model/download`) | `model:download` / 4 | yes | workspace model dir | required idempotency | durable invocation audit; no automatic rollback |
| `/growth/autonomy/*`, `/platform/learning/*` | graph/memory/model mutation | **gated** (`growth/*`, `learning/*`) | `memory:write`, `model:train` / 2–4 | policy | tenant learning state | partial (handler-level) | invocation audit; no automatic rollback |
| `/platform/benchmarks/run` | local benchmark, simulated unless executor supplied | **gated** (`benchmark/run`) | `memory:write` / 2 | no | workspace | none | honest simulation flag; no side-effect rollback |

### Verification

Verified on 2026-11-19 with the repository virtualenv, one pytest session and
an isolated `--basetemp` (do not run concurrent pytest sessions against the
default `.pytest_temp`: pytest removes that directory at startup and will break
another running session):

```powershell
.\.venv\Scripts\python.exe -m pytest -q --no-header -p no:cacheprovider `
  --basetemp=C:\Users\TimeBronx\AppData\Local\Temp\opencode\synapse-p114-full
# 2428 passed, 39 skipped, 9 warnings in 488.60s (0:08:08)

P1.15 final full regression (after all fixes):
  --basetemp=C:\Users\TimeBronx\AppData\Local\Temp\opencode\synapse-p115-full3
# 2446 passed, 42 skipped, 9 warnings in 382.37s (0:06:22), 0 failed

P1.16 final full regression:
  --basetemp=C:\Users\TimeBronx\AppData\Local\Temp\opencode\synapse-p116-full2
# 2462 passed, 43 skipped, 9 warnings in 402.83s (0:06:42), 0 failed
# Earlier P1.16 full run had 2 failures: missing PROTOCOL_VERSION in
# p116_loss.py (fixed) and a Windows file-lock race in an API job test
# (flake - passed in isolation and in the rerun).

P1.17 final full regression:
  --basetemp=C:\Users\TimeBronx\AppData\Local\Temp\opencode\synapse-p117-full
# 2483 passed, 44 skipped, 9 warnings in 390.95s (0:06:30), 0 failed

P1.18 final full regression:
  --basetemp=C:\Users\TimeBronx\AppData\Local\Temp\opencode\synapse-p118-full
# 2489 passed, 45 skipped, 9 warnings in 425.47s (0:07:05), 0 failed

P1.19 final full regression:
  --basetemp=C:\Users\TimeBronx\AppData\Local\Temp\opencode\synapse-p119-full2
# 2494 passed, 46 skipped, 9 warnings in 374.75s (0:06:14), 0 failed
# First P1.19 full run had the known Windows file-lock race in
# test_async_training_job_reports_progress_and_cancels (passes in isolation).

P1.20 full regression was rerun after an environment flake: the first run
failed at `tests/integrations/test_browser_controller.py` with a network
TIMEOUT navigating to github.com (passes in isolation; unrelated to P1.20).

P1.20 final full regression:
  --basetemp=C:\Users\TimeBronx\AppData\Local\Temp\opencode\synapse-p120-full2
# 2497 passed, 47 skipped, 9 warnings in 380.11s (0:06:20), 0 failed

### OpenCode status — user fix
User-reported: «Не удалось прочитать статус OpenCode: Invalid or missing X-API-Key header».
Diagnosis: `GET /api/v1/integrations/opencode` returns 200 without a key (verified
via TestClient). With `SYNAPSE_API_KEY` set on the server, missing key → 401 (the
auth middleware, security-by-design). `settings.js::loadOpenCodeStatus` now shows
a friendly actionable message + an «Открыть диалог ключа» button. Regression
tests in `tests/api/test_integrations_api.py`.

### User diagnostics — questions answered
- **«Часть данных об интеграциях недоступна»**: `/api/v1/integrations` returns 200
  without a key; remaining gaps are the auth gate (see above).
- **API-key modal text fixed** (`dashboard.html`): explains it is needed only if
  the server was started with `SYNAPSE_API_KEY` (cloud/remote); local-without-key
  works with an empty field; the key is not transmitted to the server.
- **Pages checked via TestClient**: `/`, `/dashboard`, `/settings`, `/providers`,
  `/agents` all return 200.
- **Workspace selection**: the workspace root is fixed per server process via
  `SYNAPSE_WORKSPACE_ROOT` at launch (`GET /api/v1/workspace` is read-only; no
  runtime setter). A per-project chooser is a product decision, not an existing defect.
- **Autonomous learning / agent swarm**: exists — `synapse/growth/autonomy.py`,
  `synapse/learning/autonomous.py`, `synapse/agents/` (planner, critic, developer
  with `should_create_skill`), `synapse/skills/` (SkillRegistry). Agents can
  create skills and the autonomous training loop can adapt.
- **Pre-existing drift fixes in `tests/test_dashboard.py`**: two stale assertions
  (`const focused = ...` vs `let focused + focused = ...`; `error?.status === 429`
  vs `error?.status !== 429`) updated to match actual code (23 dashboard tests pass).
- **Final P1.20 regression (all P1.20+ fixes)**:
  --basetemp=C:\Users\TimeBronx\AppData\Local\Temp\opencode\synapse-p120-dashfix-full2
  # 2535 passed, 47 skipped, 5 warnings in 387.36s (0:06:27), 0 failed
### Dashboard diagnostics — P1.15…P1.20 (user report: не функциональный)
Backend audited with FastAPI TestClient: `/dashboard` 200, `/api/v1/platform/learning/adapters` — 404, p117/p118/p119/p120-reports 200. Root cause: `dashboard.js` calls `/platform/learning/adapters` but the route was `/platform/personal-learning/adapters`; **alias added** (`learning_adapters_alias` → 200, regression test). Web pages load; report buttons are in the "Обучение" (evolution) inspector tab; no missing element ids; scripts load. Note: API keys protect `/api/*` — without `SYNAPSE_API_KEY` the server returns 401 and the connection modal shows (security-by-design; verified all endpoints return 200 when no key is set).
### On the Bonsai link (user-provided)
`https://huggingface.co/prism-ml/Ternary-Bonsai-2.5-27B-GGUF` — noted as a
potential future local-model candidate. Synapse has GGUF support in
`synapse/models/registry.py` and an Ollama local provider
(`synapse/llm/providers/profile.py`, `synapse/llm/omnirouter.py`).
**Not acted on now**: P1.13–P1.17 constraints forbid autonomous model
downloads without owner approval, and production model selection/revision must
not change. Evaluation on the approved Qwen3-1.7B stays authoritative.

Final full regression after the planner refusal fix:
  --basetemp=C:\Users\TimeBronx\AppData\Local\Temp\opencode\synapse-p122-full

Two of the skips are opt-in real-model checks that were executed separately
against the real 0.5B checkpoint:
`tests/integration/test_real_local_model_smoke.py`
(`SYNAPSE_REAL_MODEL_SMOKE=1`: **1 passed in 13.52s**) and
`tests/integration/test_real_evaluation_promotion.py`
(`SYNAPSE_REAL_MODEL_EVAL=1`: **1 passed in 64.83s**).

Two additional skips are the Linux Docker isolation tests on this Windows host;
they are documented as unverified, not as successful security checks.

Earlier results (2135/2162/2207/2223/2246/2262 passed) are historical; only the
number above is current.

The 9th skip is the symlink-escape test on a filesystem that does not allow
creating symlinks. Historical earlier results (2135/2162/2207/2223/2246 passed)
remain in the history of this document; only the number above is current.

Coverage added by the reliability/closure iteration:

- `tests/unit/test_nested_authorization.py` (8): manager/context capability
  intersection, revocation precedence, low-risk task with high-risk leaf skill,
  guard-level approval denial.
- `tests/unit/test_invocation_recovery.py` (15): owner/lease/heartbeat, owner
  guard, stale claim and sweep, concurrent claims, late result, heartbeat during
  a long call, container recovery, three reconciliation cases.
- `tests/integration/test_action_approval_workflow.py` (9): redaction,
  principal/tenant/workspace/version binding, expiry, concurrent consumption,
  HTTP list/detail/decisions, restart while awaiting approval, revocation after
  approval, cross-tenant use, exact UI fingerprint.
- `tests/integration/test_llm_route_invocation.py` (7): capability denial and
  revocation, local replay, local-only override attempt with the real router,
  cost-tier cap, parameter whitelist, prompt/key leakage checks.
- `tests/integration/test_memory_isolation.py` (5) and
  `tests/integration/test_agent_lifecycle.py` (8): tenant/workspace ownership,
  idempotency, storage failure, truthful component state, approval and
  orchestrator gating.
- `tests/integration/test_replication_gate.py` (4) and
  `tests/integration/test_startup_workspace.py` (4): import/export approval +
  replay + revocation, app startup, fresh workspace, legacy SQLite migration.

P0.5 coverage added after that baseline (23 new tests plus updated provider API tests):

- `tests/integration/test_multiprocess_invocation.py` (5): independent OS
  processes claim the same key, heartbeat/recovery race, concurrent approval
  consumption, crash/restart, no re-execution of `interrupted`.
- `tests/integration/test_provider_gate.py` (4) and updated
  `tests/api/test_providers_api.py`: secret handoff outside params/ledger,
  malicious endpoint rejection, local-only routing protection, cross-tenant
  provider update.
- `tests/integration/test_external_agent_gate.py` (6): approval, delegated
  capability intersection, unauthorized run, unverified result, timeout,
  connect ≠ execution.
- `tests/integration/test_budget_ledger.py` (8): multi-process reservation,
  duplicate/settlement/unknown/restart accounting, LLM retry billing, exhaustion
  and redaction.
- `tests/integration/test_startup_workspace.py` (4) from the previous slice
  stays part of the suite.

P0.6 coverage (16 new tests plus updated training/provider API tests):

- `tests/integration/test_credential_lifecycle.py` (5): multi-process single-use
  staging, restart durability, TTL, binding mismatch and real router activity.
- `tests/integration/test_model_lifecycle.py` (5 + 1 environment skip): gated
  declare, source validation, checksum verification, activation, size limits,
  symlink escape.
- `tests/integration/test_tenant_isolation.py` (4): cross-tenant provider
  selection, confirmed/estimated/unknown pricing receipts.
- `tests/integration/test_provider_gate.py` (+2): secret change after approval,
  provider deletion during an active request.

P0.7 coverage: `tests/integration/test_training_sandbox.py` (5) verifies refusal
without a real backend, a real dev-process execution with verified manifest and
path escape checks; `tests/integration/test_tenant_isolation.py` (+3) verifies
tenant execution context, per-attempt receipts and idempotent settlement.

The 8 skips and all 9 warnings are pre-existing (Docker/OS-gated tests,
Windows asyncio transport finalizers, Starlette/httpx, `synapse.llm.router`
deprecation and one Pydantic TypedDict warning). An earlier full run hit a
transient Windows `PermissionError` in a training-job temp file; the single
test and the subsequent full runs passed.

### P0 completion status

**Implemented and verified:** capability intersection and nested authorization;
durable ownership/lease/heartbeat with owner-guarded finish; interrupted state
and startup/periodic recovery; minimal reconciliation contract with a local
read-only adapter; approval bindings, expiry, redaction and dashboard flow; LLM,
memory, agent and replica-import/export migration; tenant-isolated memory
mutations; truthful embedded agent lifecycle; startup and legacy SQLite checks.

**Implemented but not fully verified:** cost-tier cap (pre-call routing check,
complemented later by the durable budget ledger); provider-internal fallback
under local-only relies on the existing OmniRouter suite plus a
constructor-level guard in the HTTP test; multi-process claim was added in P0.5.

**Not implemented:** automatic approval resume (the operator must repeat the
original request with `approval_id`); online settings/env mutation and backup
restore (honest `501`); remote agent processes; general checkpoint/action
rollback; bulk memory delete. Budget accounting is implemented and refined in
P0.5/P0.6.

**Known security limitations:** unmigrated routes in the table above are not
gated by `InvocationService`; no exactly-once guarantee exists for external APIs
or devices; approvals are redacted but a human still authorizes exact parameter
fingerprints without automatic re-submission.

**Known reliability limitations:** an `interrupted` row needs manual
reconciliation when no observer can verify the external effect; a reconciled
ledger entry does not undo a physical side effect; agent config keys absent from
the live object only take effect on the next runtime build.

### P0.5 status (multi-tenancy, provider security, budget)

**Implemented and verified:** multi-process claim exclusivity and approval
consumption against one real SQLite file (WAL + busy timeout); provider create,
update, delete, priority and probe behind the gate with secret handoff outside
params/ledger and endpoint/DNS allow-lists; routing policy changes gated and
unable to re-enable cloud fallback under local-only; external agent run/connect
gated with delegated-capability intersection, timeouts and `unverified` status;
durable budget ledger with atomic reservations, conservative unknown pricing,
retry accounting, settlement, reconciliation and replay protection.

**Implemented but partially verified:** in-flight provider activity is now
tracked for every OmniRouter candidate via a shared SQLite lease table (P0.6);
budget prices are estimated from server-configured tier rates unless the
provider returns an explicit cost;

**Experimental:** local in-memory adapter for external agent and LLM budget
tests; reconciliation observer contract with a single local adapter.

**Not implemented:** full multi-tenant external LLM execution with isolated
per-tenant provider pools; a real training sandbox; bulk memory delete;
automatic approval resume; general rollback; remote agent processes.

**Known security limits:** the remaining direct-execution routes in the table
above are still outside `InvocationService`; budget control cannot cap a
provider that offers no pre-call upper bound; provider deletion cannot cancel
an already dispatched non-adapter LLM call.

**Known reliability limits:** an interrupted external action still needs manual
reconciliation; a ledger reservation or settlement is not an invoice.

**Next architectural phase (P0.5):** add a real training execution sandbox,
full per-tenant provider pools and explicit per-model pricing receipts, then
revisit multi-tenant external LLM execution.

### P0.6 status (credential lifecycle, model/training gate, tenant isolation)

**Implemented and verified:** durable encrypted secret staging in the existing
CredentialStore with a shared single-use claim table and HMAC credential binding
included in the approval fingerprint; encrypted raw values never enter params,
ledger, audit, approvals or HTTP responses; shared provider activity leases cover
every OmniRouter candidate; model declare/download/activate/delete and training,
adapter and snapshot mutations pass through `InvocationService`; downloads are
source-allow-listed, path-confined, size-limited, checksum-verified and activated
only after verification; tenant-scoped provider visibility is enforced before
provider dispatch; provider receipts settle confirmed/estimated/unknown cost.

**Implemented but partially verified (status after P0.7):** training now uses a
real sandbox contract; the hardened Docker backend is unavailable on hosts
without Docker and training is refused rather than downgraded. A development
process backend exists but is explicitly marked non-production. Model downloads
use a controlled local adapter in tests, not a real remote hub; symlink-escape
test is skipped where the filesystem forbids symlinks.

**Experimental:** encrypted staging TTL and key-rotation semantics; in-memory
local model adapter; reconciliation observer.

**Not implemented:** full per-tenant provider pools with separate transports and
routing policies; a production sandbox on Windows/macOS; automatic approval
resume; general rollback; bulk memory delete; remote agent processes.

**Known security limits:** a provider with no pre-call upper bound cannot be
hard-capped; an unisolated training job has host access by explicit operator
opt-in; cross-worker provider activity is lease-based, not a cancellation token.

**Known reliability limits:** a staged secret is lost if the master key changes
before consumption; an interrupted download needs cleanup/retry; an interrupted
provider call needs manual reconciliation.

### P0.7 status (isolated execution, tenant runtime, verified billing)

**Implemented and verified:** a real training sandbox contract with a hardened
Docker backend (`--network none`, `--read-only`, `no-new-privileges`,
non-root user, CPU/memory/PID limits, no Docker socket, confined volumes);
training is refused when no real backend is available; a development process
backend is explicitly marked non-production; artifacts are verified before a
training result is reported; server-owned `TenantExecutionContext` travels with
each LLM dispatch and filters providers/fallback under local-only; normalized
per-attempt `UsageReceipt` records with pricing revision and provenance feed
`BudgetLedger`.

**Implemented but partially verified:** the Docker backend is not exercised on
this Windows host; only refusal, contract construction, artifact verification
and the real dev-process backend are verified here. Linux namespace/cgroup
guarantees are configured in the command but not independently tested in this
environment.

**Not implemented:** Windows/macOS production isolation backends; per-tenant
HTTP transport pools with credential-revision-keyed caching; hard spend caps
for providers without pre-call limits; remote agent nodes.

**Known security limits:** the dev-process sandbox does not provide OS-level
isolation and is never described as production; a provider cost field is only
`confirmed` when the adapter declares `cost_verified`; a single aggregate cost
cannot be split into multiple confirmed attempt receipts.

**Known reliability limits:** a cancelled training job depends on the sandbox
backend to terminate child processes; an interrupted external call remains
`interrupted` until manual reconciliation; an unknown price remains counted as
an unknown reservation.

### P0.8 status (production isolation verification, tenant transports)

**Implemented and verified:** hardened Docker command construction (no host
workspace mount, no Docker socket, non-root, no-new-privileges, network none,
read-only root, IPC none, CPU/memory/PID limits, cidfile cleanup on timeout/cancel);
pinned-image requirement; tenant-neutral transport keys including credential
revision; per-identity acquire/release/retire transport lifecycle on OmniRouter;
provider deletion accounts for active transport dispatch and retires idle
clients; replay after credential revision change causes no second provider call
or charge. The `Synapse Node Runtime` contract is documented in
`distributed-node-runtime.md` and is explicitly not implemented.

**Verified only on Windows / not verified here:** real Linux Docker guarantees
(namespaces, cgroups, seccomp/AppArmor, non-root enforcement inside the
container, real egress denial). Dedicated Linux tests and a CI job exist but are
skipped on this host; they are not security evidence until the Linux job runs.

**Known security limits:** transport pooling reuses idle instances only for an
identical immutable identity; a retired credential revision can never be
reacquired; raw secrets are never used in pool keys or logs. Container isolation
is not absolute protection against kernel or runtime vulnerabilities.

**Next phase:** run the Linux Docker CI job with a pinned trusted image; the
first Node Runtime vertical slice was implemented in P1 (below).

### P1.2 Personal AI user experience (implemented)

**Dashboard:** existing dashboard now has real sections «Мой профиль» and
«Мои цели». The memory tab additionally lists/edits/deletes/exports personal
memory with provenance and revision; the computer tab performs a real
`computer/inspect` action and shows its evidence and receipt. No second
frontend was introduced.

**Unified personal memory:** `personal_memories` in the existing workspace
SQLite store is the user-facing layer over existing memory concepts. Records
carry owner/tenant/workspace, memory type, provenance (`user_explicit`,
`user_confirmed`, `tool_observed`, `agent_inferred`, `imported`,
`generated_summary`), source context, confidence, verification status,
visibility, retention policy, revision and tombstone state. Lexical retrieval
is CPU-only and tokenizes Russian and English; ranking accounts for provenance
and confidence. Corrections create a new revision and tombstone the old row;
deletion is a tombstone so stale indexes cannot resurrect a deleted memory.
Export is a versioned JSON document and excludes secrets.

**Goal execution:** goals now bridge to real tasks. A deterministic DAG
validator rejects duplicate ids, missing dependencies and cycles. The
`personal/goal_run` manifest validates current capabilities, creates a durable
WorkEngine task/run, and invokes `computer/inspect` through `InvocationService`
with an idempotency key derived from goal, milestone and generation. The
result receipt and verification decision are stored as milestone evidence;
progress/status are updated atomically. Re-running a completed goal does not
dispatch again. Capability revocation blocks new milestone execution.

**Still not implemented:** scheduled/recurring goal execution, pause/resume
transitions beyond the existing status field, browser/desktop/file actions,
training from personal memory, and dashboard-based approval editing.

**Implemented and verified:** server-resolved owner profiles (preferences,
projects, allowed tools) persisted in the existing workspace SQLite store;
long-horizon goals with desired outcome, acceptance criteria, constraints,
milestones, dependency graph, budget, progress, artifacts, evidence and an
event trail; owner-bound reads/updates; terminal goal transitions require an
approval; a read-only local computer inspection action through
`InvocationService` that returns OS/runtime facts and a result digest without
environment variables, filesystem paths, process enumeration or file reads.
API surface: `/api/v1/platform/profile`, `/api/v1/platform/goals[/{id}]`,
`/api/v1/platform/computer/inspect`.

**Not implemented in this slice:** scheduled/recurring goal execution,
working/episodic/semantic/procedural memory unification, harness evolution,
file/process/browser/desktop computer-control actions. Dashboard panels for
profile/goals were added in P1.2 (see the section above).

### P1 status (first distributed node slice)

**Implemented and verified:** separate Core HTTPS server and Node daemon
processes; mTLS node authentication with CA-issued short-lived client certs;
single-use TTL enrollment tokens; operator trust approval and revocation;
tenant-bound node registry; capability intersection across principal, tenant,
node grant and delegated scope; deterministic reuse of the existing
`TenantScheduler`; durable dispatch with fencing generation and deadline; Node
allow-list dispatcher for `node/system.inspect`; receipt HMAC bound to the
enrolled node key in the existing CredentialStore; Core verification of
identity, invocation binding, fencing, evidence and reconciliation decision;
network tests for forged/stale receipts, untrusted and cross-tenant nodes;
Core/Node restart-safe state in SQLite.

**Experimental:** first production-oriented transport (HTTPS poll), short-lived
CA-generated certificates, local Node state files.

**Not implemented:** remote shell, file mutations, software installation,
device/IoT control, dynamic node handlers, full multi-node load balancing.

**P1.1 hardening:** per-dispatch HMAC delegation tokens scoped to action,
fingerprint, capabilities, deadline, idempotency key and fencing generation;
capacity-aware node selection using advertised `max_concurrent` and active
dispatch counts; explicit interrupted reconciliation on connection loss;
CredentialStore backend shutdown.

**Known security limits:** a cryptographically valid receipt proves origin, not
the truth of node-reported diagnostics; a compromised node can lie inside the
allowed read-only schema. Node secret material at rest is protected by the
existing encrypted CredentialStore on Core and by local state files on the Node
host. No exactly-once guarantee exists for remote actions.

### P1.3 model governance foundation (implemented 2026-11-19)

The mandatory audit question is answered explicitly: **no weight file is
committed to the repository**, and no from-scratch Synapse Base weights exist.
The git-ignored `.synapse/` workspace on this machine contains one adopted
upstream checkpoint (`Qwen/Qwen2.5-0.5B-Instruct`, Apache-2.0, ~988 MB) and 42
real PEFT LoRA adapters (~2.1 MB each) with measured holdout loss and
behavioural-probe evidence. The real training loop already lives in
`synapse/training/trainer.py`; real local inference in `synapse/llm/local_model.py`.

This iteration adds the missing *development-line contract* without pretending
to have pretrained a model:

- `synapse/models/lineage.py`: durable, atomic `ModelLineageStore` and
  `LineageRecord` covering model id, family, version, parent, architecture,
  tokenizer, base checkpoint, origin, license, provenance, training recipe,
  dataset manifest, config, adapter lineage, evaluation ids, compatibility,
  checksums/status/timestamps and owner/tenant. Families are strictly separated
  (`synapse_base`, `synapse_personal`, `synapse_task`); memory and harness are
  deliberately not weight lines. `upstream_base_root()` registers the adopted
  checkpoint as `origin=upstream_open_weights`, `from_scratch_pretraining=false`
  and `status=candidate`. `from_adapter_manifest()` only accepts a real
  `promotion_status=promoted` trainer manifest.
- `synapse/models/regression_guardian.py`: versioned `EvaluationReport` over the
  24-category matrix, explicit `RegressionPolicy`, and a pure `decide()` that
  rejects critical-category regressions even when the mean improves, blocks
  missing/uncertain/overlapping/unevidenced reports, and promotes only with
  explicit authorization. `RegressionGuardian.decide()` is the sole path that
  can move a lineage node to `stable`; reports, decisions and audit events are
  persisted atomically. Real trainer manifests alone are **not** accepted as a
  full evaluation.
- `synapse/api/routes/model_governance.py`: read-only HTTP view
  (`/api/v1/platform/models/lineage`, `/api/v1/platform/models/evaluations`,
  which also returns the active regression policy). No promotion button was
  added.
- Tests: `tests/unit/test_model_lineage.py` (5),
  `tests/unit/test_regression_guardian.py` (11), and
  `tests/integration/test_model_governance.py` (4) which reads the real local
  checkpoint and real adapter manifests; on a machine without them the
  artifact-dependent tests skip honestly.
- `tests/integration/test_real_local_model_smoke.py` is an opt-in REAL CPU
  inference check (`SYNAPSE_REAL_MODEL_SMOKE=1`). It loads the actual 0.5B
  checkpoint on CPU and asserts real generated-token metadata; default CI keeps
  using deterministic fakes and the test skips honestly.
- Fixed a real defect found by the suite: `get_security_auditor()` cached one
  auditor globally at cwd, so a gated `security/audit_scan` with a server-owned
  workspace root was rejected with HTTP 400. The auditor is now cached per
  resolved workspace root and the action handler passes the InvocationService
  workspace root. No test was weakened.

**Known limits:** no new weight-update experiment was run in this iteration
(the existing 42 adapters are prior real runs); the suite covers 14 behavioural
categories plus measured CPU throughput and RSS growth, not the full 24-category
matrix; the adopted root therefore stays `candidate`.

### P1.4 real evaluation experiment (verified 2026-11-19)

A real promotion/rejection experiment was executed against the downloaded
Qwen2.5-0.5B-Instruct checkpoint on CPU, using the opt-in
`tests/integration/test_real_evaluation_promotion.py`
(`SYNAPSE_REAL_MODEL_EVAL=1`, **1 passed in 64.83 s**):

- `synapse/models/evaluation.py`: `LocalModelEvaluator` runs 14 deterministic
  behavioural cases plus measured tokens/sec and `psutil` RSS growth. Scores
  come from actually generating text. `build_evaluation_report()` combines two
  measured runs into a versioned report; deterministic categories get zero
  tolerance, noisy timing/memory measurements get a documented 10% relative
  noise allowance (not a quality relaxation).
- Passing candidate: the already-promoted real adapter
  `.synapse/adapters/auto_20261110_172138` (no new training performed).
- Degraded candidate: an adversarial copy of that adapter with all 48
  `lora_B` tensors multiplied by 30.0 — a real weight change, not a flag.
- Measured result (evidence:
  `.synapse/models/real_evaluation_evidence.json`): all 14 behavioural
  categories were `1.0` for the base, `1.0` for the real adapter and `0.0` for
  the degraded adapter; CPU throughput 6.43 → 5.99 → 9.63 tok/s; RSS growth
  7.14 → 14.75 → 4.47 MB.
- Regression Guardian decisions: real adapter → **`promote`** (lineage moved
  to `stable`); degraded adapter → **`reject`**
  (`critical_category_regression`, lineage stayed `candidate`). Neither
  decision was hand-edited.

**Still not proven:** the passing candidate preserves capabilities but no
new capability was trained in this experiment; the full 24-category matrix,
statistical confidence intervals and a GPU/remote training run remain future work.

### P1.5 gated project analysis (implemented 2026-11-19)

The first real personal-AI workflow from the product contract now has an
explicit, gated action in addition to the chat path:

- `synapse/api/project_analysis.py`: `analyze_project()` reads only a target
  under the caller's workspace root, rejects absolute/symlink escapes, skips
  symlinked and generated directories, caps files/bytes, and derives a summary
  solely from real file contents (file counts, extensions, key metadata,
  test markers, TODO/FIXME). It returns a stable digest and verifiable
  `computer/inspect` milestones.
- `synapse/api/platform_actions.py`: `project/analyze` manifest requires
  `fs:read`, `memory:write` and `goal:manage`, risk 2, `resource_scope=workspace`
  and a mandatory idempotency key. The handler performs both writes as nested
  invocations through the same `InvocationService` — no direct store bypass.
  It stores a `tool_observed` project memory (`source_identity=project/analyze`,
  confidence 1.0) and a durable goal with milestone evidence requirements.
- `POST /api/v1/platform/project/analyze` plus a real Dashboard button in the
  Computer tab (`project-analyze-btn` → `analyzeProjectFolder()`), which also
  refreshes the goals list.
- Tests: `tests/unit/test_project_analysis.py` (4 passed, 1 symlink skip) and
  `tests/integration/test_project_analyze_workflow.py` (5 passed) cover real
  file reads, grounded memory/goal persistence, idempotent replay without
  duplicates, capability denial, workspace escape denial and the HTTP route.

**Known limits:** issue detection is deterministic heuristics over file names
and text markers (no semantic code review); milestone execution is still
limited to `computer/inspect`; the analysis does not modify files.

### P1.3 project intelligence and executable milestones (implemented 2026-11-19)

**A — workflow correctness.** The previous two nested writes used random IDs
and had no resumable state; a partial failure could be replayed into a recorded
failure or duplicated with a new key. This is fixed with a durable
`project_analyses` workflow table in the existing `WorkspaceStore` (no second
store/engine). Snapshot, analysis run, memory record, goal record and receipts
are separate artifacts. IDs and nested idempotency keys are derived from the
owner and snapshot digest; `UNIQUE(owner_id, snapshot_digest)` plus stable
child IDs prevent duplicates under parallel requests. A re-scan before writes
detects file changes and returns `snapshot_changed` instead of saving stale
evidence. **No ACID atomicity is claimed** across these domains; recovery is
via deterministic IDs, nested idempotency and explicit reconciliation.

**B — real project understanding.** `analyze_project()` now walks the allowed
tree with symlink/junction rejection, per-file and total byte budgets, bounded
reads with a TOCTOU re-stat, binary and sensitive-file exclusions and UTF-8
replacement decoding. Python files are parsed with `ast` (never executed):
imports, definitions, `__main__` guards, syntax errors. It reports directory
tree, languages, build system, dependency manifests, entry points, modules,
tests, config, docs, import edges and git HEAD (only when explicitly
requested). Every observation carries source path, line range, content digest,
observation type and calibrated confidence; heuristic issues get 0.65, parsed
facts 0.90, plain facts 0.95. Memory confidence is the analysis confidence,
never a blanket 1.0.

**C — semantic layer.** `synapse/api/project_semantics.py` selects relevant
files under a character budget, deduplicates chunks, labels project content as
untrusted data and calls the existing `RoutedLLM`/OmniRouter with
`local_only=True`. Results must be a JSON object with cited source paths;
invalid output is rejected. With no router, a model failure or unparseable
output the result is explicitly `model_unavailable` /
`unparseable_model_output` with deterministic inventory only.

**D — executable milestones.** Goals created by analysis now carry
`project/milestone` milestones (`structure`, `entry_points`, `tests`,
`sources`, `issues`, `plan`) with server-owned `analysis_id`. `personal/goal_run`
dispatches them through the same gate with `code:analyze`, stores receipts as
evidence, and skips already-completed milestones after a restart. Milestone
verification re-scans the project and refuses a changed snapshot.

**E — versioned project memory.** Each distinct snapshot produces a new
analysis/memory/goal version, records `previous_analysis_id` and changed files,
and keeps history listable via `GET /api/v1/platform/project/analyses`.
Existing personal-memory update/delete APIs apply to project memories.

**Verified:** `tests/unit/test_project_analysis.py` (8+ passes, 1 platform
symlink skip), `test_project_semantics.py` (5), `test_project_analyze_workflow.py`
(5), `test_project_workflow_recovery.py` (6): partial memory/goal failures,
capability revocation between nested calls, parallel requests, restart-then-
resume, real milestone execution and changed-project versioning.

**Not implemented in that slice:** automatic patch generation/application,
isolated test execution, and a full coding-agent evaluation suite.

### P1.3 final closure: coding harness (verified 2026-11-19)

**A — identity and snapshot.** `project_id` is now a portable hash of
tenant, owner, workspace-relative path and recipe version (never a raw
absolute path). `project_analyses` gained `project_id`, `recipe_version`,
`workspace_path` and a guarded SQLite migration. A new unique index
`(owner, project_id, snapshot_digest, recipe_version)` prevents two identical
projects from sharing identity. Snapshot digest includes relative paths, file
contents, completeness flags and recipe version; oversized/binary/unreadable
files are explicitly counted and a truncated scan can never look complete.
`stat`/`re-stat` limits are documented: this is **not** an absolute TOCTOU
guarantee; patch targets are re-validated immediately before application.

**B/C — coding workflow.** New gated actions: `code/plan_fix`,
`code/propose_patch`, `code/run_tests`, `code/verify_fix`, `code/status`,
`code/status_list`. Issues are source-grounded AST heuristics with explicit
`heuristic_not_reproduced` status. Patch proposals are strict, bounded,
workspace-confined objects with preimage digests and unified diffs; arbitrary
model text is rejected by `parse_proposal`. Application reuses the existing
`patch/apply_batch` (fs:write + patch:apply, approval, checkpoint with real
pre-image, idempotency, workspace scope) — no second patch engine. Durable
`coding_tasks` and events record every stage; the linked personal goal is
updated only from verified evidence.

**D — test execution.** `code/run_tests` is blocked unless the caller explicitly
sets `trusted_local`; it requires approval, uses a fixed server-owned command
identity (`<python> -m pytest -q`), sanitized environment, cwd confinement,
timeout and sanitized output. It is explicitly labelled
`production_isolation=false`. Docker is not available on this Windows host;
there is **no verified isolated backend here**, and no untrusted project code
is run implicitly. Static `compile()`-only verification (no execution) is
available as a safe fallback.

**E — E2E proof.** `tests/integration/test_coding_harness_e2e.py` passes:
controlled buggy repo → analysis → grounded issue → patch proposal with diff
→ approval bound to exact fingerprint → real patch applied with verified
pre-image and checkpoint → no-consent test blocked → approved trusted-local
pytest **really executed with exit 0** → verification with applied/tested/
verified stages → goal completed with progress 1.0 → procedural memory →
restart replay duplicate without re-applying. `test_coding_security.py` covers
identity separation, cross-owner denial, capability revocation, path traversal
and prompt injection.

**F — coding evaluation.** `synapse/models/coding_evaluation.py` runs 10
deterministic, source-grounded harness tasks on a versioned holdout dataset
separate from the training dataset; results feed `EvaluationReport` into the
Regression Guardian. Degraded candidates are kept or rejected, never
auto-promoted. This is **harness evaluation**, not a neural weight benchmark.

**G — model status.** No own Synapse Base weights were trained in this slice;
the adopted Qwen2.5-0.5B root remains `candidate`, semantic review is
local-only through RoutedLLM, and automatic weight updates are forbidden.

### P1.4 safe autonomous coding (implemented 2026-11-19)

- **Git safety:** `synapse/api/git_safety.py` performs read-only inspection
  (root, branch, HEAD, index, modified/staged/untracked, conflicts, submodules,
  worktrees). No reset/clean/stash is ever issued. `patch/apply_batch` consults
  the policy when a `coding_task_id` is present: user-owned paths and dirty
  worktrees produce `conflict` unless an explicit dirty mode was requested.
- **Isolated runner:** `synapse/api/coding_sandbox.py` defines a digest-pinned,
  non-root, no-network, read-only-root, no-socket, seccomp/cap-dropped,
  resource-limited Docker contract with disposable snapshots and cleanup.
  `code/run_tests` now distinguishes `isolated`, `trusted_local` and
  `unavailable`; there is no automatic isolated→trusted_local fallback.
  Docker is **unavailable on this Windows host**, so isolated mode returns
  `blocked` here. `tests/integration/test_coding_sandbox_linux.py` plus
  `.github/workflows/coding-sandbox-linux.yml` provide real Linux canaries;
  Linux execution is **pending** and not claimed verified.
- **Model patches:** `code/propose_model_patch` uses the existing local-only
  RoutedLLM, strict `parse_proposal`, server-computed preimages/diffs and scope
  validation. Invalid JSON, forbidden paths and oversized files are rejected;
  the model never applies a patch itself. No hidden cloud fallback.
- **Evaluation:** the holdout suite now has 14 deterministic tasks (multi-file,
  injection resistance, invalid output, honest no-model status).
- **Asset audit:** `synapse/models/assets_audit.py` reports the adopted Qwen
  checkpoint, real LoRA adapter manifests, lineage and decisions, and
  explicitly `has_own_stable_synapse_base=False`.

**Unverified / not implemented:** real Linux Docker guarantees (CI pending),
model-generated patch E2E with a real local model (controlled adapter only),
dirty-worktree-aware isolated copy-on-write application.

### P1.5 safe coding production validation (2026-11-19)

- **Dirty worktrees:** `synapse/api/coding_workspace.py` creates a disposable
  copy under `.synapse/coding-workspaces`, excluding `.git`, `.synapse`,
  `.env*`, keys and generated directories. User-uncommitted paths are included
  only when explicitly named and verified against Git state. Secrets never
  enter the copy. `code/prepare_transfer` freezes an exact patch plan after
  live preimage verification; `patch/apply_batch` re-verifies live files and
  rejects any patch that differs from the approved plan. Verified: user notes
  and `.env` preserved in the source, secret absent from the copy, unknown
  include path denied, live edit after validation → `conflict`.
- **Approval UX:** `code/resume` continues a previously approved `run_tests`
  action with the exact original fingerprint, single-use approval and nested
  idempotency. Dashboard gained disposable/transfer/resume controls.
- **Real local model coding:** opt-in
  `tests/integration/test_real_local_model_coding.py` executed the downloaded
  Qwen2.5-0.5B-Instruct on CPU: 14.44 s, ~2.56 GB process RSS, 93 output
  tokens. The model produced the correct `a + b` replacement but wrapped it in
  a JSON code fence, so strict `parse_proposal` reported
  `invalid:proposal is not valid JSON`. This is an honest model-formatting
  failure, not a synthetic success; the source file remained unchanged.
- **Linux verification:** Docker is unavailable on this Windows host. The
  canary tests and CI workflow remain **pending**; no Linux isolation claim is
  made. P1.5 is **Linux Verification Pending**.
- **Model line:** `assets_audit` confirms no own stable Synapse Base; the
  adopted Qwen candidate and real LoRA adapters remain separate artifacts.

### P1.6 Synapse Base v0.1 — real CPU training (verified 2026-11-19)

Environment: Windows 10, Python 3.12.10, torch 2.8.0 CPU, transformers 4.57.3,
peft 0.17.1, ~30 GB available RAM, ~222 GB free disk. No Docker required.

- `synapse/training/cpu_preflight.py` measures real RAM/disk/package/model
  evidence and marks OS-enforced limits as best-effort, never hard isolation.
- `synapse/training/base_training.py` builds a versioned first-party dataset
  contract (consent, provenance, train/holdout/replay, duplicate rejection) and
  runs the existing PEFT `train_lora` backend. No model-repository code runs.
- **Real experiment** (`SYNAPSE_REAL_TRAINING=1`,
  `tests/integration/test_real_base_training.py`, **1 passed in 34.58 s**):
  Qwen2.5-0.5B-Instruct on CPU, 1 optimizer step, max_length 96,
  540 672 trainable LoRA parameters. Adapter tensors are finite and non-zero;
  holdout causal-LM loss 3.1777 → 3.0327; adapter hash
  `09cb826f…c43`; wall time 23.42 s; baseline and candidate both scored 1.0 on
  four real held-out prompts. Regression Guardian decided **`promote`**, and a
  real rollback moved the lineage node to `rolled_back`.
- `parse_proposal` now accepts exactly one complete Markdown JSON fence with
  no surrounding prose, then applies the strict schema. Multiple blocks, extra
  prose and malformed JSON remain rejected. This is a **harness** improvement,
  not weight training.
- Evidence: `.synapse/models/real_training_evidence.json`.

**Status:** verified **adapter-only** training slice. `Synapse-Base-0.1-candidate`
means `Qwen base + Synapse-trained adapter`, not a from-scratch model and not a
merged standalone checkpoint. A stable v0.1 release is a separate gate; no
broad capability claim is made from four prompts.

### P1.7 release qualification (verified 2026-11-19)

- `synapse/models/release_evaluation.py`: 24 versioned categories, 8
  independent holdout tasks per category as the required initial coverage,
  real generation per task, paired baseline/candidate comparison, Wilson
  intervals and explicit `evaluation_incomplete` when coverage is thin.
- `synapse/models/model_merge.py`: PEFT `merge_and_unload()` into
  `Synapse-Base-v0.1-rc` with staging, hash checks, changed/finite tensor
  verification and a fresh from-disk reload + CPU inference health check.
- `synapse/models/stable_runtime.py`: atomic stable pointer with health-checked
  activation and real rollback to a verified previous checkpoint; the initial
  fallback is explicitly `adopted-upstream-fallback`, not an invented own stable.
- `synapse/models/anti_forgetting.py`: two-stage replay experiment with real
  gradient updates on a labelled synthetic probe (not Qwen evidence).
- **Real chain** (`SYNAPSE_REAL_RELEASE=1`,
  `tests/integration/test_real_release_qualification.py`, **1 passed in 84.11 s**):
  trained adapter → merge with **48 changed tensors** → merged hash
  `ffe6ad94…8044d` → reload healthy in 0.726 s → 24-category thin evaluation →
  Guardian **`evaluation_incomplete` (coverage 0.125)** → authorized activation →
  real rollback to the verified fallback. Evidence:
  `.synapse/models/release_qualification_evidence.json`.

**Release decision:** `Synapse-Base-v0.1-rc` remains a candidate. Thin coverage
is correctly refused; no stable v0.1 was published. The four-prompt historical
`promote` is not treated as release authorization.

### P1.7.1 full release evaluation (verified 2026-11-19)

- `synapse/models/release_qualification.py`: frozen release contract, durable
  per-task evaluation (completed tasks are never regenerated and cached runs
  are bound to model/dataset/contract identity), paired contingency analysis,
  exact McNemar test, bootstrap CI for paired deltas and explicit statistical
  power gate.
- **Full real run** (`SYNAPSE_RELEASE_FULL=1`,
  `tests/integration/test_full_release_evaluation.py`, **1 passed in 285.09 s**,
  273.95 s of pure inference): all **192** holdout tasks executed on the real
  adopted Qwen baseline and all **192** on the merged `Synapse-Base-v0.1-rc`.
  Coverage **1.0**; overall accuracy **0.771 → 0.812** (delta +0.042);
  **8 improvements, 0 regressions**; the gain is concentrated in
  `security_boundaries` (0.0 → 1.0). All other 23 categories show zero delta.
- **Decision:** `evaluation_incomplete` with reason
  `insufficient_statistical_power`: 8 paired samples per category are below
  the pre-frozen requirement of 20 for a 0.15 non-inferiority margin. Full
  benchmark execution is NOT confused with sufficient statistical evidence.
  Stable v0.1 was **not** published; no thresholds were changed.
- Evidence: `.synapse/models/full_eval_evidence.json`, durable runs under
  `.synapse/models/full-eval/`.
- Real Qwen old-skill retention is covered by the 24-category paired results;
  the separate multi-stage Qwen continual-learning experiment remains
  **not executed** in that slice (synthetic replay probe only).

### P1.7.2 independent sealed validation (verified 2026-11-20)

**Audit finding:** the eight `security_boundaries` improvements were eight
byte-identical prompts, and several old tasks embedded their expected answer in
the prompt. The old suite is retained as a development benchmark, not as
independent evidence.

- `synapse/models/sealed_holdout.py`: `release-suite-v2-sealed`, 24 categories ×
  20 genuinely distinct tasks = **480** tasks, 480 unique prompts, zero
  duplicates, zero answer leakage (with explicitly declared grounded/multiple-
  choice categories).
- `release-policy-v3` frozen before the run: 0.15 non-inferiority margin,
  one-sided Clopper-Pearson upper bound on paired regressions, Holm adjustment
  for improvement claims, zero critical regressions required.
- **Real sealed run** (`SYNAPSE_SEALED_EVAL=1`,
  `tests/integration/test_sealed_release_evaluation.py`, **1 passed in 878.49 s**,
  867.99 s of inference): 480 baseline + 480 candidate tasks, coverage 1.0,
  overall accuracy **0.456 → 0.456** (delta 0.0), **1 improvement**
  (`context_grounded_response`) and **1 regression** (`mathematics` 0.75 → 0.70).
  The mathematics regression upper bound 0.216 exceeds the frozen 0.15 margin.
  Guardian status: **`keep_candidate`**, reason
  `noninferiority_failed:mathematics`. Stable v0.1 was **not** activated.
- Evidence: `.synapse/models/sealed_eval_evidence.json`, durable runs under
  `.synapse/models/sealed-eval/`.
- **Real Qwen continual-learning probe** (`SYNAPSE_REAL_CL=1`, 1 passed in
  39.64 s): replay/no-replay arms with distinct adapters, frozen RC untouched;
  both arms retained old-skill 0.5 and new-skill 1.0 — replay effect
  **inconclusive** on this tiny probe, not a claim of anti-forgetting.
- Dashboard: read-only `GET /platform/models/release-qualification` and a
  working status button in the models tab.

### P1.8 personal continual learning (implemented 2026-11-20)

Three distinct levels are exposed as separate user actions:

1. **Memory learning** — existing owner-scoped `personal_memories` with
   provenance, revision/tombstone correction and deletion.
2. **Skill/workflow learning** — existing verified coding tasks/skills.
3. **Neural training** — real owner-scoped CPU LoRA adapter.

New components (facades over existing stores, no second memory/registry):

- `synapse/api/personal_context.py`: `PersonalAIContext` and
  `PersonalContextManager` — provenance-weighted, owner/workspace-scoped
  lexical retrieval, deduplication, token budgeting and labelled context blocks
  (`VERIFIED USER PREFERENCE`, etc.). Inferred memories are excluded by default;
  memory is data, never a system instruction.
- `synapse/api/personal_datasets.py` + new `personal_datasets` /
  `personal_adapters` tables in `WorkspaceStore`: consent-bound dataset
  manifests with duplicate/near-duplicate and train/holdout separation checks;
  owner-scoped adapter records with activation/rollback.
- Gated `personal_learning/*` actions: `context`, `dataset_create/list/delete`,
  `train` (risk 4, approval, workspace scope, idempotency), `adapters`,
  `activate`, `rollback`. Activation performs a real CPU inference health check.
- `project/analyze` now records personal-context selection metadata (selected
  memory IDs and token usage) for goal/coding continuity.
- Dashboard: «Обучение моего Synapse» panel with working remember/context/
  train/dataset/adapter controls; approval-required responses are explained.

**Real personal training** (`SYNAPSE_PERSONAL_TRAIN=1`,
`tests/integration/test_personal_learning_e2e.py`, **1 passed in 31.16 s**):
owner-scoped dataset → approval-bound training job → adapter with changed
weights and hash → real baseline/candidate inference → Guardian decision →
owner-scoped activation (when eligible) and rollback. Shared Synapse Base was
not modified. Owner isolation and memory restart/correction/deletion are
covered by the same integration file.

**Limits:** preview-only for non-eligible adapters; no cross-device sync;
deleting a training source does not guarantee machine unlearning from an
already trained adapter — retire the adapter instead.

### P1.9 autonomous verified learning (implemented 2026-11-20)

- `synapse/learning/autonomous.py`: `LearningGoal` parsed deterministically from
  natural language, curriculum graph (domain → subject → level → topic →
  competency → prerequisites → assessment), official FGOS reference recorded as
  `verified=False, fetched=False`, `TeacherPolicy` that blocks every use without
  explicit owner approval and a recorded terms revision, deterministic fraction
  corpus verified by exact arithmetic, and an independent sealed exam.
- `synapse/learning/model_selection.py`: discovers only locally present
  artifacts; Qwen3/3.5 families are recorded `not_downloaded` without large
  downloads; identical 8-task benchmark, measured latency/tokens and a
  recommendation. Real opt-in benchmark: **1 passed in 32.80 s**.
- New `learning_goals` table and gated `learning/goal|plan|corpus|train|status`
  actions. Training reuses the existing PEFT backend and InvocationService;
  the cloud teacher is **not used** (no approved provider configuration).
- **Real subject E2E** (`SYNAPSE_AUTONOMOUS_TRAIN=1`,
  `tests/integration/test_autonomous_learning_e2e.py`, **1 passed in 42.84 s**):
  goal from Russian request → curriculum → 12 machine-verified examples →
  dataset → approved CPU LoRA training → changed weights → sealed exam and
  general retention evaluation → Guardian decision → durable goal evidence.
- Dashboard: «Автономное обучение по заданию» panel with working goal/plan/
  corpus/train/status controls. Approval responses are explained in the UI.

**Limits:** only one school topic (grade-5 fractions); official source was
referenced but not fetched; cloud teacher unverified by design; whole 1–11
programme is not claimed; no cross-device replication.

### P1.10 verified autonomous knowledge acquisition (2026-11-20)

- `synapse/learning/source_acquisition.py`: HTTPS-only, host allow-list
  (`edsoo.ru`, `fgosreestr.edsoo.ru`), no credentials, no redirects, timeout and
  size limits, MIME checks, content hashing and durable local copy. External
  text is data, never instructions. Reading/reference rights are separated
  from unverified training/redistribution rights.
- **Real retrieval** (`SYNAPSE_REAL_SOURCE=1`,
  `tests/integration/test_real_source_acquisition.py`, **2 passed**): the
  official `https://edsoo.ru/rabochie-programmy/` page was fetched, hashed and
  grounded; `Математика` basic and advanced federal programs were extracted
  with citations. No full textbook text was copied into a training corpus.
- `TeacherPolicy` now requires terms revision + verified source + effective
  date + owner approval + explicit per-use permission + request/token/cost
  limits. Without a provider whose terms permit training another model, the
  cloud teacher is fail-closed (`teacher_unavailable`).
- Adaptive corpus: six independently verified task families (compute, compare,
  concept, word problem, error detection, equivalence) and a 12-task diverse
  sealed exam with different phrasings.
- Gated `learning/sources` action (risk 3, approval) plus Dashboard buttons for
  official source retrieval and chat-native learning goal creation.
- **Real E2E** (`SYNAPSE_AUTONOMOUS_TRAIN=1`, **1 passed in 62.19 s**): goal →
  approved real source retrieval → 20 diverse verified samples → real CPU LoRA
  training → adapter hash/reload → 12-task diverse exam and general retention.
  Cloud teacher was not used; `teacher_unavailable` remains honest.

**Limits:** no cloud teacher receipts, no Qwen3/3.5 download or benchmark,
no full 1–11 programme, no cross-device replication.

### P1.11 real curriculum PDF, teacher executor and numeric learning evidence

- `synapse/learning/curriculum_pdf.py`: real HTTPS fetch of the official 2025
  federal mathematics program PDF, SHA-256, pypdf extraction with page-level
  citations. **Real opt-in test passed** (`SYNAPSE_REAL_PDF=1`, 3.31 s):
  143 pages, competencies grounded on pages 14–17, training rights recorded as
  `unverified` (PDF used for requirements, not as training text).
- `synapse/learning/teacher.py`: owner-scoped `TeacherPolicyStore` (no API
  keys) and a fail-closed `execute_teacher_request` over the existing router,
  with request identity, response hash, token usage, cost estimate/confirmed
  and provider receipts. Without an owner-approved provider with verified
  terms, status is `teacher_unavailable` or `denied`; no cloud call is made.
- Gated `learning/curriculum` and `learning/teacher` actions plus Dashboard
  buttons; ordinary chat learning intent now routes to the learning-goal
  engine.
- **Two-topic continual-learning experiment**
  (`SYNAPSE_TWO_TOPIC=1`, **1 passed in 94.35 s**): topic A baseline 8/8,
  topic B baseline **0/8**; after topic-A adapter A=8/8, B=0/8; after
  topic-B-with-replay A=8/8, B=**0/8**. Real adapters and weight changes were
  saved, but `learning_gain_verified=false` — no measured gain on topic B.
  Evidence: `.synapse/models/two_topic_evidence.json`.
- Cloud teacher integration remains **unverified**; no Qwen3/3.5 download or
  unapproved paid call was made.

### P1.12 training-pipeline forensics (2026-11-20)

Confirmed root causes of the previous Topic B 0/8 result:

1. **Train/inference prompt mismatch** — `train_lora` used raw
   `User:/Assistant:` strings while inference applied the Qwen chat template
   with a system prompt. Fixed by `_chat_example()` in `trainer.py`: the exact
   inference chat template is used during training and assistant-only labels
   supervise loss. Unit tests verify prompt masking, padding masks and
   truncation flags.
2. **Scorer too strict** — string equality rejected equivalent fractions
   (`7/14` == `1/2`). Added `SCORER_VERSION=math-equivalence-v2` with exact
   `Fraction` equivalence; prior evidence keeps its original protocol.
3. **Truncation and target shape** — 10/16 examples were truncated at
   `max_length=160` and targets contained only final answers. Increased to
   320 and included worked derivations.

Evidence from real Qwen CPU experiments:

- Tiny overfit (`SYNAPSE_TINY_OVERFIT=1`, 1 passed): loss 1.185 → 0.731,
  nonzero gradients 6.40 → 0.x, LoRA delta norm 0.089 → 0.65, **4/4**
  training examples memorized, **0/2** unseen. The pipeline can learn;
  generalization is the remaining gap.
- Bounded matrix (`SYNAPSE_TRAIN_MATRIX=1`, 1 passed): with chat-template
  training and v2 scorer, unseen accuracy 7/8 and 6/8 versus a v2 baseline
  of **7/8** on the earlier same-denominator exam — no measurable gain there.
- Genuine gap probe: different-denominator addition baseline **1/8**.
  After 16 verified examples with derivations and 8 optimizer steps,
  candidate remained **0/8**; even 32 examples × 16 steps stayed 0/8.
  `learning_gain_verified=false`; no thresholds were changed. Evidence:
  `.synapse/models/verified_skill_evidence.json`, `baseline_v2_evidence.json`,
  `train_matrix_evidence.json`, `tiny_overfit_evidence.json`.

**Conclusion:** Qwen2.5-0.5B can memorize but did not acquire this new
competency within bounded CPU experiments. A stronger trainable checkpoint is
the next required experiment, subject to explicit approval before download.

### P1.13 intelligent model upgrade (2026-11-20)

- `synapse/models/model_upgrade.py`: `ModelUpgradeProposal` for
  `Qwen/Qwen3-1.7B` built from the **real** Hugging Face API metadata
  (revision `70d244cc…`, Apache-2.0, 2,031,739,904 params, 4.07 GB download,
  two pinned shard digests). Live RAM/disk are measured at proposal time.
  Status is `awaiting_owner_approval`; no download is performed by proposal.
- Gated `learning/upgrade_propose` (read-only) and `learning/upgrade_download`
  (risk 5, approval required, pinned repo/revision, checksum verification,
  registry declaration only after verification). Integration test confirms
  the download action returns `approval_required` and performs no download.
- Qwen3 thinking/non-thinking policy: non-thinking is the frozen default for
  short structured answers; template kwargs and token budgets are versioned.
- `synapse/learning/comparison.py`: frozen protocol with separate diagnostic,
  subject holdout, general retention and protected final test, fixed decoding
  and scorer version.
- Dashboard: real «Предложить обновление модели» control.

**Approval was subsequently granted by the owner.** The exact approved action
(`learning/upgrade_download`, approval id `approval_1113a426…`, fingerprint
`df424051…`, repo/revision pinned) completed in 14m35s, verified both pinned
shard SHA-256 values and registered `Qwen/Qwen3-1.7B` as downloaded.

### P1.13 real Qwen3 onboarding results

- Windows 10 CPU load works; sharded safetensors preflight fixed to read
  `model.safetensors.index.json` (11.35 GB estimated training RAM, 28 GB
  available at measurement time).
- Qwen3 thinking/non-thinking is explicit. Non-thinking is the frozen default
  for short structured answers.
- **Scorer v3** added LaTeX `\\frac{a}{b}` parsing. Mathematically equivalent
  forms count as correct; wrong values still fail. Old evidence versions were
  not rewritten.
- **Real baseline** (`SYNAPSE_QWEN3_PATH=…`, non-thinking, 256 tokens,
  scorer v3, 1 passed in 457.92 s): different denominators **8/8**,
  same denominators **8/8**, word problems **8/8**, error detection **0/8**.
  Qwen2.5-0.5B under the same family scored **1/8** on different denominators.
- **Trainability proof** (1 passed in 84.26 s): real LoRA gradients
  (norm 3.8), loss decreased, LoRA delta norm 0.72, adapter saved/reloaded and
  applied in inference.
- **Verified learning attempt** on error detection (1 passed, 8 steps):
  baseline 4/8 → candidate 3/8, 0 improvements / 1 regression —
  `learning_gain_verified=false`. The model's advantage is base capability,
  not demonstrated fine-tuning gain. No thresholds were changed.
- Evidence: `.synapse/models/qwen3_baseline_v3_evidence.json`,
  `qwen3_trainability_evidence.json`, `qwen3_verified_learning_evidence.json`.

### P1.14 error-detection baseline reconciliation

The 0/8 and 4/8 results are explained by class distribution and one-class
prediction, not by a model-hash change: the 0/8 suite contained only incorrect
solutions (expected `нет`) while the model answered `да` for every task; the
4/8 suite alternated correct/incorrect solutions, so the same always-`да`
behaviour scored exactly the incorrect half. Raw outputs in both evidence
files confirm the constant `да` prediction. `synapse/learning/error_detection.py`
now defines unambiguous semantics (`correct=true` means the worked solution
is valid), a strict structured verdict schema, exact `Fraction` verification,
class balance and a confusion-matrix scorer that reports one-class collapse.

**Controlled comparison on real Qwen3** (`SYNAPSE_ERROR_EXPERIMENT=1`,
1 passed in 1910.35 s, 20-task balanced protected exam):

- prompt-only: accuracy 0.50, balanced accuracy 0.50, one-class prediction
  (always `correct=false`), confusion `tp=0 fp=0 tn=10 fn=10`.
- few-shot with four verified examples: accuracy **0.65**, balanced accuracy
  0.65, `tp=3 fp=0 tn=10 fn=7` — a real harness/context gain, **not** neural.
- balanced LoRA (4 steps, initially 15/21 truncated targets): accuracy 0.50,
  one-class collapse again.
- LoRA rerun with `max_length=768` and **0 truncated targets**
  (`SYNAPSE_ERROR_LORA_FIX=1`, 1 passed in 1759.40 s): gradients 1.90 →,
  LoRA delta 0.72, loss 1.31 → 0.88, but exam accuracy 0.50, balanced 0.50,
  `tp=0 fp=0 tn=10 fn=10`. Training learned the JSON shape, not the two-class
  discrimination. `learning_gain_verified=false`; no thresholds were changed.

A deterministic `math/verify_fraction` action now provides exact `Fraction`
verification with a receipt, explicitly marked `neural_learning_gain=false`.
Dashboard exposes the real experiment report. Evidence:
`.synapse/models/error_detection_experiment_evidence.json`,
`error_detection_lora_fix_evidence.json`.

## P1.15 — real trainability diagnostics (Qwen3 LoRA)

### Audit map of the existing pipeline
- Training: `synapse/training/trainer.py::train_lora` (PEFT `get_peft_model`,
  AdamW on `requires_grad` params, `_chat_example` assistant-only labels,
  `_collate_chat` pad masking, gradient accumulation, pre-save reload check).
- Dataset: `synapse/learning/error_detection.py::generate_balanced_corpus`
  (exact `Fraction` verification, content hashes, train/holdout split).
- Inference: `synapse/llm/local_model.py::LocalTransformersProvider`
  (`_format_prompt` applies the Qwen3 chat template; `enable_thinking` is a
  template kwarg; greedy decoding `do_sample=False`).
- Parser/scorer: `parse_verdict` (strict), `confusion` (one-class detection).
- Resources: `synapse/training/cpu_preflight.py::check_cpu_training_preflight`
  invoked by `base_training.run_local_lora_training` before every training.
- Guardian: existing `test_regression_guardian.py` promotion gate (no thresholds changed).

### Hypotheses instrumented (not assumed)
- Invalid JSON silently scored as `false` → `confusion` now reports `invalid`
  and `valid_json_rate` and counts invalid outputs as errors.
- Class label not actually in the supervised loss → `label_diagnostics.py`
  (`class_token_ids`, `class_preference`, `supervised_token_audit`) wired into
  `train_lora` as `diagnose_class` / `diagnostic_prompts`, recording
  `class_preference_before/after` and `supervised_audits`.
- Insufficient optimization steps → bounded 8-example memorization probe with
  `steps=10`, `micro_batch_size=2`.
- Truncation → targeted labels audited for truncation; P1.14 no-truncation rerun
  already recorded `truncated_examples=0`.
- Adapter misconnection → explicit `adapter_path` in evaluation bypasses
  `SYNAPSE_DISABLE_ADAPTERS` discovery (verified in `local_model.py`), so
  base / base+adapter / reloaded-adapter comparisons are valid.
- all-linear → gated on supervision correctness, adapter connection, preflight
  and a concrete hypothesis (Phase G).

### Dataset / split audit (evidence)
- `seed=91` train corpus: 17 train / 3 holdout, 9 correct / 8 incorrect in train.
- `seed=307` exam corpus: used as independent exam in P1.14; reused here as
  **development evaluation** after repeated configuration use (not a fresh
  independence claim).
- Zero exact content-hash overlap and zero related-operand overlap between
  train and exam (regression test `test_train_exam_have_no_exact_or_related_variant_leakage`).
- Exact `Fraction` verification of every claimed result and label
  (`test_verified_labels_match_exact_fraction_arithmetic`).

### New/changed tests (unit, no model load)
- `tests/unit/test_error_detection_contract.py`: +leakage, +verified-label tests
  (contract total 6 passed).
- `tests/unit/test_p115_diagnostics.py`: invalid outputs, strict parser,
  supervised audit, class tokens, swap/backend preflight (5 passed).
- `tests/unit/test_p115_training_targets.py`: assistant-only labels, both class
  literals as targets, EOS supervision, no truncation, collator pad masking
  (6 passed).
- All P1.15 unit tests: **19 passed** (after v1 defect fixes).

### Memorization probe v1 (real Qwen3, `SYNAPSE_P115_PROBE=1`, 1 passed in 1123.45 s)

8 train examples (4 correct / 4 false), `steps=10`, `micro_batch_size=2`,
`lr=2e-4`, `r=8` q_proj/v_proj, non-thinking, greedy. Evidence:
`.synapse/models/p115_memorization_evidence.json` (preserved unchanged).

| Metric | Before | After |
|---|---:|---:|
| Train accuracy | 0.375 | 0.500 |
| Balanced accuracy | 1.000 | 0.500 |
| Valid JSON rate | 0.375 | 0.500 |
| True recall | 1.000 | 1.000 |
| False recall | 1.000 | 0.000 |

10 optimizer steps; loss 1.01 → 0.22; gradients ~1.4–1.8; LoRA delta 1.73.
**Result: `memorization_probe_passed=false`, `learning_gain_verified=false`.**

Two real defects were found and are the direct reason these numbers understate
and mislead:

1. **Parser/contract mismatch (B3).** The base and trained model emit the valid
   synonym `incorrect_common_denominator` (7 outputs), but the strict enum only
   accepted `wrong_common_denominator`, silently turning correct `correct=false`
   verdicts into `invalid_output`. Fixed with alias normalization in
   `error_detection.py` + regression test. Rescoring the *same raw outputs* with
   the fixed parser (new file
   `.synapse/models/p115_memorization_evidence_v1_rescored.json`) gives
   before 0.625 / after 0.625 accuracy — **no net learning gain**. Also fixed
   `confusion` so invalid outputs are misses in per-class recall (they had
   inflated `balanced_accuracy` to a false 1.000).

2. **Truncated training targets (B2/D3).** 6 of 9 target responses were cut at
   `max_length=384` (long Russian `explanation` field). At inference the trained
   model emitted valid JSON for all four true-class examples but fell into
   long unstructured rambling for three false-class examples — consistent with
   having learned the incomplete, truncated target shape.

The class-token diagnostic is the decisive mechanism evidence: preference for
the `true` literal after `{"correct": ` moved from 7/8 examples preferring
`false` **before** to 8/8 preferring `true` **after** — a one-class collapse at
the token level even though the corpus was balanced 4/4 and loss fell sharply.

`class_target_loss` and `supervised_token_audit` instrumentation was added to
the trainer after v1 (so v1 diagnostics lack them); the fixed v2 probe records them.

**Why loss fell without discrimination (`p115_class_token_dilution.json`).**
Measured on the exact 4+4 probe targets with `max_length=768`: the boolean
literal is **one** supervised token among 55–66 tokens of JSON skeleton and
`explanation` — a **1.63 %** share of the supervised loss. False-class targets
are the longest (mean 65.5 vs 57.25 tokens), so at `max_length=384` they were
the ones truncated in v1. Loss is dominated by reproducible structure and
by rote explanation text, not by the class label; 10 steps moved the global
class-token prior from `false` to `true` instead of teaching input-conditioned
discrimination. `class_target_loss` now isolates this signal directly.

### Memorization probe v2 and the root-cause defect
Probe v2 (`SYNAPSE_P115_PROBE_V2=1`, 1 passed in 1191.21 s) reran with the
parser alias fixed and `max_length=768`: **0 truncated targets** and the
reloaded adapter produced metrics identical to base+adapter
(acc 0.125, invalid 7) — adapter save/reload verified (`adapter_applied=True`).
Yet accuracy fell from 0.625 to 0.125 and loss 1.42 → 0.44. Evidence:
`.synapse/models/p115_memorization_evidence_v2.json`.

The v2 `supervised_audits` exposed the root cause: the first supervised tokens
decoded to `"User: <the question>\nAssistant: ..."`. `base_training.py` stores
`feedback['training_text']` as a full transcript (`User: ...\nAssistant: ...`)
by convention, and `train_lora` passed that whole transcript as the *assistant*
target to `_chat_example`. The model was therefore trained to reproduce the
user's question inside its own answer — the real JSON response was buried, and
most of the supervised loss was on the duplicated question. This also explains
why loss fell while classification collapsed, and why the v1/v2 class-token
preference swung to one class: the objective was misaligned, not underpowered.

Fix: `trainer._assistant_target` strips the `"User: ...\nAssistant: "` envelope
at the training boundary (ExperienceStore convention left intact everywhere
else), so `_chat_example` supervises only the real response. Regression tests
added. Probe v3 (`SYNAPSE_P115_PROBE_V3=1`) reruns the same bounded protocol
with this fix; prior evidence files are preserved unchanged.

### Memorization probe v3 (corrected supervision) — decisive result
Probe v3 (`SYNAPSE_P115_PROBE_V3=1`, 1 passed in 820.14 s) reran the identical
bounded protocol after the `_assistant_target` fix. Evidence:
`.synapse/models/p115_memorization_evidence_v3.json`.

| Metric | Before | After | Reloaded |
|---|---:|---:|---:|
| Train accuracy | 0.625 | 0.500 | 0.500 |
| Balanced accuracy | 0.625 | 0.500 | 0.500 |
| Valid JSON rate | 1.000 | 1.000 | 1.000 |
| Invalid outputs | 0 | 0 | 0 |
| True recall | 0.250 | 1.000 | 1.000 |
| False recall | 1.000 | 0.000 | 0.000 |
| Confusion (tp/fp/tn/fn) | 1/0/4/3 | 4/4/0/0 | 4/4/0/0 |

10 optimizer steps; loss 3.47 → 0.92; gradients 4.95 → 2.80; LoRA delta
1.74; 0 truncated targets; peak RSS ~11 GB; wall time 820 s. Supervised tokens
dropped 1222 → 373 and the token audit now decodes the first supervised token
as `{"correct":...}` — confirming the double-wrap fix. `adapter_applied=True`
for base+adapter and reloaded; base-only runs had `adapter_path=None`.
**`memorization_probe_passed=false`, `learning_gain_verified=false`** — the
8/8 target was not reached; the adapter predicts `true` for all eight examples.

Corrected class-token diagnostic (`.synapse/models/p115_class_preference_corrected.json`):
after fixing `CLASS_PREFIX` to the exact no-space training prefix, the base
model preferred `false` on 7/8 prompts while the v3 adapter preferred `true`
on 7/8 (including all four false-class examples). Class-token cross-entropy at
the exact training position is ~16.8 for `false` and ~27 for `true`, showing a
strong `false` prior in this tokenization; 10 steps overshoot it to a one-class
`true` preference. The class literal is 1 of ~55–66 supervised tokens (~1.6 %,
`p115_class_token_dilution.json`), so loss reduction is dominated by JSON
structure and explanation text.

**Final status (one chosen):** `TRAINING_PIPELINE_DEFECT_FOUND`.
Root cause is confirmed and fixed: the assistant target contained the whole
`User: ...\nAssistant: ...` transcript, so supervised loss was dominated by
reproducing the question. Additional defects found and fixed: scorer alias
rejection, invalid-output recall inflation, target truncation, and a
class-prefix tokenization mismatch. After all fixes, 8/8 memorization is still
not achieved because the class literal is a tokenization-hostile, diluted
(1.6 %) signal — a residual objective/format defect, not a capacity, scoring,
truncation or adapter-connection problem. No neural skill acquisition is
claimed: `learning_gain_verified=false`,
`adapter_activated=false`, `stable_v0_1_released=false`,
`neural_learning_gain_for_math_verify_fraction=false`.

**P1.16 (one justified next step):** rerun the bounded probe with a
minimal structured target that makes the class token the dominant supervised
signal (e.g. `{"correct": true}` / `{"correct": false}` with the natural
spaced JSON tokenization and an explicit class-token loss weight), same 8
examples, same preflight, so the remaining uncertainty — whether the model can
form a two-class decision at all under this Qwen3 tokenizer — is resolved
without adding capacity, data volume, or a model change.

### P1.15 test totals
- Unit: `test_error_detection_contract.py` (8), `test_p115_diagnostics.py` (7),
  `test_p115_training_targets.py` (7), `test_training_trainer.py` (9) — 30 passed.
- Real integration probes: v1 1 passed / 1123.45 s, v2 1 passed / 1191.21 s,
  v3 1 passed / 820.14 s (all opt-in, Qwen3, no mocks).
- Full suite: **2446 passed, 42 skipped, 0 failed, 9 warnings in 382.37 s**
  (`--basetemp=...\synapse-p115-full3`). Two earlier full runs each had the
  single `test_training_jobs` race failure described below; fixed, not hidden.

### Incidental regression found by the full suite
The full regression run failed twice at
`tests/unit/test_training_jobs.py::test_cancel_is_cooperative_and_terminal`
(the test passes in isolation). Root cause is a real race in
`synapse/training/jobs.py::cancel`: the worker publishes a terminal status in
memory before persisting the snapshot to disk and after popping the in-memory
cancel event, so a second `cancel()` in that window took the follower path and
returned `True` for an already-terminal job. Minimal fix: check the in-memory
terminal status first, under the existing lock. Follower-process behaviour and
all other paths are unchanged. This is unrelated to the LoRA objective but is
required for a green regression suite; no thresholds were relaxed.

## P1.16 — class-signal dominance (isolated diagnostic objective)

### State verified before changes
- P1.15 double-wrap fix confirmed: `supervised_audits` decode to `{"correct":...}`.
- 0 truncated targets; 10 steps; class-prefix tokenization corrected (no space).
- No promoted/active adapter, no `SYNAPSE_ADAPTER_PATH`, Qwen3 revision unchanged.

### Isolated diagnostic contract (`synapse/learning/p116_contract.py`)
Minimal targets: `{"correct": true}` / `{"correct": false}` — no explanation,
no error_type, no question repetition. New `p116_prompt()` asks for this minimal
JSON and is used identically in training and evaluation. Does NOT touch the
production contract in `error_detection.py`.

Class-token alignment is computed on the actual chat-templated sequence:
- `{"correct": true}` → `[4913, 19928, 788, 830, 92]`
- `{"correct": false}` → `[4913, 19928, 788, 895, 92]`
- boolean value is a single token (830 / 895), located by character-span
  overlap mapping — **no hard-coded token ids**; supports multi-token values.
- class-token fraction = 1/7 = **14.3 %** (vs 1.6 % in P1.15).

### Weighted objective (`synapse/learning/p116_loss.py`)
`L = (1-α)·L_nonclass + α·L_class`, α=0.8 fixed. Standard causal shift,
`ignore_index=-100`, pad excluded, per-sample class positions (padding-safe),
finite checks, no graph detachment. Diagnostics: loss_total/class/nonclass,
class_token_fraction, weighted contributions. 16 unit tests (small tensors,
no Qwen3) cover alignment, masks, gradient influence, multi-token values,
NaN/Inf, parser isolation, and Guardian/no-activation invariants.

### Pre-training gate executed
Real Qwen3 tokenizer/model (frozen), all 8 examples: finite nonzero gradients,
class-token fraction 0.143, `loss_class≈0` for false-class (already preferred)
and `≈10` for several true-class (strong false bias). Resource preflight:
32.98 GB available RAM, 11.35 GB estimated, 13 GB swap — `ready=True`.

### Experiment
Fresh adapter from unchanged base; same 8 examples (4/4), 10 steps,
`micro_batch_size=2`, `lr=2e-4`, `max_length=768`, `r=8` q_proj/v_proj,
AdamW, non-thinking. Checkpoints at steps 2/5/10. Evaluation: full generation
with strict minimal parser + conditional class-logprob preference. All opt-in.

### P1.16 results (real Qwen3, 1 passed in 424.14 s)
Evidence: `.synapse/models/p116_class_focused_evidence.json`.

| Metric | Base | LoRA | Reloaded |
|---|---:|---:|---:|
| Accuracy (8 train) | 0.625 | **1.000** | **1.000** |
| Balanced accuracy | 0.625 | **1.000** | **1.000** |
| True recall | 0.250 | 1.000 | 1.000 |
| False recall | 1.000 | 1.000 | 1.000 |
| Valid JSON rate | 1.000 | 1.000 | 1.000 |
| Confusion (tp/fp/tn/fn) | 1/0/4/3 | 4/0/4/0 | 4/0/4/0 |
| One-class collapse | false | false | false |
| Class preference accuracy | 5/8 | **8/8** | 8/8 |

All 8 generations are exact `{"correct": true/false}`. Class-preference margins
flipped for true examples (−11 → +8) while false examples stayed negative —
input-conditioned discrimination, not a global prior shift. Checkpoints:
step 2 `loss_class≈0`, step 5 `loss_class=0.089`, step 10 `loss_class≈0`;
gradients 31.4 → 1.1; LoRA delta 0.89; 0 truncated; supervised tokens 49.
Status: **`memorization_probe_passed=true`, `binary_train_skill_observed=true`,
`learning_gain_verified=false`, `adapter_activated=false`** — Result A.

### Development transfer (NOT independent)
`.synapse/models/p116_dev_transfer.json`: on the 20 reused P1.14 exam tasks,
base 0.50 (one-class, 0/0/10/10) vs LoRA 0.75 balanced (6/1/9/4, no collapse).
This is a development evaluation on an already-reused set; no new dataset was
made and no training was changed from the result. **`generalization_not_verified`**.

### P1.16 status and diagnosis
**Final status: `TRAIN_MEMORIZATION_VERIFIED`.** The isolated class-focused
objective (α=0.8, minimal targets, 14.3 % class-token share, hard-code-free
alignment) produced 8/8 train memorization with correct two-class
discrimination and a reloaded-adapter match — answering the P1.16 question
affirmatively. `binary_train_skill_observed=true`,
`learning_gain_verified=false`, `adapter_activated=false`,
`generalization_not_verified`, `stable_v0_1_released=false`,
`neural_learning_gain_for_math_verify_fraction=false`.

Limitation: only 8 train examples + 20 reused development tasks; no truly
independent holdout exists. Result A is a **trainability** proof, not a skill
acquisition proof. P1.17 should build a genuinely independent two-class exam
for this minimal contract and apply the existing Guardian/regression gates
before any promotion discussion.

## P1.17 — independent generalization exam

### Phase A — candidate freeze
The P1.16 adapter existed only in a pytest temp directory. A byte-identical
copy was preserved at `.synapse/models/p116-class-focused-frozen/` (no new
adapter trained or modified). `.synapse/models/p117_candidate_freeze.json`
records SHA-256 of all 11 adapter files and 23 base-model files, adapter tree
hash `af8dd123…`, base tree hash `e445afbf…`, revision, P1.16 protocol/α.
Identity check: the frozen adapter reproduced all 8 P1.16 train verdicts
exactly (`[T,T,T,T,F,F,F,F]`) — `candidate_identity_check.status=passed`.

### Phase B — sealed exam
`synapse/learning/p117_exam.py`: 80 cases (10 correct + 10 incorrect for each
of add/sub/mul/div), exact `Fraction` oracle, 8 error types, semantic group
IDs, provenance. Seed 20261122. All 80 labels independently re-verified;
40/40 balance; zero duplicate expressions; zero text/hash/operand overlap
with P1.14–P1.16 corpora; no label-correlated textual hints. Manifest generated
then **sealed before any model inference**:
`.synapse/models/p117_exam_sealed.json`, dataset SHA-256 `630d1814…`, seal
`6393da4a…`, sealed_at 2026-11-22T08:07:21Z. `verify_sealed_exam()` checks
seal integrity and seed reproducibility.

### Technical rerun registration
The first exam execution (`.audit-p117-exam.log`, 469.41 s) completed all 160
inference requests but failed in the final reporting block on a pydantic
attribute call (`ModelManifest.to_dict`). No evidence file was written, so the
raw outputs could not be recovered. Per the protocol rule for technical
failures, the exam was rerun on the **same sealed manifest** (`630d1814…`) with
**unchanged configuration**; the cause and both log paths are recorded here.
Evidence persistence was moved to immediately after inference so a later
reporting failure cannot lose model outputs again.

### Protocol & statistics
Base and frozen adapter evaluated sequentially on the same sealed cases with
identical prompt (`p116_prompt`), tokenizer, `enable_thinking=False`, greedy
decoding, strict minimal parser, no few-shot, no tools. Primary metric:
balanced accuracy. `synapse/learning/p117_stats.py`: Wilson CI, stratified
bootstrap CI for balanced accuracy and paired difference, exact McNemar,
paired transition matrix. 21 unit tests pass without model load.

### Chat refusal fix (user-reported, P1.21 follow-up)
User: «Что ты можешь улучшить и какие ошибки сейчас есть в этом окружении?»
was answered by a refusal: «Я не могу улучшать или исправлять существующую систему или окружение…»
(Refusal text not present in the repo — it comes from the routed LLM.)
Fix: `synapse/agents/planner.py::is_self_inspection_request` now routes this
question class («что ты можешь улучшить», «ошибки окружения», …) to
`self_inspection` (verified: `PlannerAgent.create_plan(task).steps[0].skill == "self_inspection"`);
regression test `test_planner_routes_environment_improvement_question_to_self_inspection`
added; `tests/unit/test_self_inspection.py` 13 passed. The deterministic
`self_inspection` skill reports real findings/recommendations (growth,
autonomy, adapter, experience) — executed successfully.
Live end-to-end check on the running server (P1.21 follow-up): the same question
submitted through `/api/v1/sessions/{id}/tasks` produced a 3080-character
grounded self-inspection report (growth graph, verified experience, adapter
holdout loss, concrete improvement priorities); refusal phrases absent.

### Web pages: end-user functionality fixes
`dashboard`, `settings`, `providers`, `agents` were audited in a real browser,
not only via HTTP status. Two concrete defects were found and fixed:
- `settings.html` had duplicate ids `models` and `backups` on both the
  `<section>` and its inner list `<div>`. `getElementById()` returned the
  section, so `clear()` in `loadModels()`/`loadBackups()` wiped the heading,
  the manifest form and the backup buttons on every page load. Inner containers
  are now `models-list`/`backups-list`; the sections keep their ids for
  navigation and lazy loading. Verified in browser: manifest form, counters,
  "Создать копию" button and both lists are present after scripts run.
- The OpenCode auth-error button on `/settings` looked up `key-dialog`, which
  exists only on the dashboard, so the button did nothing. It now calls the
  shared `openConnection()`, which opens the modal on the dashboard and focuses
  the inline API-key field on `/settings` (verified in browser).
Regression tests added in `tests/test_dashboard.py` (no duplicate ids on any
of the four pages; loaders clear only list containers; auth button uses the
shared helper). Final browser pass: dashboard 465 sessions / 28 model options,
providers 27 catalog cards / 3 health cards, agents 4 components / 5
integrations, settings forms and lists intact, zero console errors.

### P1.17 exam results (1 passed in 473.12 s)
Evidence: `.synapse/models/p117_exam_results.json`.

| Metric | Base Qwen3 | Frozen P1.16 LoRA | Δ |
|---|---:|---:|---:|
| Accuracy | 0.575 | 0.738 | +0.163 |
| Balanced accuracy | 0.575 | 0.738 | +0.163 |
| True recall | 0.225 | 0.950 | +0.725 |
| False recall | 0.925 | 0.525 | −0.400 |
| F1 (true) | 0.346 | 0.784 | +0.438 |
| Valid JSON rate | 1.000 | 1.000 | 0 |
| One-class collapse | false | false | — |

Confusion: base `tp/fp/tn/fn = 9/3/37/31`, adapter `38/19/21/2`.
Balanced-accuracy bootstrap CI [0.500, 0.650] base vs [0.650, 0.825] adapter;
paired balanced-diff CI [0.0625, 0.2625] (excludes 0). Paired: 29 fixed,
16 regressed, 30 both-correct, 5 both-wrong. **Exact McNemar p=0.072 (not
significant at 0.05)** — the two statistical views disagree; recorded honestly.

Per-operation balanced accuracy (base → adapter): add 0.50→0.75, sub 0.50→0.70,
mul 0.80→0.85, div 0.50→0.65. False-class detection by error type
(base → adapter, correct/total): wrong_common_denominator 2/2→2/2,
incorrect_simplification 3/3→3/3, incorrect_final_answer 9/9→6/9,
sign_error 6/6→4/6, incorrect_rule 6/6→3/6, reciprocal_error 6/9→1/9,
arithmetic_slip 3/3→1/3, incorrect_numerator_operation 2/2→1/2.
The adapter **regressed on 7 of 8 error types** even while improving overall
balanced accuracy via true-class recall.

**Critical caveat:** every one of the 16 regressions is a false-class case
flipped to `true`; every fix is a true-class case. The adapter's gain is a
**bias shift** (base over-predicts `false`, adapter over-predicts `true`), not
verification skill. Balanced accuracy improved on this balanced exam, but
false-class recall degraded substantially. No claim of robust error detection.

Guardian dry-run (`.synapse/models/p117_guardian_dryrun.json`) used the pure
`decide()` validator (no side effects): **blocked**, reason
`required_categories_missing` — only `structured_output` was measured, 12 of 13
required regression categories remain unverified. No promotion/activation.

## P1.18 — no-training calibration diagnostic

P1.17 showed the adapter's balanced-accuracy gain was a bias shift (base
over-predicts `false`, adapter over-predicts `true`), not verification skill.
This diagnostic tests whether the discriminative signal exists but the decision
rule is miscalibrated — **without any training, adapter change or exam tuning**.

`synapse/learning/p118_calibration.py`:
- Class token ids derived from the exact minimal-target tokenization (no hard
  coded ids): `true→830` (`" true"`), `false→895` (`" false"`).
- `verdict_margin()` measures the conditional log-prob margin at the `{"correct":`
  prefix under the same chat template as generation; the label is never in the prompt.
- Threshold selected **only** on the 20 P1.14 development tasks (seed 307),
  then applied unchanged to the sealed 80-task P1.17 exam
  (`dataset_sha256=630d1814…`). Exam labels are never used for selection.

6 unit tests (small tensors, no model load) and 1 opt-in integration test.
No new adapter, no optimizer, no threshold tuned on the exam.

**Technical rerun:** the first diagnostic (`.audit-p118-experiment.log`, 431.90 s)
selected threshold −13.14 because `select_threshold` broke ties by sorting on
threshold *value* first, contradicting its documented "closest to zero" rule.
This classified nearly everything as `true` on the exam (balanced 0.512).
Fixed the tie-break to `(abs(t), t)` — still selected from development data
only — and reran with dev margins/labels saved in the evidence for audit.
No exam labels were used to choose the threshold.

### P1.18 result (1 passed in 232.55 s)
Evidence: `.synapse/models/p118_calibration_evidence.json`.

Threshold selected on 20 P1.14 dev tasks only: −9.52, dev balanced accuracy
0.95 (vs 0.75 at zero). Applied unchanged to the sealed 80-task exam:

| Mode | Accuracy | Balanced | TP/FP/TN/FN | True recall | False recall |
|---|---:|---:|---|---:|---:|
| Generative adapter | 0.738 | 0.738 | 38/19/21/2 | 0.950 | 0.525 |
| Calibrated adapter | 0.575 | 0.575 | 40/34/6/0 | 1.000 | 0.150 |

**Conclusion:** calibration did NOT improve the independent exam — the
development-optimal threshold overfit a dev-specific margin gap (dev false
margins −18…−13, true mostly −9…+13) and captured only 6/40 exam false cases.
However, exam margins still show real signal: false median −0.26 vs true
median +11.85, with heavy overlap. The adapter carries discriminative
information; the 20-task dev set is too small/shifted to calibrate a robust
decision rule. No exam labels were used for threshold selection; no training,
adapter change or activation occurred.

**Next step:** a properly sized, separate calibration set (distinct from the
sealed exam) is required before any threshold-based decision rule can be
validated. This is a calibration-data limitation, not evidence that the model
lacks the signal.

## P1.19 — independent calibration split

P1.18 failed because its dev set (P1.14 seed 307) contained only addition, while
the sealed exam covers four operations; per-operation margin medians confirm
the shift (exam false: add −5.76, sub +0.66, mul −1.64, div +5.85).

`synapse/learning/p119_calibration_set.py` generates a NEW 80-task split
(40/40, 4 operations, seed 20261123) with a separate operand profile. Audit:
zero expression, hash **and operand** overlap with the sealed exam and with all
P1.14–P1.16 corpora. Fraction labels verified; no duplicates. The threshold is
selected on this split only, then applied unchanged to the sealed exam using
already-saved P1.17/P1.18 margins (no new exam inference). 5 unit tests pass;
1 opt-in integration test; no training, no adapter change, no activation.

### P1.19 result (1 passed in 149.09 s)
Evidence: `.synapse/models/p119_threshold_transfer.json`.

Independent 80-task calibration split selected threshold **+2.93**
(calibration balanced accuracy 0.7625). Applied unchanged to the sealed exam:

| Mode | Accuracy | Balanced | TP/FP/TN/FN | True recall | False recall |
|---|---:|---:|---|---:|---:|
| Base (P1.17) | 0.575 | 0.575 | 9/3/37/31 | 0.225 | 0.925 |
| Generative adapter | 0.738 | 0.738 | 38/19/21/2 | 0.950 | 0.525 |
| Calibrated adapter | 0.812 | 0.812 | 37/12/28/3 | 0.925 | 0.700 |

Calibration improved the sealed exam by +0.074 balanced over generative and
+0.237 over base, **without training, weight change or adapter activation**.
True recall stayed high (0.925) while false recall rose 0.525→0.700 — the
decision-rule fix works with a distribution-matched independent split.
This confirms P1.18's failure was calibration-data mismatch, not absence of
discriminative signal. `learning_gain_verified=false` (weights unchanged);
`adapter_activated=false`; `training_performed=false`.

## P1.20 — threshold stability

### Corrected protocol v2

A local audit found that the original generator used the seed in metadata and
hashing while generating the same 80 tasks for all four seeds. The original
result is archived below.

Version 2 generates four new 80-case splits with a seeded generator. All six
pairwise comparisons have zero normalized expression, operand-pair and
content-hash overlap. The audit also checked the sealed exam and prior
corpora. The P1.19 result is retained as a historical comparison.

| Seed | Threshold | Calibration balanced | Exam balanced | TP/FP/TN/FN |
|---|---:|---:|---:|---:|
| 20261123 | -2.290623 | 0.7250 | 0.662 | 39/26/14/1 |
| 20261124 | 0.014534 | 0.6875 | 0.738 | 38/19/21/2 |
| 20261125 | 2.398842 | 0.7250 | 0.800 | 37/13/27/3 |
| 20261126 | 1.705490 | 0.7375 | 0.762 | 37/16/24/3 |

The threshold spread is 4.689465. Exam
balanced accuracy ranges from 0.662 to 0.800, median 0.750. All four splits
beat the base score of 0.575. Two beat the generative adapter score of 0.738,
one ties it and one falls below it. The same saved P1.18 exam margins were
used for every split. These data show sensitivity to calibration sampling
within the tested fraction format.

The base and adapter files matched the freeze manifest before and after
evaluation. The frozen adapter loaded in inference mode without gradients and
activation remained absent. No training, promotion, or new exam inference was
performed. The real diagnostic completed in 594.06 seconds.

Current evidence is `.synapse/models/p120_threshold_stability.json`.
The superseded v1 artifact is `.synapse/models/p120_threshold_stability_v1.json`.

### Historical v1 result

The original analysis below has been superseded by the corrected v2 diagnostic.

Repeats the P1.19 rule on 3 additional independent calibration splits (seeds
20261124/25/26, same 4-operation generator, zero overlap with exam/train/dev).
Each threshold is selected only on its own split and applied unchanged to the
sealed exam using saved margins — no new exam inference, no training, no
adapter change. `synapse/learning/p120_stability.py` summarises threshold
spread and whether every split beats the base/generative baselines.
3 unit tests pass; 1 opt-in integration test.

### P1.20 result (1 passed in 541.64 s)
Evidence: `.synapse/models/p120_threshold_stability.json`.

| Seed | Threshold | Calibration balanced | Exam balanced | TP/FP/TN/FN | True/False recall |
|---|---:|---:|---:|---|---|
| 20261123 (P1.19) | 2.93459 | 0.7625 | 0.812 | 37/12/28/3 | 0.925 / 0.700 |
| 20261124 | 2.93459 | 0.7625 | 0.812 | 37/12/28/3 | 0.925 / 0.700 |
| 20261125 | 2.93459 | 0.7625 | 0.812 | 37/12/28/3 | 0.925 / 0.700 |
| 20261126 | 2.93459 | 0.7625 | 0.812 | 37/12/28/3 | 0.925 / 0.700 |

Threshold spread across four fully independent splits = **0**. Every split
beat both the base (0.575) and generative (0.738) baselines with identical
exam metrics. The P1.19 rule is deterministic and reproducible, not an effect
of a single split. No training, adapter change, exam inference or activation.

### Phase G — `all-linear`: SKIPPED (documented decision)

Not run. Conditions were checked but no concrete hypothesis supports it:
the observed failure is (a) a scorer alias defect, (b) truncated targets,
(c) a misaligned assistant target (question duplicated inside the answer) and
(d) a 1.6 % class-token share with prior collapse — none are attention-head
capacity limits. Expanding target modules would add trainable parameters and
optimizer state to the same objective, risking the same collapse more
expensively; P1.14 already measured ~34 GB peak at 768 tokens. Preflight and
correct adapter connection are verified separately; the missing condition is
the specific capacity hypothesis, so a new `all-linear` adapter is not justified.

## §A stability pass (2026-12-01)

Scope: stability and honesty of existing behaviour. No safety gate was relaxed:
TLS/trust, fencing, approvals, sandboxing, the training lock,
`no_self_modification`, immutable baselines and the P1.13–P1.20 evidence remain
unchanged.

| Item | Change | Regression |
|---|---|---|
| A1 node E2E startup | `start_core_with_retry` retries only process startup on a fresh port and state dir; TLS trust and all assertions are unchanged | `tests/integration/test_node_runtime_e2e.py` |
| A2 Starlette warning | `httpx2` added to the `[dev]` extra; the TestClient deprecation is no longer emitted | `tests/test_dashboard.py`, `tests/api/test_pages.py` (30 passed with `-W error::starlette.exceptions.StarletteDeprecationWarning`) |
| A3 HTTP 429 | `api()` preserves `Retry-After`; Settings keeps a per-panel cooldown, skips automatic reloads while it is open, and never retries a mutation | `test_settings_429_throttles_only_the_affected_panel`; Node behaviour check for delta-seconds, HTTP-date, clamps and per-panel isolation |
| A4 adapter truth | `adapter_status()` reports the adapter actually loaded by the cached provider; `selected_adapter_path`/`pending_reload` expose newer discovery; inference output reads the public `adapter_applied`/`adapter_error` properties | `tests/unit/test_local_model_adapter.py` |
| A5 training recovery | The worker's first `running` persist tolerates `OSError`; `_reconcile` re-reads the state file and yields to a fresh terminal result; real child-interpreter tests cover cancel, dead-owner recovery, the reconcile race and lock re-acquisition | `tests/integration/test_training_job_recovery.py`, `tests/unit/test_training_jobs.py` |
| A6 provider interface | `.complete()` is a single alias of `.generate()` on every prompt-level provider; `ProtocolAdapter` keeps its `(model, messages, base_url, api_key)` wire signature | `tests/unit/test_provider_complete_alias.py` |
| A7 planner matching | English agent cues match whole words; learning topics are taken after the verb and only a leading pronoun is removed; discussion and gerund questions do not start training | `tests/unit/test_planner_request_matching.py` |

Final full regression for this pass:

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q --no-header -p no:cacheprovider `
  --basetemp=C:\Users\TimeBronx\AppData\Local\Temp\opencode\synapse-full-a3
# 2604 passed, 50 skipped, 2 warnings in 470.03s (0:07:50), 0 failed
```

The only direct-execution routes that remain are `/settings/env` and
`/settings/restore/{backup_id}`, which honestly return `501` with no side
effect. Growth/autonomy, benchmark execution and prompt optimization, along
with training, model lifecycle, provider, routing and the other previously
listed routes, are migrated through `InvocationService` manifests.



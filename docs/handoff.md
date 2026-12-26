# Synapse Handoff

See the [Phase 15 core experiment](architecture/phase15-report.md) for the latest standalone research. It leaves the deployed model and active adapters unchanged.

## Current phase
Phase 9 — User-Directed Cognitive Development (experimental).

## Current objective
Test whether one shared parameter set can retain capability A while learning B,
and whether rehearsal helps, instead of assuming an archived adapter means the
active model kept the skill. The n=80 ablation AND a powered **3-seed**
replication are complete; the rehearsal effect on A is contradictory and not
robust. B acquisition (`b_vs_base_on_b`) is the only robust effect, including
under **global Holm n=27** (`apply_global_holm`); `replay_vs_base` is NOT 3/3
globally. `apply_global_holm`, `mcnemar_exact_power_from_rows`,
`max_grad_norm` (grad clipping) added. An owner-ready 4-arm powered factorial
plan and a read-only, fail-closed preflight now exist; the actual powered
replay-ratio + data-volume + separated data-seed/RNG-seed run remains **blocked**
on owner approval, GPU budget, a 4-arm runner and an extended sealed A exam.

Separate direction — **Adaptive Cognitive Architecture (ACA), stage 0 + own
stage-1 mini core**: durable six-kind cognitive memory with consolidation,
long-horizon project state with checkpoints/resume linked to the task board,
deterministic team composition, governed L1–L5 preflight, comprehensive
learning cycle and a from-scratch ~107k-param byte-level hybrid neural core
(`synapse/neural_core`: causal attention + gated SSM recurrence + sparse MoE +
value/world-state heads) trained only as owner-approved isolated candidates
from verified interactions; own-weight introspection and owner-approved candidate
self-improvement (`neural_core/self_improve`) are implemented without in-place or
active-weight edits. A trained 50–300M hybrid core, learned
router/planner, continual training of the own core, GNN/vision/world model
planning and L4/L5 remain unimplemented or research-only. Next slices: opt-in
orchestrator memory bridge, larger verified-corpus evaluation for the own core
and a separate owner-approved activation lifecycle with rollback; no new
dependencies or hidden writes.

## Completed changes
- Closed the direct-execution gap for Pillar I/II HTTP controls: mutating
  `/api/v1/development/*` and `/api/v1/teaching/*` endpoints now execute only
  through server-owned `InvocationService` manifests
  (`synapse/api/development_teaching_actions.py`, `synapse/api/gated_action.py`).
  GET `/development/vector` and POST `/development/gaps/detect` no longer
  create durable vectors; mutations carry invocation receipts; denial and
  idempotent replay are covered by tests. `/development/detect_gaps` is
  registered risk 1 (`goal:read`), vector/goal mutations risk 2
  (`profile:write`/`goal:manage`), teaching mutations risk 2 (`memory:write`).
- Closed settings mutation gate and repaired backup/restore + HA findings:
  `settings/backup` risk 2; `settings/set_env`/`delete_env` risk 4 approval +
  idempotency; `settings/restore` risk 5 approval + idempotency
  (`synapse/api/settings_actions.py`). `synapse/restore.py` CLI `main`,
  target-DB default, workspace-local pending markers, SQLite integrity check
  and backup-directory confinement are fixed and tested. `synapse/ha/failover.py`
  missing `os` import fixed; `/api/v1/ha/status` works without a lifespan
  container. Updated stale restore expectation in `tests/test_real_task_execution.py`
  to exercise the real approval flow (not a weakened assertion).
- Clean full-suite sweep (first run surfaced 5 failures, then fixed):
  restored the missing `@app.get("/api/v1/status")` decorator; updated the
  architecture allow-list for the documented `synapse/development` and
  `synapse/ha` packages; added `PROTOCOL_VERSION = "1.0"` to 17 modules
  required by compliance; made `synapse/audit/sbom.py` tolerate installed
  distributions with missing metadata instead of crashing; repaired the
  broken replication `/sync/resolve` route/unreachable code and persisted
  peer-sync conflicts, with `tests/unit/test_peer_sync.py`.
- Extended the unified gate to HA mutations (`ha/drain`, `ha/activate`,
  `ha/quorum`; approval + idempotency required), integration control-plane
  mutations (`integrations/upsert_mcp`, `delete_mcp`, `update_executor`,
  `update_executor_write`, `update_plugin_state`, `reset_quota`, `sync_agents`;
  new `integrations:write` capability), and durable checkpoint restore
  (`checkpoint/restore`; risk 4, approval + idempotency required). Enabling
  executor write mode selects the approval-gated action even when the
  persisted config already has `write_enabled=true`. Tests:
  `tests/unit/test_ha_integration_gate.py`,
  `tests/api/test_control_plane_gate_api.py`,
  `tests/unit/test_checkpoint_actions.py`; manifest docs updated.
- Hardened data/replication/harness boundaries in the same sweep:
  `DatasetSnapshotStore.load` now validates snapshot id/path, manifest hash
  and train/dev/holdout invariants, writes atomically, and invalid snapshots
  map to HTTP 409 in training routes (`synapse/experience/dataset.py`,
  `tests/unit/test_dataset_snapshot.py`);
  `synapse/replication/bundle.py` rejects Windows/UNC/traversal paths, enforces
  entry/total size caps, verifies declared sizes, streams hashing and imports
  atomically (`tests/unit/test_replica_bundle.py`);
  `synapse/replication/peer_sync.py` now has locked atomic persistence,
  fail-closed corrupt-state loading, strict peer URL validation, conflict
  dedup/persistence and conflict-required resolution; peer/sync mutations are
  gated under `replica/*` with `replication:sync` approval + idempotency
  (`synapse/api/replication_actions.py`, `tests/unit/test_peer_sync.py`);
  `ExternalCliHarness` emits truthful `verified`/`verified_scope`/protocol
  receipt fields on real success and `_agent_invoke` checks success, non-empty
  output and receipt (`tests/unit/test_harness_protocol.py`,
  `tests/integration/test_external_agent_gate.py`).
- Added the durable **agent task board / tasker** (`synapse/taskboard/`,
  `synapse/api/taskboard_actions.py`, `synapse/api/routes/taskboard.py`,
  `docs/architecture/taskboard.md`): SQLite WAL store scoped by
  `(tenant, workspace, board)`, explicit `open → claimed → submitted →
  completed|cancelled` lifecycle, SHA-256-hashed one-time fencing lease tokens,
  heartbeat/release/expiry recovery, dependency/parent checks, unique
  `external_ref` idempotency for external producers, append-only messages and
  lifecycle events, secret-key rejection/size caps for metadata/evidence, and
  nine `taskboard/*` InvocationService manifests with new
  `taskboard:read/write/claim/manage` capabilities. The board coordinates
  work and provenance only; it never executes work, grants capabilities, or
  promotes training data. Tests: `tests/unit/test_taskboard.py` (5) and
  `tests/api/test_taskboard_api.py` (2), including concurrent single-winner
  claim and capability denial.
- Added the **ACA stage-0 cognitive shell** (`synapse/cognition/`,
  `synapse/api/cognition_actions.py`, `synapse/api/routes/cognition.py`,
  `docs/architecture/cognition.md`): durable six-kind cognitive memory
  (`working`, `episodic`, `semantic`, `procedural`, `prospective`, `project`)
  scoped by `(tenant, workspace, user)` with provenance/verification, dedupe
  supersession, TTL expiry, deterministic recall, conservative consolidation
  (duplicates, contradiction flags + operator resolution, explicit
  verified-episodic promotion) and honest record-tombstone deletion; durable
  long-horizon project state with phases, optimistic versioning, task-board
  links/derived progress, checkpoints and `resume` context; deterministic
  11-role team composer that only intersects real grants; and a governed
  L1–L5 evolution preflight where HTTP never verifies owner approval and
  L4/L5 stay research-only. Eleven `cognition/*` manifests with new
  `cognition:read/write/manage` capabilities. Tests:
  `tests/unit/test_cognition.py` (7) and `tests/api/test_cognition_api.py`
  (3). No model training/activation, no capability grant, no execution engine.
- Added the **comprehensive learning cycle** (`synapse/growth/learning_cycle.py`,
  `synapse/api/learning_cycle_actions.py`, routes in
  `synapse/api/routes/growth.py`, `docs/architecture/learning-cycle.md`): reads
  the canonical `ExperienceStore`, classifies user-task experience by origin
  (`external_teacher` / `local_model` / `grounded_self_study`), status and
  verification source; deduplicates by training identity with
  rejected/privacy-blocked dominance; maintains a durable SQLite ledger; builds
  deterministic curriculum snapshots referencing verified records only; offers
  bounded local-model practice (`exact_match`/`token_overlap` diagnostics, never
  auto-trained); and reflects each cycle into `synapse.cognition` episodic
  memory with autonomy `training_readiness`. Read-only endpoints
  `GET /api/v1/growth/learning`, `/examples`, `/curricula`, `/practice` create
  no ledger DB; four gated actions `growth/learning_sync|curriculum|practice|cycle`
  require `memory:write` (+`llm:route` for practice, `cognition:write` for
  cycle). The learning cycle never trains/activates/promotes: actual LoRA
  training stays behind the existing `AutonomyLoop`/`train_lora` promotion
  gate. Tests: `tests/unit/test_learning_cycle.py` (5) and
  `tests/api/test_learning_cycle_api.py` (2), plus existing growth API tests.
- Extended the learning cycle and autonomy scheduler: `AutonomyLoop` now runs
  the learning reflection (`sync` + curriculum + readiness + cognitive-memory
  summary) by default outside pytest whenever verified experience is new, on
  first run, or after `SYNAPSE_AUTONOMY_LEARNING_CYCLE_COOLDOWN` (900s);
  bounded local practice is opt-in via `SYNAPSE_AUTONOMY_LOCAL_PRACTICE=1`
  (limit 1..3, tokens 64..1024, cooldown 3600s) and never trains weights.
  Learning/practice state is persisted/merged in `autonomy_state.json`.
  Local practice now checks source `acceptance_criteria` with
  `verify_task_outcome` (`verification_status/passed/checks`,
  `criteria_checked/passed/failed`; old ledger schemas migrate in place) while
  `exact_match`/`token_overlap` remain secondary diagnostics. A real local
  practice smoke with `Qwen/Qwen2.5-0.5B-Instruct` passed (answer `READY`,
  criteria passed, `changes_weights=false`, ~14s CPU) in a temporary
  workspace; no LoRA training run was performed.
- Gated `POST /api/v1/tasks/{task_id}/feedback` through the unified
  InvocationService (`task/feedback`, capability `memory:write`, risk 2,
  optional idempotency; `synapse/api/task_feedback_actions.py`). Response keeps
  the previous fields plus `invocation_receipt`; denial/replay covered in
  `tests/api/test_task_feedback.py` (4 tests).
- Created the **experimental own hybrid neural core** stage 1 from scratch
  (`synapse/neural_core/`: `tokenizer.py`, `config.py`, `registry.py`,
  `data.py`, `model.py`, `growth.py`; `synapse/api/neural_core_actions.py`,
  `synapse/api/routes/neural_core.py`, `docs/architecture/neural-core.md`):
  byte-level causal model (~107k params default) combining causal
  multi-head attention, gated recurrent SSM-style scan, sparse top-k MoE with
  load-balancing loss, value head and auxiliary world-state next-embedding
  head; trained only from `ExperienceStore` verified interactions (rejected
  examples supervise value only with LM loss masked; candidate/privacy/
  secret-like/too-long excluded); deterministic hash train/validation split;
  explicit `owner_approved` (fail-closed) and gated `neural_core/train`
  manifest (`model:train`, risk 4, owner approval required, idempotency
  required). Each run writes an immutable candidate version under
  `.synapse/neural_core/versions/<id>/` with `checkpoint.pt`, `manifest.json`
  and SHA-256, atomic `versions.json`, optional resume from latest candidate
  (architecture mismatch blocked), and **no active pointer/activation/
  promotion/base-weight edit**. Read-only `/api/v1/neural-core/status`,
  `/versions`, `/versions/{id}` create nothing. Tests:
  `tests/unit/test_neural_core_contracts.py` (4),
  `tests/unit/test_neural_core_training.py` (4),
  `tests/api/test_neural_core_api.py` (3); default core parameter count 107,073
  and int8 checkpoint compression roundtrip/ratio assertions.
- Added **own-weight access and controlled candidate self-improvement** for the
  experimental own core (`synapse/neural_core/weights.py`,
  `self_improvement.py`, `model.py`, `growth.py`;
  `synapse/api/neural_core_actions.py`, `synapse/api/routes/neural_core.py`):
  `own_weight_snapshot()` returns detached CPU clones, `own_weight_summary()`
  exposes compact shapes/norms/SHA-256 (no raw values via HTTP); read-only
  `GET /api/v1/neural-core/weights` and `/versions/{id}/weights`;
  `self_improve_core` requires explicit owner approval and an existing
  candidate, loads the latest candidate's own weights (`resume_required=True`),
  trains a new immutable candidate, records `base_version`,
  `base_checkpoint_sha256`, `weight_update` (changed tensors, L2/relative/max
  delta, before/after hashes), validation before/after and
  `improvement_status`; parent/base/active weights are untouched, checkpoint
  SHA-256 is verified on load, missing/corrupt latest blocks fail closed; no
  activation or promotion. New manifest `neural_core/self_improve`
  (`model:train`, risk 4, approval + idempotency); tests:
  `tests/unit/test_neural_core_self_improvement.py` (4),
  `tests/api/test_neural_core_api.py` (3).
- Added **stage-2 core self-development, declarative agent management and
  controlled self-replication** (`synapse/neural_core/agents.py`,
  `replication.py`, `development.py`;
  `synapse/api/core_development_actions.py`,
  `synapse/api/core_development_scope.py`,
  `synapse/api/routes/neural_core.py`,
  `docs/architecture/core-self-development.md`): scoped durable declarative
  core-agent profiles (role, requested capabilities without grant, status,
  generation, hash, events, secret/size validation) with gated
  `core_agent/create|manage|replicate`; exact SHA-256-verified candidate weight
  replication via owner-approved `neural_core/replicate` (new immutable version
  with `replication` provenance, parent unchanged); explicit owner-approved
  `neural_core/self_develop` loop combining own-weight introspection,
  candidate training/self-improvement from verified experience, agent profile
  creation/management/replication and candidate replication, returning
  `weight_update`, validation before/after, `improvement_status`,
  `agent_profiles`, `parent_checkpoint_unchanged`; no activation/promotion,
  in-place/active-weight edit, process spawn or hidden background loop. Tests:
  `tests/unit/test_neural_core_agents.py` (2),
  `tests/unit/test_neural_core_self_development.py` (3),
  `tests/api/test_core_development_api.py` (2).
- Closed the **managed agent task direct-execution gap**
  (`synapse/api/agent_runs.py`, `synapse/api/agent_run_actions.py`,
  `synapse/api/platform_actions.py`, `synapse/api/app.py`,
  `synapse/ui/web/static/dashboard.js`,
  `docs/architecture/managed-agent-task-gate.md`): loopback/origin check
  retained, routes now call `invoke_gated_action`;
  `agent_task/submit` (`agent:invoke`, risk 4, owner approval + required
  idempotency) and `agent_task/cancel` (`agent:lifecycle`, risk 2);
  `ManagedAgentRuns` bound to the invocation service at lifespan; extracted
  `submit_agent_task_record`/`cancel_agent_task_record` helpers so no route
  starts/stops jobs directly; handler revalidates `AgentTaskRequest`, returns
  nested `record`, route flattens it with `invocation_receipt` for the
  dashboard; stable `idempotency_key`, `approval_id` hint and no self-approval
  in UI; `GET /agent-executors` stays read-only. Tests:
  `tests/api/test_managed_agent_task_gate.py` (8), plus `tests/test_dashboard.py`
  and `tests/unit/test_managed_agent_runs.py` regressions.
- Added a **bounded Training Engine slice, reproducible baseline and central
  hypothesis/risk documentation** (`synapse/neural_core/growth.py`, `model.py`,
  `tests/unit/test_neural_core_training_engine.py`,
  `scripts/neural_core_baseline.py`,
  `docs/architecture/training-engine.md`,
  `docs/architecture/central-hypothesis.md`,
  `docs/architecture/risk-register.md`,
  `docs/architecture/neural-core-audit.md`): real `gradient_accumulation_steps`
  (1..64, micro-batch `loss/accumulation`, one optimizer step per step),
  optional `gradient_checkpointing` via `torch.utils.checkpoint` on
  `HybridBlock`, `stability_checks` with finite loss/grad/norm fail-closed
  checks and `training_engine.stability` manifest field; mixed
  precision/offloading/distributed honestly marked not implemented;
  `scripts/neural_core_baseline.py` produces `baseline.json` + `loss_curve.svg`
  outside the repo with tiny-run quality metrics (first run seed 42, 3 steps:
  val_loss 12.295184, perplexity ≈218640, next-byte accuracy 0.0,
  validation_before/after 12.702576/12.546572, 0.79 steps/s, int8 ×1.72) —
  honest negative/noisy diagnostic, not proof of quality or intelligence.
  Central hypothesis `max_{theta,a} Q*R/C` and the owner's risk register are
  documented as hypotheses/gaps with feature freeze until pre-registered proof.
- Added a **read-only Evolution Engine diagnostic slice**
  (`synapse/neural_core/evolution.py`, `GET /api/v1/neural-core/evolution/report`,
  `docs/architecture/evolution-engine.md`): `EvolutionWeights`,
  `evolution_objective(manifest)` implementing the bounded diagnostic
  `J(a,θ)=L_task+λ1C_compute+λ2C_memory+λ3L_regression+λ4C_latency` from
  immutable candidate manifests, `compare_candidates(registry)` ranked
  read-only comparison and `architecture_search_report(registry)` flag/
  optimizer summary; no writes, acceptance, activation, promotion,
  architecture mutation, RL or new dependencies; trusted-core separation,
  owner approval, versioning and rollback-by-immutable-versions preserved.
- Added the **stage-3 hybrid core slice** and **Python-only hardware
  diagnostics** (`synapse/neural_core/config.py`, `model.py`, `growth.py`,
  `optim.py`, `objectives.py`, `hardware.py`,
  `synapse/api/routes/neural_core.py`,
  `docs/architecture/hybrid-core-approaches.md`,
  `docs/architecture/universal-compute-platform.md`): additive legacy-off
  architecture flags (RoPE, GQA, latent-KV/MLA-style, MTP heads, QK-Clip,
  shared expert, router z-loss), `HybridMuonOptimizer` with Newton-Schulz
  orthogonalization + AdamW fallback, Bradley-Terry preference loss,
  GRPO-style advantage diagnostic, MTP loss, SAE/L1 interpretability probe,
  pure-stdlib empirical scaling-law fit, principle data gate, read-only
  `hardware_report()` in status/manifest; additive manifest fields
  `optimizer`, `objectives`, `diagnostics`, `scaling_law_report`,
  `preference_metrics`, `sae_metrics`, `hardware`. Default config, 107,073
  parameters, int8 storage, immutable owner-approved candidates and all
  existing manifest keys remain unchanged; no new deps, no API manifest
  changes, no activation/promotion/base/Qwen weight edits, no RL/AGI claims.
  Rust/HAL/backend design is documented only as a roadmap.
- Added **memory compression / low-resource storage and context packing**:
  `synapse/neural_core/compression.py` stores checkpoint tensors with >=64
  elements as symmetric int8 + per-tensor FP32 scale (small tensors FP32),
  loads via `weights_only=True` + dequantization; `CoreTrainConfig.
  checkpoint_quantization="int8"` default, manifests record format, compressed
  bytes, FP32 bytes and compression ratio. `CognitiveMemoryStore.context_pack`
  (read-only `GET /api/v1/cognition/context`) builds a bounded lossy prompt pack
  with citations/compression ratio and leaves originals/events untouched; tests
  cover int8 roundtrip/max error/storage ratio and manifest fields, bounded pack
  size/citations, and no mutation of originals or events.
- Added the durable **long-horizon coding/computer plan coordinator**
  (`synapse/horizon/` `models.py`, `planner.py`, `store.py`,
  `synapse/api/horizon_actions.py`, `synapse/api/routes/horizon.py`,
  `docs/architecture/long-horizon.md`): scoped SQLite WAL sessions/steps/
  checkpoints/events; deterministic catalog of gated step descriptors
  (`computer/inspect`, `browser/navigate|screenshot|scrape|wait|scroll|click|
  fill|evaluate`, `code/plan_fix|propose_patch|propose_model_patch|
  prepare_disposable|prepare_transfer|resume|run_tests|verify_fix|status|
  status_list`); risk/approval metadata never downgraded; params reject secrets
  and oversized JSON; budget `max_steps`, per-step attempts, retries, pause/
  resume/cancel, auto-complete when all steps completed/skipped, checkpoints
  and `resume` state survived restart; `next_step` only returns the
  `gated_action` to execute through InvocationService and never runs tools or
  approves anything. Seven gated `horizon/*` manifests and new
  `horizon:read/write/manage` capabilities; read-only `/actions`, `/sessions`,
  `/resume`, `/steps`, `/events`, `/checkpoints`. Starter template combines
  read-only computer inspect + browser navigate/screenshot/scrape for URLs +
  coding plan/status hints. Real computer-use via existing Playwright
  `SecureBrowserController`; no OS-level keyboard/mouse/desktop-screenshot
  backend was added (documented honest limit).
- Added a **4-arm owner-gated powered-factorial runner + real token accounting**
  (`synapse/development/powered_runner.py`, `tests/unit/test_powered_runner.py`;
  additive `training_cases(..., exclude=...)`). Arms `b_only`, `replay_old_a`,
  `new_a_control`, `extra_b_control`; **data seed / RNG seed / `a_train_seed`
  decoupled** (RNG seed never changes case construction; parent-A replay vs
  new-A control separated); **token accounting** on real rendered strings with a
  pluggable `token_count_fn`, `default_token_counter` (transformers tokenizer),
  strict `TokenMatchPolicy`, canonical `render_training_text`, plus post-run
  `supervised_tokens` from `TrainingRunEvidence`; `TokenMatchError` when a
  claimed `token_equalized` design is not token-matched; `RunnerBlockedError`
  fails closed unless owner approval + preflight `ready` + 4 arms + unchanged
  gate; per-cell paired McNemar + **one global Holm**; no activation/promotion;
  orchestration tested with stub trainer/evaluator, **no GPU run**.
- Added a replay-vs-modular continual-learning ablation
  (`synapse/development/replay.py`, `scripts/run_replay_ablation.py`): both
  sequential arms continue the same trajectory-A adapter, one on B examples
  only and one on B plus verified A rehearsal. The parent adapter and frozen
  base are never modified.
- Added `init_adapter_path` to `train_lora` for controlled continued training,
  with a fail-closed blocked result when the parent adapter is missing.
- Ran the ablation on all 80 sealed P1.17 A cases and 80 disjoint B cases.
  Result: A adapter 0.6000 vs base 0.5750 (+0.0250, p=0.8957), so the earlier
  n=20 A gain did **not** replicate; B adapter 0.8500 vs 0.6125 (+0.2375,
  p=0.00055). Routed 0.7250, no-replay sequential 0.7375, replay 0.6938;
  routed vs no-replay p=0.8957 and vs replay p=0.6353. Replay did not improve
  A retention (−0.0875 vs no-replay, p=0.0654). No adapter was activated.
- Added `synapse/development/routing.py` with a deterministic capability
  router and an evidence-aggregation report; `scripts/evaluate_routed_retention.py`
  reproduces the routed result without new inference.
- Routed retention on the combined 40-case suite: base 0.525, single B 0.625,
  routed A/B 0.700 (derived from previously captured raw rows).
- Added trajectory-B/modular-retention harness
  (`synapse/development/retention.py`) with a deterministic divisibility
  teacher, disjoint seeded exam, cross-domain evaluation and return-to-A
  scoring, plus `scripts/run_trajectory_b.py`.
- Generalized `default_evaluator` with injectable prompt/task functions.
- Documented the negative retention result: adapter B regressed capability A
  by −0.15 on the A exam; not claimed as retained merely because A's adapter
  still exists.
- Added `TeachingTrainingPipeline` and `TeachingTrainingResult` in
  `synapse/development/pipeline.py`: verified records → deduplicated
  ExperienceStore append → frozen dataset snapshot → `train_lora` candidate →
  development-vector outcome/evaluation records. Failures and blockers are
  returned truthfully; no promotion happens here.
- Added `ExaminationResult.from_dict()` so a stored examination can be
  reloaded for the operator CLI.
- Exposed `workspace_id_for()` as the single workspace identity helper.
- Added `scripts/run_teaching_training.py` operator CLI with an explicit
  `--owner-approved` flag.
- Added unit tests covering the full gate, candidate creation and failure.
- Added the trajectory-A harness (`synapse/development/demonstration.py`) with
  a deterministic exact-Fraction teacher, disjoint training generation, sealed
  P1.17 exam evaluation, injectable trainer/evaluator and honest reporting.
- Added `trainer_kwargs` to `TeachingTrainingPipeline` for research configs.
- Fixed two methodological defects found by real runs: training-text dedup
  collapsed distinct tasks into two answers, and class-imbalanced training data
  collapsed the model to one-class prediction. Training text now keeps the
  task envelope and training cases are label-balanced.
- Added `scripts/run_teaching_training.py` operator CLI with an explicit
  `--owner-approved` flag.

- Fixed development-integration workspace identity so task, training and
  evaluation outcomes accumulate in one vector instead of creating a new one.
- Added deterministic `AdaptiveCurriculumEngine` and `CurriculumPlan`
  derived from real goals, declared priorities and detected gaps.
- Added `independent_examine()` with teacher-free scoring, separate
  model-only / assisted scores, holdout count and regression margin.
- Extended `TeachingSession` with demonstrable evidence helpers and
  `verification_summary()`; added stored examination results.
- Hardened the teaching-session → experience bridge: an examination must
  pass before teacher material can become training experience.
- Added HTTP endpoints:
  - `GET /api/v1/development/curriculum`
  - `POST /api/v1/teaching/sessions/{id}/examine`
- Added unit and API tests for all new behaviour.
- Added `synapse/development/central.py::demonstrate_central` + `retention_decision`
  (§60): one owner-gated, independent-examination-gated vertical slice built on
  `TeachingSession` + `independent_examine` + `TeachingTrainingPipeline`. It
  returns `activated=False` / `promoted=False`, leaves
  `holdout_loss_and_no_behavioral_regression` unchanged, and does **not** prove
  the central scientific hypothesis.
- Added read-only `synapse/learning/epistemic.py` (§23): claim states,
  provenance fields, honest uncertainty, and a verified-only
  `can_become_training_knowledge` gate (user/teacher/model assertion alone is
  insufficient).
- Added read-only `synapse/learning/cognitive_memory.py` (§24): memory kinds,
  provenance/version/isolation/privacy fields, and `can_delete_record` which
  separates record deletion from neural unlearning.
- Added read-only `synapse/models/cards.py` + `scripts/generate_cards.py`:
  model and dataset cards rendered only from recorded registry/lineage/snapshot
  evidence. Missing license/evaluation/rights are `unknown (not recorded)`,
  local checkpoint paths are omitted, and nothing is evaluated, activated or
  promoted.
- Added read-only `synapse/audit/sbom.py` + `scripts/generate_sbom.py`: a
  stdlib-only CycloneDX 1.5 SBOM built from `importlib.metadata`. It performs no
  install/download/resolution, dedupes with PEP 503 normalisation, uses a
  deterministic serial number, and records a missing license as missing. The
  real environment inventory contained 184 components, 14 without a recorded
  license; `scipy` was absent.
- Added read-only `synapse/audit/licenses.py` + `scripts/generate_license_report.py`:
  a licence gap report joining the SBOM with `pyproject.toml` declarations via
  stdlib `tomllib`. It lists declared/optional dependencies, declared-but-not-
  installed names, installed components without a recorded licence and licence
  counts. It explicitly gives no compatibility, legal or compliance verdict.
  On the real environment: 184 components, 0 declared-but-missing, 14 without
  a recorded licence.
- Added a code-grounded threat-model/control matrix
  `docs/architecture/security-controls.md` and
  `tests/unit/test_threat_model_controls.py` (11 passed). It verifies API-key
  scope/fail-closed behaviour, rate limiting, capability intersection, the
  high-risk approval gate, isolation policy, redaction, control-plane secret
  rejection and tenant-audit tamper detection. It records real limits rather
  than claiming a secure system: dev-mode auth, container-to-subprocess fallback
  without Docker, a Python-level sandbox, an in-memory/unkeyed audit chain and
  no CVE scan or penetration test.

## Relevant files
- `synapse/horizon/models.py`
- `synapse/horizon/planner.py`
- `synapse/horizon/store.py`
- `synapse/api/horizon_actions.py`
- `synapse/api/routes/horizon.py`
- `docs/architecture/long-horizon.md`
- `tests/unit/test_horizon.py`
- `tests/api/test_horizon_api.py`
- `synapse/neural_core/compression.py`
- `synapse/neural_core/weights.py`
- `synapse/neural_core/self_improvement.py`
- `synapse/neural_core/agents.py`
- `synapse/neural_core/replication.py`
- `synapse/neural_core/development.py`
- `synapse/neural_core/optim.py`
- `synapse/neural_core/objectives.py`
- `synapse/neural_core/hardware.py`
- `synapse/neural_core/evolution.py`
- `tests/unit/test_neural_core_evolution.py`
- `tests/unit/test_neural_core_training_engine.py`
- `tests/api/test_neural_core_evolution_api.py`
- `scripts/neural_core_baseline.py`
- `synapse/api/core_development_actions.py`
- `synapse/api/core_development_scope.py`
- `synapse/api/agent_run_actions.py`
- `synapse/api/agent_runs.py`
- `synapse/ui/web/static/dashboard.js`
- `docs/architecture/core-self-development.md`
- `docs/architecture/hybrid-core-approaches.md`
- `docs/architecture/universal-compute-platform.md`
- `docs/architecture/evolution-engine.md`
- `docs/architecture/training-engine.md`
- `docs/architecture/central-hypothesis.md`
- `docs/architecture/risk-register.md`
- `docs/architecture/neural-core-audit.md`
- `docs/architecture/managed-agent-task-gate.md`
- `synapse/neural_core/tokenizer.py`
- `synapse/neural_core/config.py`
- `synapse/neural_core/registry.py`
- `synapse/neural_core/data.py`
- `synapse/neural_core/model.py`
- `synapse/neural_core/growth.py`
- `synapse/api/neural_core_actions.py`
- `synapse/api/routes/neural_core.py`
- `docs/architecture/neural-core.md`
- `tests/unit/test_neural_core_contracts.py`
- `tests/unit/test_neural_core_training.py`
- `tests/unit/test_neural_core_self_improvement.py`
- `tests/unit/test_neural_core_agents.py`
- `tests/unit/test_neural_core_self_development.py`
- `tests/api/test_neural_core_api.py`
- `tests/api/test_core_development_api.py`
- `tests/api/test_managed_agent_task_gate.py`
- `synapse/growth/learning_cycle.py`
- `synapse/growth/autonomy.py`
- `synapse/api/learning_cycle_actions.py`
- `synapse/api/task_feedback_actions.py`
- `synapse/api/routes/growth.py`
- `docs/architecture/learning-cycle.md`
- `tests/unit/test_learning_cycle.py`
- `tests/unit/test_growth_autonomy.py`
- `tests/api/test_learning_cycle_api.py`
- `tests/api/test_task_feedback.py`
- `synapse/cognition/models.py`
- `synapse/cognition/validation.py`
- `synapse/cognition/memory.py`
- `synapse/cognition/projects.py`
- `synapse/cognition/team.py`
- `synapse/cognition/development.py`
- `synapse/api/cognition_actions.py`
- `synapse/api/routes/cognition.py`
- `docs/architecture/cognition.md`
- `tests/unit/test_cognition.py`
- `tests/api/test_cognition_api.py`
- `synapse/taskboard/models.py`
- `synapse/taskboard/store.py`
- `synapse/api/taskboard_actions.py`
- `synapse/api/routes/taskboard.py`
- `docs/architecture/taskboard.md`
- `tests/unit/test_taskboard.py`
- `tests/api/test_taskboard_api.py`
- `synapse/api/replication_actions.py`
- `synapse/replication/bundle.py`
- `synapse/replication/peer_sync.py`
- `synapse/experience/dataset.py`
- `synapse/harnesses/protocol.py`
- `tests/unit/test_peer_sync.py`
- `tests/unit/test_replica_bundle.py`
- `tests/unit/test_dataset_snapshot.py`
- `synapse/api/ha_actions.py`
- `synapse/api/integration_actions.py`
- `synapse/api/checkpoint_actions.py`
- `tests/unit/test_ha_integration_gate.py`
- `tests/api/test_control_plane_gate_api.py`
- `tests/unit/test_checkpoint_actions.py`
- `synapse/api/settings_actions.py`
- `synapse/api/routes/settings.py`
- `synapse/restore.py`
- `synapse/ha/failover.py`
- `tests/unit/test_restore.py`
- `tests/unit/test_ha_failover.py`
- `tests/api/test_settings_api.py`
- `synapse/api/development_teaching_actions.py`
- `synapse/api/gated_action.py`
- `synapse/api/routes/development.py`
- `synapse/api/routes/teaching.py`
- `tests/unit/test_development_teaching_gate.py`
- `tests/api/test_development_teaching_api.py`
- `synapse/development/integration.py`
- `synapse/development/curriculum.py`
- `synapse/development/demonstration.py`
- `synapse/development/pipeline.py`
- `synapse/development/retention.py`
- `synapse/development/replay.py`
- `scripts/run_replay_ablation.py`
- `tests/unit/test_replay_ablation.py`
- `synapse/development/routing.py`
- `scripts/evaluate_routed_retention.py`
- `tests/unit/test_capability_routing.py`
- `scripts/run_trajectory_a.py`
- `scripts/run_trajectory_b.py`
- `tests/unit/test_trajectory_b_retention.py`
- `tests/unit/test_trajectory_a_demonstration.py`
- `tests/unit/test_teaching_training_pipeline.py`
- `synapse/development/examination.py`
- `synapse/development/__init__.py`
- `synapse/learning/sessions.py`
- `synapse/learning/session_to_experience.py`
- `synapse/api/routes/development.py`
- `synapse/api/routes/teaching.py`
- `tests/unit/test_adaptive_curriculum.py`
- `tests/unit/test_independent_examination.py`
- `tests/unit/test_development_integration.py`
- `tests/unit/test_teaching_sessions.py`
- `tests/api/test_development_teaching_api.py`

## Architecture decisions
- No new neural module was introduced. The curriculum engine is deterministic
  and shadow-mode by design; a learned selector must beat it on real data.
- Independent examination never scores teacher explanations or assisted
  practice. Ecosystem gains are reported separately from model-only ability.
- Teacher output becomes training experience only with explicit usage rights
  plus independent verification.
- Research training data must be label-balanced; otherwise the small model
  collapses to one class. This was observed, reproduced and fixed rather than
  reported as a learning gain.

## Research artifacts
- `docs/models/replay-ablation.md`: n=80 replay-vs-modular ablation. The A
  gain did not replicate (0.5750 → 0.6000, p=0.8957); B replicated
  (0.6125 → 0.8500, p=0.00055). Routed, no-replay and replay strategies are
  statistically indistinguishable; rehearsal did not improve A retention.
- `docs/models/routed-retention.md`: routed A/B adapters reach 0.700 on the
  combined 40-case suite vs 0.625 for B alone and 0.525 for the base; derived
  from existing raw rows, no new inference. The n=80 replication note records
  that the A component did not hold up.
- `docs/models/trajectory-b-retention.md`: B gain +0.20 (0.55 → 0.75), but
  adapter B regressed A from 0.65 to 0.50 (−0.15); McNemar p=0.2891, no
  significance claim. No adapter was activated.
- `docs/models/trajectory-a-h3.md`: trajectory-A evidence (base 0.50 →
  candidate 0.65 on 20 sealed cases, McNemar p=0.6072, **not significant**;
  trainer gate blocked promotion because holdout loss worsened). Two earlier
  flawed runs and their fixes are documented.
- `docs/models/teaching-pipeline-smoke.md` records a synthetic-fixture run
  that produced a **real** LoRA parameter update: holdout loss 4.919477 →
  4.823173, 1,605,632 trainable parameters, nonzero gradients and LoRA delta
  norm 0.165853, adapter reload forward pass true. Base model hash was
  recomputed and matched. The trainer's candidate gate said `promoted`, but no
  adapter was activated and no capability claim is made.
- `scripts/teaching_pipeline_smoke.py` reproduces the fixture run.
- Added a **powered retention-factorial pre-registration + read-only preflight**
  (`synapse/development/powered_experiment.py`,
  `scripts/validate_powered_experiment.py`,
  `tests/unit/test_powered_experiment.py`,
  `docs/models/powered-factorial-protocol.md`). The target design is 4 arms × 4
  data seeds × 4 RNG seeds = 64 runs with a token-matched new-A control and
  extra-B control, one global Holm family, α=0.05, min-effect 0.05, n=800. The
  preflight fails closed on missing owner approval/budget, changed promotion
  gate, activation/promotion, holdout tuning, coupled data/RNG seeds, unmatched
  controls, the 80-case A exam and a two-arm runner. It executes no GPU work.
  Current target plan is **blocked** by 5 prerequisites; no result is claimed.
- Added an **extended sealed A exam** (`synapse/learning/p117_exam.py`
  `generate_extended_exam`, `synapse/development/powered_exam.py`,
  `scripts/freeze_powered_exam.py`, `tests/unit/test_powered_exam.py`):
  deterministic n=800 balanced exact-`Fraction` exam disjoint from the original
  80-case exam and the registered training seeds, sealed with a dataset/seal
  SHA256 manifest, verified by re-generation, no silent overwrite.
  `target_plan_with_frozen_exam` records the frozen hash and leaves only owner
  approval, GPU budget and the multi-arm runner blocked. Nothing is committed,
  trained or evaluated on it.

## Commands executed
```
.\.venv\Scripts\python.exe -m pytest -q -m unit
.\.venv\Scripts\python.exe -m pytest -q -m api
.\.venv\Scripts\python.exe -m pytest tests/unit -q
.\.venv\Scripts\python.exe scripts\run_replay_ablation.py ... --owner-approved
```

## Test results
- Full suite (`pytest -q`, isolated basetemp, `2026-12-25`): **2954 passed, 49 skipped, 1 failed, 2 warnings in 738.02s** (3004 collected). The single failure is the known transient timing test `tests/unit/test_managed_agent_runs.py::test_opencode_stop_waits_for_the_process_tree` (8s child-process cleanup timeout under full-suite load); it passes alone (2.02s) and passed in two previous full runs, so the underlying race is not claimed fixed. `tests/api/test_router_api.py` (10 tests) passes deterministically after isolating the fixture's workspace (`tmp_path`) from persisted mycelial route history; no tests were removed or weakened.
- Unit marker (`-m unit`): **902 passed, 1 skipped**; API marker (`-m api`): **67 passed**; last targeted evolution/training-engine/neural-core suite: **33 passed**.
- Targeted new/affected tests: own neural core contracts 4 + training 4 + self-improvement 4 + agents 2 + self-development 3 + API 3 + core-development API 2 = 22 passed (tokenizer/config/registry/corpus/split, forward-backward/causality/generate for attention+SSM+MoE+value+world, owner-approval fail-closed, immutable candidate versioning/resume/no active pointer, gated HTTP training with approval/idempotency, int8 checkpoint compression roundtrip/ratio/manifest fields, detached own-weight summary, self-improve from own latest weights leaving parent unchanged, corrupt-latest fail-closed, declarative agent profiles lifecycle/replication, exact candidate replication and explicit self-develop cycle, HTTP weights/self-improve/replicate/self-develop/agents approval/idempotency/replay); learning-cycle unit 7 + API 2; growth autonomy 16; growth API 7; task feedback 4; cognition unit 8 + API 3 (incl. bounded context pack); horizon unit 3 + API 1; taskboard unit 5 + API 2; dataset snapshot 6; replica bundle 3; peer sync/replication gate 8; harness protocol + external agent gate 12; HA/integration/checkpoint gate 17; restore/HA/settings 25. `black/flake8(F)` clean on new files (legacy files have pre-existing unused-import findings; no tests removed/weakened).
- Real local practice smoke (manual, temp workspace, no repo artifacts): `Qwen/Qwen2.5-0.5B-Instruct`, verified example with `output_contains:READY` → output `READY`, `verification_status=passed`, `criteria_passed=1`, `exact_match=true`, `changes_weights=false`, ~14.2s CPU. Real own-core training was exercised only in test temp workspaces with tiny/default-size 1–3-step runs (~107k params, 1 API step); no large-scale or activation run performed.
- Added `tests/unit/test_dataset_snapshot.py` integrity cases, bundle traversal/tamper cases, peer-sync validation/corrupt-state/conflict-route-gating cases, real CLI harness receipt proof, and task-board lifecycle/lease/concurrency/API tests; full suite verified green above.
- The replay run completed both arms. The command wrapper returned a non-zero
  PowerShell code because tqdm wrote to stderr; the result JSON and both
  completed training manifests were produced and verified.

## Known open issues from `docs/architecture/neural-core-audit.md`

The 26-formula math/architecture audit (stdlib-only read-only review + tiny
baseline) found honest gaps, not hidden regressions:

- Actual tiny weights are weak: 6-step baseline `mean_cross_entropy=12.152993`
  vs `ln(259)≈5.557` (worse than uniform), `next_byte_accuracy=0.0`,
  perplexity ≈1.9e5, while `validation_loss_improved=True` and
  `weight_update.relative_l2_delta=0.002409`. Passing tests and a falling loss
  are **not** proof of quality/intelligence.
- `qk_clip_tau` does not bound attention logits: it reaches
  `HybridMuonOptimizer` as a float applied to orthogonalized matrix updates;
  `model.py` only reports `last_max_logit`.
- `scaling_law_report` is a fit of one run's step losses with constant `N`,
  proxy tokens `step*batch_size*max_seq_len`, no real sequence lengths and no
  `gradient_accumulation_steps` factor; empirical diagnostic, not Kaplan/
  Chinchilla validation.
- Router z-loss is additionally multiplied by `moe_aux_weight`; `moe_aux_loss`
  does not use `lm_weight`, so rejected examples influence the router.
- `values` uses `normalized[:, -1, :]` with right padding; no gather of the
  last valid position, hidden at PAD is nonzero due to bias/`shared_expert`.
- `clamp_min(eps)` in Bradley-Terry kills gradients in the saturated region;
  the Muon momentum branch lacks a `(1-momentum)` grad factor.
- `AGENTS.md` build/verify comments still show old `754/1` and `38` marker
  counts; current evidence is `902/1` and `67` (`docs/handoff.md`).

These are recorded as open issues; no COMPLETE/AGI/quality claim is made.

## Known failures
One in this run: the known full-suite-only transient timeout in
`tests/unit/test_managed_agent_runs.py::test_opencode_stop_waits_for_the_process_tree`
(alone 2.02s, passed in two previous full runs); the underlying
timing/cleanup race is not claimed fixed and no test was weakened.

## Blockers
- Router is marker-based and not learned; it is not proof of general skill
  routing.
- Trajectory A is non-significant at n=20 (p=0.6072) and its +0.15 gain did
  not replicate at n=80 (+0.0250, p=0.8957). A retention is therefore not
  established for a demonstrated A competence.
- Trajectory B is significant at n=80 (p=0.00055), but retention comparisons
  are not: routed vs no-replay p=0.8957, routed vs replay p=0.6353, replay vs
  no-replay on A p=0.0654. Thirteen comparisons were run without multiplicity
  correction; only the B result survives a Bonferroni threshold.
- The replay arm's optimization was unstable (final step loss 5.07 vs 0.02), so
  its A regression is confounded with training stability.
- Multi-seed (n=3, seeded + per-arm RNG reset) now available. But:
  `replay_vs_no_replay_on_a` is contradictory (original −0.0875 vs multi-seed
  +0.0708) and NOT significant after Holm; `no_replay_vs_adapter_a_on_a` flips
  0.0 → −0.0792; rehearsal confounded with extra data/tokens; `b_train_seed`
  coupled to `seed`; `a_train_seed` not varied; original n=80 not seeded; no
  global multiplicity; per-case power ~hundreds of cases for a +0.07 effect;
  across-seed SD noisy at n=3. H4 strict and H6 not established.
- `retention_stats` power is paired-normal approximation, not exact McNemar;
  `sigma_diff` must be supplied or inferred from raw rows.

## Next safe action
Feature freeze: after the completed evolution-diagnostics, Training Engine
slice and reproducible baseline, **do not add new architecture flags,
optimizers, objectives, reports, Rust/HAL/backends or autonomous lifecycle**
until the central hypothesis `max Q*R/C` has a pre-registered experimental
protocol and first reproducible evidence (`docs/architecture/central-hypothesis.md`,
`docs/architecture/risk-register.md`). Complete the architecture/math audit
and reference tests; then owner approval + GPU budget are required for the
1M/10M/50M/150-300M architecture factorial. Continue closing only the already
classified direct-execution surfaces (remaining workspace/session/approval/log
UI control-plane routes) as small slices; `task/feedback`, managed agent tasks
and core-development actions are already gated. Add authenticated peer transport
before claiming live peer sync; Docker smoke with real credentials still
pending. The learning reflection runs automatically in `AutonomyLoop` outside
pytest; bounded local practice is opt-in.
Own core (`synapse/neural_core/`, stage-1 prototype) grows only as owner-approved
isolated candidates via `neural_core/train`; int8 checkpoint storage and bounded
memory context pack reduce resource use. Next growth steps are larger
verified-corpus evaluation with independent holdout/behavioral checks, a
separate owner-approved activation/rollback lifecycle (not implemented), a
learned-router research prototype without activation, and wiring the own core
to call gated tools without bypassing InvocationService.
Long-horizon plans are durable and resumable via `/api/v1/horizon/*`; real
computer control today is Playwright browser automation + read-only
`computer/inspect` (no OS-level mouse/keyboard/screenshot backend yet).
The multi-seed powered GPU experiment, a real LoRA run and training the own
core at 50–300M scale require explicit owner approval, GPU budget and
frozen-exam/token-match prerequisites before any retention/quality claim.

## Phase 10 update (2026-12-25, Scientific Validation & World Benchmark Infrastructure)

**Статус:** EXPERIMENTAL / IN PROGRESS. P0, P1, P2-модуль и реестры P2–P4
выполнены в объёме малых срезов; P5/P6 — `[B]` (не запускались); P3/P4 — все
30 записей `N/A` (официальные версии/лицензии/методологии/доступность не
проверялись, harness'ы не интегрированы, заглушек нет); центральная гипотеза
`max Q·R/C` по-прежнему НЕ доказана. Заморозка архитектуры сохраняется, новых
зависимостей/коммитов/push нет, базовые/Qwen веса и active adapters не
менялись.

- **P0 (математика):** исправлены 7 находок аудита — QK-Clip применяется к
  attention logits в `model.py` (не к matrix updates оптимизатора); Bradley–
  Terry на `softplus` с ненулевым градиентом; value head gather последней
  валидной позиции при right-padding; независимые коэффициенты MoE aux/z-loss
  с маской `attention_mask * lm_weight`; Muon momentum lerp
  `m*buf + (1-m)*grad`; token-weighted gradient accumulation + реальные
  supervised tokens в `step_history`/`training_engine.tokens`/
  `scaling_law_report`; `training_engine.stability` сохраняется при blocked
  training. Independent reference/gradient tests:
  `tests/unit/test_neural_core_math_reference.py` (9 passed).
- **P1 (root cause `CE > ln(vocab_size)`):** tied `token_embedding`
  инициализировался `N(0,1)`, давая logits std ≈ 4.05 и CE ≈ 12.33; добавлен
  `SynapseHybridCore._init_parameters()` с `N(0,0.02)` (имена/формы/75 keys
  сохранены), начальная CE ≈ 5.56. `scripts/neural_core_diagnostics.py`:
  uniform 5.556828, unigram 3.756061, parity max diff 0.0, gradient check rel
  err 0.013064, single-batch overfit 5.531138→2.66715 за 40 шагов, tiny-dataset
  5.567328→2.325984 за 40 шагов (CPU, seed 42, lr 0.005; диагностики, не
  обобщение). Тесты `tests/unit/test_neural_core_diagnostics.py` (7 passed).
  Повторный baseline CLI (6 шагов, seed 42, lr 3e-4): validation_before/after
  5.749794/5.627707 (`improved=True`), mean CE 5.528776, perplexity 251.835429,
  next-byte accuracy **0.0** (189 positions), version_id
  `core_20261225T124932_ac69aa`, checkpoint_sha256 `ce64314af…976c04`; это
  по-прежнему крошечный синтетический прогон, не качество ассистента.
- **P2:** `synapse/evaluation/engine.py` — versioned registry v1.0 (30
  бенчмарков, SHA-256 `0d3f841e…5d083`), три независимых режима
  `synapse_core_only` / `synapse_core_plus_tools` / `synapse_full_system`,
  запрет слияния в единую метрику интеллекта (`EvaluationEngineError`), отказ
  записывать результаты для `N/A`/неинтегрированных записей. Тесты
  `tests/unit/test_evaluation_engine.py` (6 passed). Документы:
  `docs/architecture/evaluation-engine.md`,
  `docs/architecture/evaluation-harness-registry.md`,
  `docs/architecture/neural-learning-benchmarks.md` (P3),
  `docs/architecture/world-benchmark-suite.md` (P4).
- **P3/P4:** `N/A`; **P5:** `docs/models/phase10-scaling-preregistration.md`
  (107K/1M/10M/50M/150M/300M, equal-compute Dense/SSM/MoE/hybrid,
  pre-registered α/min-effect/n, статистика, бюджет TBD) — прогонов нет;
  **P6:** `docs/architecture/evolution-benchmark.md` (10 треков, immutable
  candidates, isolated env, независимые критерии) — все `N/A`.
- **P7:** `docs/architecture/phase10-report.md` с фактическими числами и
  ограничениями.

**Проверка (фактически запущено):**
- targeted neural-core + math/diagnostics/evaluation: **122 passed in 60.66s**;
- `-m api`: **67 passed, 2959 deselected in 172.85s** (3026 collected);
- `-m unit`: **924 passed, 1 skipped, 2101 deselected, 2 warnings in 168.97s**;
- `black --check` / `flake8 --max-line-length=100 --select=F` на изменённых
  файлах: clean (11 files unchanged, flake8 exit 0);
- полный `pytest` без `-m` в Phase 10 не перезапускался; известный
  load-dependent transient `test_opencode_stop_waits_for_the_process_tree`
  не ослаблялся и не заявляется исправленным.

**Открытые ограничения:** нет больших training curves, GPU/hardware
benchmarks, независимых экзаменов, retention-отчёта собственного ядра; P5/P6
заблокированы owner approval/бюджетом; официальные harness'ы не проверены;
`AGENTS.md` со старыми счётчиками 754/1 и 38 не редактировался. Следующий
шаг — проверка официальных версий/лицензий P3/P4 и approval бюджета P5/P6,
затем реальные прогоны; без этого никаких заявлений о качестве/AGI/retention.

## Phase 11 update (2026-12-26, Neural Genesis & Experimental Validation)

**Статус:** EXPERIMENTAL, не COMPLETE, не AGI, не доказательство retention
или превосходства hybrid-архитектуры; центральная гипотеза `max Q·R/C`
остаётся НЕ доказанной. Pre-registration
`docs/models/phase11-preregistration.md`
(SHA-256 `566a005276cb042daa9c6ade0c7a82c6629c7916850cc35fed27f6f36d1236d2`)
заморожена и не редактировалась. Базовые/Qwen веса и active adapters не
менялись; новых зависимостей/артефактов в репозитории/`git push` нет.
Полный отчёт: `docs/architecture/phase11-report.md`.

- **GPU-прогон (RTX 3060 12.88 GB, torch 2.8.0+cu126, CUDA 12.6, float32):**
  все 5 этапов завершены; артефакты — вне репозитория
  (`...\Temp\opencode\phase11_run1`, 75 официальных training runs; 89
  уникальных checkpoint'ов проверены SHA-256, 0 missing/mismatch).
  Официальные этапы: P1 14.98 мин, P2 6.78, P3 22.25, P4 7.96, P5 9.36 —
  итого **61.32 мин** из бюджета 60–90. Первый дефектный P5 (10.13 мин,
  чистый zero-padding → мёртвые новые юниты, кривая совпала с
  `107k_continued`) отброшен и сохранён как `p5_zero_padding_bug.json`;
  суммарно со всеми запусками 71.45 мин.
- **P0:** независимые math/gradient/mask/MoE/grad-accum проверки и
  process-tree flake fix сохранены; `test_phase11_p0_validation.py` 5 passed,
  `test_neural_core_math_reference.py` 9 passed.
- **P1:** TinyStories (локальный bounded 2 MB slice, hash-split 85/15, valid
  prefix held-out test) и WikiText-2 (bounded prefixes официальных splits),
  synthetic; seeds `[11,12]` (synthetic `[31]`), 107K/1M core + Dense
  baselines. Все 18 runs finite; resume equivalence `True/True`, CE diff 0.0.
  TinyStories val CE: core_107k 3.0721±0.0129, core_1m **2.8173±0.0002**,
  dense_1m 2.8899±0.0329, bigram **2.2688**; WikiText-2 val CE: core_107k
  3.3273, core_1m 3.1900, dense_1m 3.1761, bigram **2.4511**. Локальный
  bigram сильнее обученных за 100–120 шагов моделей; n=2, не доказательство
  архитектуры.
- **P2:** 6 локальных byte-level задач (`LOCAL_IMPLEMENTATION_NOT_OFFICIAL_HARNESS`)
  × seeds `[401,402]`; ни одна не решена (copy нестабилен: seed401 acc
  0.9186/exact 0.3281 vs seed402 acc 0.2012/exact 0; modular_arithmetic CE
  2.950 хуже unigram 2.298, acc 0.0684; mqar acc 0.2490/exact 0.0508;
  остальные на уровне/ниже baselines). Официальные метаданные BabyLM, BLiMP,
  RULER, LongMemEval, BFCL проверены (versions/licenses/methodology), но
  статус всех — `verified_not_run`; официальных чисел нет.
- **P3:** 5 реальных parameter-matched arms (107K, отклонение ≤0.32%), 6
  seeds × 80 шагов, все finite. Val CE: ssm **3.2143±0.0111**, transformer_ssm
  3.2788, synapse_hybrid 3.3031, dense_transformer 3.3128, transformer_moe
  3.3337. Primary pre-registered H3a (hybrid < dense, ≥0.05, p<0.05):
  mean diff dense−hybrid +0.0097 натс, 95% CI [−0.0030,+0.0200], exact
  sign-flip p=0.1875 → **не подтверждена**; secondary Holm contrasts все
  не отвергнуты. Превосходство hybrid не заявляется.
- **P4:** `sequential`/`joint`/`replay`, 3 synthetic задачи, seeds `[201..203]`
  (n=3). Описательно: joint лучший final CE 2.0878±0.0220 / avg acc
  0.1080±0.0180 / learning efficiency; replay лучший retention 0.9903±0.0087
  и forgetting 0.0018±0.0017; sequential final CE 3.8092±0.2112; все exact
  sign-flip p≥0.25 → **underpowered, inferential-выводов нет**.
- **P5:** 107K→1M expert hidden 64→1215 (top-left copy), seeds `[301,302]`,
  60+60 шагов. H5a function preservation подтверждена (max abs logit diff
  4.77e-7 ≤1e-6, immediate eval CE == phase-1 CE). H5b: FLOPs proxy 55.3%
  от scratch (да), wall-clock 110.7 vs 106.2 s (нет) → частично. H5c:
  expanded val CE 2.9511±0.0331 vs scratch 2.8009±0.0199 (хуже на 0.1502
  натс), n=2 p=0.5 → не подтверждена (описательно). H5d: immediate retention
  да, convergence target CE за 60 шагов не достигнут. Раскрытое отклонение:
  чистый zero-padding создавал dead units; заменён на function-preserving
  детерминированный малый `N(0,0.02)` в новых исходящих столбцах, P5
  перезапущен (pre-registration не менялась).
- **Проверка:** targeted Phase 11 **41 passed**; `-m unit` **938 passed,
  1 skipped** (3068 collected); `-m api` **67 passed**; полный нефильтрованный
  `pytest -q -n 8 --basetemp=<вне репозитория>` — **3018 passed, 50 skipped,
  3 warnings in 273.75 s** (3068 collected); `black --check` 16 files
  unchanged, `flake8 --select=F` clean. Новые зависимости не добавлялись,
  тесты не ослаблялись, артефакты/checkpoint'ы вне репозитория, `git push`
  не выполнялся.

**Открытые ограничения Phase 11:** малые шаги/выборки (n=2–6), bounded
локальные данные и задачи не являются официальными бенчмарками; P4/P5
underpowered; P5 n=2 и post-hoc исправление dead-unit; FLOPs proxy не равен
wall-clock; официальные harness'ы не запускались. Центральная гипотеза
`max Q·R/C` не доказана; заявлений о AGI/COMPLETE/retention/превосходстве
архитектуры нет.


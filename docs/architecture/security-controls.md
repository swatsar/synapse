# Security control matrix (code-grounded)

**Status: EXPERIMENTAL.** This is a read-only inventory of security controls
that exist in the repository, with their real limits. It is **not** a
penetration test, a formal threat-model validation, a CVE scan, or a
compliance/assurance certificate.

**Last checked:** 2026-12-02 against the current working tree.
**Primary evidence:** `tests/unit/test_threat_model_controls.py` (11 passed),
plus the existing P0 and compliance suites referenced below.

---

## 1. Assets

| Asset | Why it matters |
|---|---|
| API control plane | Can start tasks, read state, change settings |
| Capability grants / tokens | Decide which tools and paths an agent may use |
| Plans and approvals | Authorize risky actions; a replayed or edited plan is dangerous |
| Secrets (provider keys, tokens) | Direct financial and data access |
| Audit trail | Detection, accountability, incident reconstruction |
| Tenant/workspace state | Cross-tenant disclosure or mutation |
| Model weights and adapters | Unauthorized self-modification or promotion |
| Host and worker processes | A malicious skill runs with host-user privileges |

## 2. Trust boundaries

```
remote client ──► API (auth, rate limit, CORS)
                   │
                   ▼
              orchestrator (capability check, plan hash, approval)
                   │
        ┌──────────┴───────────┐
        ▼                      ▼
  worker / sandbox        credential store
  (isolation, env,        (secret:// references,
   resource limits)        masked audit)
        │
        ▼
   host OS / filesystem / network

LLM output ──► plan ──► tool invocation   (untrusted input)
tenant A   ◄─► tenant B                   (state partition boundary)
package index ──► installed environment   (supply chain)
```

## 3. Threat actors and assumptions

- **Unauthenticated network client** — can reach a listener if it is exposed.
- **Authenticated low-privilege client/agent** — has a valid key but not all
  capabilities; may try to widen its own grants through request data.
- **Malicious or buggy skill / LLM-generated code** — runs inside the worker
  path; may attempt network, filesystem, process or secret access.
- **Compromised tenant** — may attempt to read or mutate another tenant's state.
- **Local process on the host** — outside the application boundary; host
  compromise is out of scope.
- **Supply-chain attacker** — malicious or vulnerable dependency; only an
  inventory exists today.

## 4. STRIDE summary

| Threat | Main controls | Residual risk |
|---|---|---|
| **S**poofing | `X-API-Key` with `secrets.compare_digest`; WebSocket token; loopback-only desktop mode | Dev mode without a key; API key is a shared secret, not per-user identity |
| **T**ampering | Plan hash + approval fingerprint; single-use approval; hash-linked tenant audit chain; atomic control-plane writes | Audit chain is in-memory and unkeyed; a writer who can rewrite the whole chain can recompute it |
| **R**epudiation | Audit events on capability checks/executions; approval records | Audit is not a durable WORM ledger; no external anchoring |
| **I**nformation disclosure | Secret references, masked audit, recursive redaction, worker env allowlist, tenant-scoped stores | Env secrets are plaintext in the API process; prompt/UI redaction is heuristic; host access bypasses all of it |
| **D**enial of service | Per-process rate limit, execution timeouts, resource-limit validation | Rate limit is in-memory/IP-based; no distributed quota or ingress protection |
| **E**levation of privilege | Capability intersection, high-risk approval, isolation policy, forbidden weight actions | Container policy silently falls back to subprocess without Docker; sandbox is Python-level, not an OS jail |

## 5. Control matrix

Status legend: **enforced** = code path plus a test in this slice;
**conditional** = depends on configuration/deployment; **partial** = useful but
not a hard boundary; **inventory** = documentation only.

| # | Control | Code anchor | Evidence | Status / limits |
|---|---|---|---|---|
| 1 | REST API-key authentication | `synapse/api/app.py::api_key_auth` | `test_api_key_is_fail_closed_when_configured`, `test_api_key_does_not_protect_health_ui_or_local_desktop`, `test_api_key_is_optional_in_dev_mode` | **conditional.** Active only when `SYNAPSE_API_KEY` is set. Protects `/api/*`, `/task*`, `/checkpoint*`, `/rollback*`. `/health`, `/`, static files, `/docs` and `/openapi.json` stay public. Header only — SECURITY.md also mentions a query parameter, which the REST middleware does not implement. |
| 2 | Non-loopback listener refuses to start without a key | `synapse/main.py::run_full` | Startup guard (`ValueError` when no key and not local) | **enforced at startup.** Direct localhost desktop mode is explicitly unkeyed; reverse-proxy headers disable that local bypass. |
| 3 | Rate limiting | `synapse/api/middleware.py::make_rate_limit_middleware` | `test_rate_limit_rejects_over_limit_and_skips_health` | **partial.** Default 60 requests/minute per client IP, in-memory and per process; `/health`, `/metrics` and session event polling are exempt. Not a distributed or volumetric-DoS defence. |
| 4 | Capability authorization | `synapse/security/capability_manager.py::CapabilityManager` | `test_context_capabilities_cannot_widen_manager_grants`; `tests/unit/test_p0_runtime_invariants.py` | **enforced.** Authorization is the intersection of the manager grant and the (optional) context restriction. A context list cannot mint a capability; revocation takes effect immediately. |
| 5 | No silent capability auto-grant | `synapse/core/security.py::CapabilityManager.check_capabilities` | P0 invariant tests | **enforced.** A denied capability is returned as blocked; the old auto-grant behaviour is gone. |
| 6 | High-risk human approval | `synapse/security/execution_guard.py::check_execution_allowed`, `synapse/core/orchestrator.py` | `test_execution_guard_blocks_high_risk_without_approval`; P0 approval-binding tests | **enforced.** Risk level ≥ 3 (configurable via `SYNAPSE_APPROVAL_RISK_THRESHOLD`) is blocked without approval. A bare `_approval_granted` boolean is not enough: the orchestrator requires an approval id and the exact plan hash. |
| 7 | Approval integrity and single use | `synapse/security/approval_authority.py` | `validate()` checks fingerprint, principal, workspace, tenant, manifest version, binding, expiry, status; `consume()` | **enforced.** Details are redacted before persistence. An approval cannot be replayed after consumption or after the action parameters change. |
| 8 | Isolation selection | `synapse/core/isolation_policy.py` | `test_isolation_policy_escalates_risk_and_unknown_trust` | **enforced as policy.** Unknown trust → container; unverified → sandbox; risk ≥ 3 → container; trusted low-risk → main process. |
| 9 | Container requirement at runtime | `synapse/runtime/worker_backend.py` | Code inspection | **partial.** If Docker is unavailable, `CONTAINER` is silently downgraded to `SUBPROCESS`; there is no audit record at that point. High-risk approval is still required, but the isolation guarantee is not hard. |
| 10 | Worker environment hygiene | `synapse/runtime/worker_backend.py` | `SAFE_ENV_VARS` allowlist; `-I -B`; temporary cwd; parent watchdog | **partial.** Provider keys and other non-allowlisted environment variables are not inherited. This is process isolation, not an OS sandbox. |
| 11 | Sandbox network restriction | `synapse/runtime/worker_backend.py` runner | `socket.socket` is replaced when `isolation_type == "sandbox"` and no network capability is present | **partial.** Python-level monkeypatch only. Native extensions, subprocesses or a reload can bypass it; filesystem and process access are not jailed. |
| 12 | Secret resolution and masking | `synapse/llm/credentials/store.py` | Audit logs record `ref`, backend and `masked`; never the value | **enforced at this boundary.** The default env backend keeps secrets in the process environment by design; encrypted DB is optional. `.env` is gitignored. |
| 13 | Redaction before UI/audit | `synapse/security/approval_authority.py::redact_sensitive` | `test_redaction_masks_nested_secret_keys_only` | **enforced for mapped keys.** Recursive dict/list handling; `prompt` is deliberately treated as sensitive. Heuristic key matching, not content classification. |
| 14 | Integration declarations cannot persist secrets | `synapse/integrations/control_plane.py::_assert_non_secret` | `test_control_plane_rejects_secret_bearing_declarations` | **enforced.** Rejects secret-named fields, credentials in MCP URLs and credential query parameters before persistence. |
| 15 | Tamper-evident tenant audit | `synapse/audit/tenant_audit_chain.py` | `test_tenant_audit_chain_detects_tampering_and_isolates_tenants` | **partial.** SHA-256 hash chain, per-tenant streams, link verification. In-memory and unkeyed; not durable, not WORM, not externally anchored. |
| 16 | Model/weight governance | `synapse/learning/weight_space.py`, `synapse/development/central.py` | `tests/unit/test_security_invariants.py` | **enforced by policy.** Forbidden actions include disabling safety/Guardian, permission escalation, activation, gate changes, deployment and `git push`. No activation or promotion is performed. |
| 17 | Supply-chain inventory | `synapse/audit/sbom.py`, `synapse/audit/licenses.py` | `tests/unit/test_sbom.py`, `tests/unit/test_license_report.py` | **inventory.** CycloneDX SBOM and licence-gap report; no CVE scanning and no legal/compliance verdict. |
| 18 | Artifact/state integrity before use | `synapse/experience/dataset.py::DatasetSnapshotStore.load`, `synapse/restore.py`, `synapse/replication/bundle.py` | `tests/unit/test_dataset_snapshot.py`, `tests/unit/test_restore.py`, `tests/unit/test_replica_bundle.py` | **enforced for local artifacts.** Snapshot manifest hash/split/path verification + atomic writes; restore verifies SQLite integrity and path confinement; bundle rejects Windows/UNC/traversal paths and size tampering. Does not cover external databases or arbitrary network transports. |
| 19 | Unified allow-list gate for platform mutations | `synapse/api/invocation_service.py`, `synapse/api/*_actions.py`, `docs/architecture/invocation-service.md` | `tests/unit/test_development_teaching_gate.py`, `tests/unit/test_ha_integration_gate.py`, `tests/unit/test_checkpoint_actions.py`, `tests/unit/test_peer_sync.py`, `tests/api/test_task_feedback.py` | **enforced for migrated actions.** Development/teaching, settings mutations, HA mutations, integrations control-plane mutations, checkpoint restore, replication peer/sync mutations and task feedback (`task/feedback`, `memory:write`) execute only via manifests with capabilities/approval/idempotency/audit. Managed agent tasks and workspace/session/approval/log UI routes remain outside the gate (documented). |
| 20 | Agent task board coordination boundary | `synapse/taskboard/store.py`, `synapse/api/taskboard_actions.py`, `synapse/api/routes/taskboard.py` | `tests/unit/test_taskboard.py`, `tests/api/test_taskboard_api.py`, `docs/architecture/taskboard.md` | **enforced for board state.** Tenant/workspace/board scoping, one-time SHA-256 fencing lease tokens, explicit lifecycle/dependency checks, external_ref dedupe, append-only messages/events, secret-key/size rejection, gated mutations with `taskboard:*` capabilities. Board does not execute work or grant capabilities; shared API-key identity is not per-agent authentication. |
| 21 | ACA stage-0 cognitive shell boundary | `synapse/cognition/memory.py`, `synapse/cognition/projects.py`, `synapse/cognition/team.py`, `synapse/cognition/development.py`, `synapse/api/cognition_actions.py`, `synapse/api/routes/cognition.py` | `tests/unit/test_cognition.py`, `tests/api/test_cognition_api.py`, `docs/architecture/cognition.md` | **enforced for cognition state.** Tenant/workspace/user scoping; secret-pattern/key rejection and size caps; consolidation never trains or activates anything; team composer intersects real grants and grants none; HTTP evolution preflight never verifies owner approval (L3+ blocked, L4/L5 research-only); 11 `cognition/*` manifests with `cognition:read/write/manage`. Does not execute work, train/activate models, or update the promotion gate. |
| 22 | Learning-cycle provenance & participation boundary | `synapse/growth/learning_cycle.py`, `synapse/api/learning_cycle_actions.py`, `synapse/api/routes/growth.py` | `tests/unit/test_learning_cycle.py`, `tests/api/test_learning_cycle_api.py`, `docs/architecture/learning-cycle.md` | **enforced for learning ledger state.** Reads canonical `ExperienceStore`, deduplicates by training identity, rejected/privacy-blocked examples dominate and never enter curriculum, previews redact secret-like text; local practice is bounded, uses source acceptance criteria as an independent check where present, remains unverified unless criteria pass and is never auto-added to training; cycle returns `trained=false`/`changes_weights=false`/`activated=false`; sync/curriculum/practice/cycle go through 4 `growth/learning_*` manifests (`memory:write`, `llm:route`, `cognition:write`). `AutonomyLoop` schedules reflection by default outside pytest and bounded local practice only when opted in. Actual training/promotion remains in the existing gated pipeline; read routes create no ledger DB. |
| 23 | Own hybrid neural core candidate lifecycle | `synapse/neural_core/`, `synapse/api/neural_core_actions.py`, `synapse/api/routes/neural_core.py` | `tests/unit/test_neural_core_contracts.py`, `tests/unit/test_neural_core_training.py`, `tests/unit/test_neural_core_self_improvement.py`, `tests/api/test_neural_core_api.py`, `docs/architecture/neural-core.md` | **enforced for own-core training and candidate self-improvement.** From-scratch miniature hybrid core (byte tokenizer, causal attention, gated SSM recurrence, sparse MoE, LM/value/world-state objectives); trained only from verified interactions (rejected examples supervise value only with language loss masked; candidates/privacy/secret-like excluded); deterministic hash train/validation split; int8-quantized checkpoint storage with per-tensor scales and safe `weights_only` dequantized load with checkpoint SHA-256 verification; read-only own-weight summary/snapshot (`GET /weights`) never returns raw values; `neural_core/train` and `neural_core/self_improve` require `model:train`, risk 4, owner approval and idempotency. Self-improvement starts from the latest candidate's own weights (`resume_required=True`), creates a new immutable candidate with `base_version`/`weight_update`/validation before-after, leaves parent/base/active weights untouched, fails closed if the latest candidate is missing/corrupt, and never activates/promotes or edits base weights. |
| 24 | Long-horizon coding/computer plan coordinator | `synapse/horizon/store.py`, `synapse/horizon/planner.py`, `synapse/api/horizon_actions.py`, `synapse/api/routes/horizon.py` | `tests/unit/test_horizon.py`, `tests/api/test_horizon_api.py`, `docs/architecture/long-horizon.md` | **enforced for long-horizon coordination state.** Scoped `(tenant, workspace, user)` durable plans; allowed step descriptors only reference existing gated actions (`computer/inspect`, `browser/*`, `code/*`), risk/approval metadata never downgraded, params reject secrets/size; budgets/max attempts/retries/pause/resume/cancel/checkpoints; `next_step` is advisory only and never executes or approves; actual steps must run through the existing InvocationService manifests. Browser is the only real computer-use backend; no OS-level keyboard/mouse/screenshot backend exists. |

| 25 | Core self-development, declarative agents and controlled replication | `synapse/neural_core/agents.py`, `synapse/neural_core/replication.py`, `synapse/neural_core/development.py`, `synapse/api/core_development_actions.py`, `synapse/api/routes/neural_core.py` | `tests/unit/test_neural_core_agents.py`, `tests/unit/test_neural_core_self_development.py`, `tests/api/test_core_development_api.py`, `docs/architecture/core-self-development.md` | **enforced for stage-2 core self-development state.** Scoped declarative agent profiles (no process spawn, no capability grant) with hash/events/generation/provenance; gated `core_agent/create|manage|replicate` (`agent:lifecycle`, risk 2). `neural_core/replicate` (`replication:export`, risk 3, owner approval + idempotency) makes an exact SHA-256-verified copy of a candidate checkpoint into a new immutable version with `replication` provenance. `neural_core/self_develop` (`model:train`, risk 4, owner approval + idempotency) runs an explicit introspection → training/self-improvement → agent profile management → agent/candidate replication cycle; reports `weight_update`, validation before/after, `improvement_status`, `agent_profiles`, `parent_checkpoint_unchanged`. Parent/base weights unchanged, no activation/promotion, no hidden background loop, no autonomous process self-copy or deployment; all mutating routes pass through `InvocationService` and read-only routes create no DB. |

| 26 | Managed agent task gate | `synapse/api/agent_runs.py`, `synapse/api/agent_run_actions.py`, `synapse/api/gated_action.py`, `synapse/ui/web/static/dashboard.js` | `tests/api/test_managed_agent_task_gate.py`, `tests/test_dashboard.py`, `docs/architecture/managed-agent-task-gate.md` | **enforced for managed agent task mutations.** `POST /sessions/{id}/agent-tasks` and `POST /tasks/{id}/cancel` no longer start/stop `ManagedAgentRuns` directly: `_local_operator` transport check stays before `invoke_gated_action`, then owner-approved risk-4 `agent_task/submit` (`agent:invoke`, required idempotency) and risk-2 `agent_task/cancel` (`agent:lifecycle`) run through the single `InvocationService`. Handler resolves the manager from the service-bound runtime, revalidates `AgentTaskRequest`, extracts `submit_agent_task_record`/`cancel_agent_task_record`, returns a nested `record` (no queued/running status at top level) and the HTTP route flattens it with `invocation_receipt` for the dashboard. UI uses a stable `idempotency_key`, shows `approval_id`, and never self-approves. Read-only `GET /agent-executors` remains outside the gate. |

| 27 | Stage-3 hybrid core diagnostics boundary | `synapse/neural_core/config.py`, `model.py`, `growth.py`, `optim.py`, `objectives.py`, `hardware.py` | `tests/unit/test_neural_core_optim.py`, `tests/unit/test_neural_core_objectives.py`, `tests/unit/test_neural_core_stage3_architecture.py`, `tests/unit/test_neural_core_stage3_growth.py`, `docs/architecture/hybrid-core-approaches.md` | **enforced for experimental training diagnostics only.** Additive legacy-off architecture flags keep the default 107,073-param model, 75 state_dict keys and int8 checkpoint format unchanged; flag-on configs fail closed on architecture mismatch. MuonClip-style Newton-Schulz optimizer and QK-Clip are bounded CPU/GPU-agnostic prototypes, not reproductions of proprietary results. Bradley-Terry preference loss uses verifier-derived labels; GRPO group advantage, SAE/L1 probe, scaling-law fit and principle gate are diagnostics and never enter RL/policy-gradient loops or emit approvals. `hardware_report()` is read-only: it detects torch/CUDA/MPS/dtype support and a bounded recommended batch but never selects a backend, changes precision, offloads weights or starts training. All additive manifest fields (`optimizer`, `objectives`, `diagnostics`, `scaling_law_report`, `preference_metrics`, `sae_metrics`, `hardware`) preserve every prior key; owner approval, immutable candidate-only lifecycle, no activation/promotion and no base/Qwen weight edits remain. |

| 28 | Evolution Engine diagnostics boundary | `synapse/neural_core/evolution.py`, `synapse/api/routes/neural_core.py` | `tests/unit/test_neural_core_evolution.py`, `docs/architecture/evolution-engine.md` | **enforced for read-only architecture scoring.** `evolution_objective` computes a bounded heterogeneous-unit diagnostic `J(a,θ)` from immutable candidate manifests only; `compare_candidates` ranks and `architecture_search_report` summarizes flags/optimizers without writing, accepting, activating, promoting or mutating architecture. Regression and latency terms are explicit heuristics/proxies, not behavioral-regression proof or measured latency; no theorem of intelligence, no RL, no guaranteed optimum, no new deps. Trusted `InvocationService` core stays separate from experimental candidates; owner approval, versioning and rollback by immutable versions remain. |

## 6. Gaps and non-guarantees

These are known limits, not hidden assumptions:

1. **Dev mode is open.** If `SYNAPSE_API_KEY` is not set, API routes are
   unauthenticated. `run_full` restricts this to a direct loopback listener, but
   an operator who exposes that listener through a tunnel/proxy without a key is
   outside the guard.
2. **Local desktop bypass is broad.** When local desktop mode is active
   (`require_api_key=False`, loopback host), `LocalDesktopAccess` marks requests
   as local and `api_key_auth` skips them even if a key is configured.
3. **Authentication is not per-user.** A single shared API key gives no user
   identity, per-user revocation or fine-grained API authorization.
4. **REST query-parameter auth is not implemented.** `SECURITY.md` claims
   header + query param; only the WebSocket uses `?token=`.
5. **Public surfaces.** `/health`, the dashboard, static files, `/docs` and
   `/openapi.json` are not behind `api_key_auth`. Do not expose them directly to
   an untrusted network.
6. **Rate limiting is local and coarse.** It is per-process, keyed by client IP,
   resets on restart and does not cover health/metrics/event polling. It is not
   a substitute for an ingress limiter or WAF.
7. **Container isolation is best-effort.** Without a Docker daemon, a
   `CONTAINER` requirement becomes a subprocess. The policy result is still
   reported as `CONTAINER` to callers, so compliance views can overstate the
   actual runtime.
8. **Sandbox is not an OS sandbox.** The worker is a separate Python process
   with a clean environment and a temporary cwd, but the same OS user. A
   hostile skill can still read/write files the user can access and spawn
   processes; the socket patch is bypassable.
9. **Audit is not a durable ledger.** `TenantAuditChain` detects accidental or
   partial modification, but an attacker who can rewrite the in-memory chain can
   recompute hashes. There is no signing, persistence guarantee or external
   anchor.
10. **No vulnerability scanning or formal assurance.** The SBOM/licence report
    is an inventory. No CVE scan, penetration test, SAST/DAST gate or
    third-party audit was performed in this slice.
11. **Multi-tenant isolation is not fully assessed.** Tenant-scoped stores and
    audit chains exist, but this matrix does not prove isolation for every
    endpoint, cache or background job.
12. **Deployment controls are out of scope.** TLS, firewall, reverse proxy,
    Docker non-root, secret rotation and host hardening remain operator duties
    (`docs/admin/security-hardening.md`).

## 7. How to reproduce

```powershell
.\.venv\Scripts\python.exe -m pytest tests\unit\test_threat_model_controls.py -q
.\.venv\Scripts\python.exe -m pytest tests\unit\test_security_invariants.py tests\unit\test_p0_runtime_invariants.py -q
```

The first command is the fast, read-only check for the controls marked
**enforced** above. The others cover policy invariants and the P0 runtime path.

## 8. Out of scope

- Security of third-party LLM providers and their infrastructure.
- Host/OS compromise, physical access and social engineering.
- Formal verification, certification (ISO/SOC 2) and legal compliance.
- Live deployment configuration and network perimeter testing.

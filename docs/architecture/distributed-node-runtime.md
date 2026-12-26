# Synapse Distributed Node Runtime — architecture contract (P0.8 preparation)

This document specified the next phase in P0.8. In P1 the **first vertical
slice is implemented**: a Core HTTPS server, a separate Node daemon process,
mTLS enrollment, tenant-bound node registry, fenced dispatch and verified
receipts for one read-only action. Remote shell, arbitrary file write, device
control and a general distributed scheduler are still not implemented.

## Goal

Allow Synapse Core to dispatch a narrowly scoped, authorized action to a
registered remote Node and verify the outcome without trusting node-advertised
state.

## Existing components to reuse

| Need | Existing component | Reuse decision |
|---|---|---|
| Node identity / registration | `synapse/control_plane/node_registry.py` | extend with protocol version, tenant binding, credential id and trust state |
| Scheduling | `synapse/control_plane/tenant_scheduler.py`, `deterministic_scheduler.py`, `cluster_orchestration/cluster_scheduler.py` | extend the existing scheduler; do not create a second one |
| Tenant quotas | `synapse/control_plane/tenant_quota_registry.py` | authoritative source for tenant limits |
| State partition | `synapse/control_plane/tenant_state_partition.py` | tenant boundary for node-visible state |
| Runtime API | `synapse/runtime_api/deterministic_runtime_api.py` | transport-facing contract, must be authenticated |
| Invocation identity | `synapse/core/invocation.py` | `InvocationRequest`, `InvocationStatus`, idempotency, receipts |
| Execution evidence | `ExecutionReceipt`, `ExecutionObservation`, `ReconciliationDecision` in the same module | mandatory result contract |
| Capabilities | `synapse/security/capability_manager.py`, `synapse/core/binding.py` | server-side authorization only |
| Audit | `synapse/observability/logger.py` | correlate Core and Node events by invocation id |
| Leases | `synapse/core/invocation_store.py` | fencing identity for remote execution |

## Node identity and authentication

- `node_id`: stable opaque identifier.
- `tenant_binding`: one owning tenant; a node cannot serve tenants it is not registered for.
- `node_credential_ref`: reference in the existing encrypted `CredentialStore`; raw secrets never travel in node metadata.
- `protocol_version`: must match Core before any dispatch.
- Registration and revocation are operator actions (future manifests, gated by `InvocationService`).

Mutual authentication uses mTLS or an equivalent server-verified mechanism.
Node-advertised capabilities are **claims**, never grants.

## Node capabilities contract

- `advertised_capabilities`: supplied by the node, unverified.
- `authorized_capabilities`: computed by Core from registration, policy and the requesting principal.
- `resource_limits`: CPU, memory, wall-clock, output bytes.
- `expires_at`: short-lived capability grant; no indefinite delegation.
- `trust_state`: registered / suspended / revoked.

Execution uses the intersection of `authorized_capabilities` and the
requesting principal's capabilities. A node cannot widen this set through
metadata, task plans, prompts or tool responses.

## Task dispatch contract

- `invocation_id` (Core-owned, fencing identity).
- `task_id`.
- `executor_node_id` (chosen by Core scheduler).
- `delegated_capability_scope`.
- `deadline`.
- `idempotency_key`.
- `lease_token` (fencing; stale token cannot complete the task).
- `workspace_root` and allowed artifact paths.
- `trace_id` / audit correlation.

No remote shell, arbitrary file write or device control in the first slice.

## Result verification

- Node returns `ExecutionReceipt` + evidence, never a bare boolean.
- Core produces `ExecutionObservation` from verifiable evidence.
- `ReconciliationDecision` is `confirmed_success`, `confirmed_failure` or `needs_manual`.
- A heartbeat only proves availability; it never proves task completion.
- Unknown external outcome remains `interrupted` / `reconciliation_required`.

## Reliability

- Heartbeats track node availability only.
- Lease expiration revokes the executor token; late results cannot overwrite terminal state.
- Reconnect after loss requires revalidation; no automatic high-risk execution.
- No exactly-once guarantee for arbitrary remote actions.

## Threat model

- Malicious node lying about capabilities or results → Core-side intersection and evidence verification.
- Cross-tenant node reuse → tenant binding in scheduling and dispatch.
- Credential theft from node metadata → secret references only, short-lived delegated credentials.
- Replay of old results → invocation id + lease token + idempotency key.
- Resource exhaustion → resource limits in dispatch and node-side enforcement.
- Privilege escalation through metadata → metadata is untrusted input.

## Tenant-aware scheduling contract

The existing scheduler must consider tenant authorization, trust state,
availability, required capabilities, resource requirements, current load,
affinity, deadline, quotas and retry/reconciliation policy. A node that lacks
rights or technical capacity must not be selected.

## First vertical scenario (accepted next iteration)

`Synapse Core → authenticated Node → authorized read-only action → receipt →
observation → result`.

The first action will be a local read-only inspection with no external side
effects. Acceptance criteria: tenant-bound node registration, capability
intersection enforced server-side, fenced lease, verifiable receipt, audit
correlation, and a negative test that a node cannot return success without
evidence.

## Implemented first slice (P1)

- `python -m synapse.node.core init|enroll-token|serve` — Core-side HTTPS
  server. `CERT_OPTIONAL` TLS context: enrollment without client cert, all node
  endpoints require a client certificate whose DER SHA-256 matches the enrolled
  node fingerprint.
- `python -m synapse.node.daemon` — separate Node process; enrolls once with a
  single-use TTL token, stores its client certificate/key and receipt key
  locally, then heartbeats and polls over authenticated HTTPS.
- `node/system.inspect` is the only remote action. It returns Node runtime
  version, OS family, uptime, supported protocol and safe status. No env vars,
  paths, files, process command lines or secrets.
- `node_runtime.sqlite3` stores enrollment tokens, tenant-bound nodes, dispatch
  generations, leases/deadlines, receipts and reconciliation state. Invocation
  identity and terminal status still come from the existing `InvocationService`
  and `InvocationStore`.
- Core reuses `TenantScheduler` for deterministic ordering and selects nodes
  from its own trusted, tenant-bound registry. Capabilities are the
  intersection of principal, tenant policy, node grant and delegated scope.
- Core verifies receipt HMAC (key from the existing encrypted CredentialStore),
  node identity, invocation/action binding, fencing generation and required
  evidence before accepting a result.

## P1.1 hardening

- **Scoped delegation token**: every dispatch carries an HMAC token derived
  from the node receipt key. It binds invocation id, tenant, node, action,
  parameter fingerprint, capability scope, deadline, idempotency key and
  fencing generation. The Node verifies it before execution; any modified
  field invalidates the token.
- **Capacity-aware scheduling**: nodes advertise `max_concurrent`; the Core
  scheduler excludes nodes at capacity and prefers the least-loaded eligible
  node while retaining deterministic `TenantScheduler` ordering.
- **Connection loss**: if the invocation deadline fires while a dispatch is
  in flight, the Core marks the durable dispatch `interrupted` with
  `timeout_before_receipt`; the result is never reported as success.
- **Shutdown hygiene**: the existing CredentialStore closes its backends when
  the Core server stops.

## Not implemented

Remote shell, file write, remote program installation, device control, a
replacement distributed scheduler, arbitrary multi-node load balancing across
tenant boundaries, remote code execution from payloads, and automatic
high-risk execution after reconnect.

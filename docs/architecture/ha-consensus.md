# HA and consensus path

## Current implementation
- `synapse/ha/failover.py` provides `HaManager` with health checks, health-based routing, drain/activate, and majority quorum updates.
- `/api/v1/ha/*` exposes node inventory, routing, drain/activate and quorum operations.

## Failover
1. Nodes are registered with an endpoint and health path.
2. `HaManager.check_all()` probes each node.
3. After `failure_threshold` consecutive failures a node becomes `unhealthy`.
4. `route()` selects the healthy node with the lowest load; if none, returns 503.
5. `drain()` marks a node as draining so new traffic avoids it; `activate()` restores it.

## Zero-downtime updates
Use `rolling_update(node_id, wait_seconds=...)`: drain -> wait for in-flight work -> activate. Traffic is routed away during the drain window.

## Multi-node consensus path (documented target)
The current quorum update is a lightweight majority gate. For production, replace it with a Raft-style log:
1. Leader election by majority heartbeat.
2. Append state changes to a replicated log.
3. Commit only after majority acknowledgment.
4. Apply committed entries to the state machine.
5. Read through the leader or a consistent follower.

The existing `ClusterManager` (`synapse/control_plane/cluster_manager.py`) provides node registration, heartbeats and deterministic state hashes that can feed this consensus layer.

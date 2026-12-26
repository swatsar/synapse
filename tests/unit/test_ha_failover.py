"""HA helper and HTTP endpoint regressions."""

from __future__ import annotations

import pytest

import synapse.ha.failover as failover

pytestmark = pytest.mark.unit


def test_get_ha_manager_registers_local_node_from_environment(monkeypatch):
    monkeypatch.setattr(failover, "_HA", None)
    monkeypatch.setenv("SYNAPSE_NODE_ID", "node-test-1")
    monkeypatch.delenv("SYNAPSE_PUBLIC_URL", raising=False)
    manager = failover.get_ha_manager()
    nodes = manager.nodes()
    assert len(nodes) == 1
    assert nodes[0]["node_id"] == "node-test-1"
    assert nodes[0]["endpoint"] is None


@pytest.mark.asyncio
async def test_ha_routing_drain_activate_and_quorum():
    manager = failover.HaManager(failure_threshold=2)
    first = failover.HaNode(node_id="a", load=2)
    second = failover.HaNode(node_id="b", load=1)
    manager.register(first)
    manager.register(second)

    await manager.check_all()
    routed = await manager.route()
    assert routed is not None and routed.node_id == "b"

    assert manager.drain("b") is True
    routed = await manager.route()
    assert routed is not None and routed.node_id == "a"

    assert manager.activate("b") is True
    routed = await manager.route()
    assert routed is not None and routed.node_id == "b"

    assert manager.drain("missing") is False
    assert manager.activate("missing") is False
    quorum = await manager.quorum_update("mode", "active")
    assert quorum["status"] == "committed"
    assert quorum["key"] == "mode"


@pytest.mark.asyncio
async def test_ha_quorum_rejects_when_healthy_majority_missing(monkeypatch):
    manager = failover.HaManager()
    healthy = failover.HaNode(node_id="ok")
    bad = failover.HaNode(node_id="bad")
    manager.register(healthy)
    manager.register(bad)

    async def check(node):
        return node.node_id == "ok"

    monkeypatch.setattr(manager, "check_node", check)
    result = await manager.quorum_update("mode", "x")
    assert result["status"] == "rejected"
    assert result["acknowledged"] == 1
    assert result["quorum"] == 2


def test_ha_http_endpoints_smoke(monkeypatch):
    monkeypatch.setattr(failover, "_HA", None)
    monkeypatch.setenv("SYNAPSE_NODE_ID", "node-smoke")
    monkeypatch.delenv("SYNAPSE_PUBLIC_URL", raising=False)
    from fastapi.testclient import TestClient

    from synapse.api.app import app

    client = TestClient(app)
    nodes = client.get("/api/v1/ha/nodes")
    assert nodes.status_code == 200, nodes.text
    assert nodes.json()["nodes"][0]["node_id"] == "node-smoke"
    status = client.get("/api/v1/ha/status")
    assert status.status_code == 200, status.text
    assert status.json()["nodes"][0]["node_id"] == "node-smoke"

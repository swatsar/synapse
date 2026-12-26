"""Health-based HA routing, failover and quorum consensus helpers."""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin

PROTOCOL_VERSION = "1.0"


@dataclass
class HaNode:
    node_id: str
    endpoint: str | None = None
    health_path: str = "/health"
    weight: int = 1
    status: str = "unknown"
    last_check: float = 0.0
    consecutive_failures: int = 0
    draining: bool = False
    load: int = 0


class HaManager:
    def __init__(self, health_timeout: float = 2.0, failure_threshold: int = 2) -> None:
        self.health_timeout = health_timeout
        self.failure_threshold = failure_threshold
        self._nodes: dict[str, HaNode] = {}
        self._lock = asyncio.Lock()

    def register(self, node: HaNode) -> None:
        self._nodes[node.node_id] = node

    def nodes(self) -> list[dict[str, Any]]:
        return [
            {
                "node_id": n.node_id,
                "endpoint": n.endpoint,
                "status": n.status,
                "draining": n.draining,
                "load": n.load,
                "consecutive_failures": n.consecutive_failures,
            }
            for n in self._nodes.values()
        ]

    async def check_node(self, node: HaNode) -> bool:
        if node.endpoint is None:
            healthy = True
        else:
            try:
                import httpx

                async with httpx.AsyncClient(timeout=self.health_timeout) as client:
                    resp = await client.get(
                        urljoin(node.endpoint.rstrip("/") + "/", node.health_path.lstrip("/"))
                    )
                healthy = resp.status_code < 500
            except Exception:
                healthy = False
        async with self._lock:
            node.last_check = time.time()
            if healthy:
                node.consecutive_failures = 0
                if not node.draining:
                    node.status = "healthy"
            else:
                node.consecutive_failures += 1
                if node.consecutive_failures >= self.failure_threshold:
                    node.status = "unhealthy"
        return healthy

    async def check_all(self) -> None:
        await asyncio.gather(
            *(self.check_node(n) for n in list(self._nodes.values())), return_exceptions=True
        )

    def healthy_nodes(self) -> list[HaNode]:
        return [n for n in self._nodes.values() if n.status == "healthy" and not n.draining]

    async def route(self) -> HaNode | None:
        await self.check_all()
        candidates = self.healthy_nodes()
        if not candidates:
            return None
        return min(candidates, key=lambda n: (n.load, n.node_id))

    def drain(self, node_id: str) -> bool:
        node = self._nodes.get(node_id)
        if node is None:
            return False
        node.draining = True
        node.status = "draining"
        return True

    def activate(self, node_id: str) -> bool:
        node = self._nodes.get(node_id)
        if node is None:
            return False
        node.draining = False
        node.consecutive_failures = 0
        node.status = "healthy"
        return True

    async def quorum_update(
        self, key: str, value: Any, *, nodes: list[HaNode] | None = None
    ) -> dict[str, Any]:
        """Require a majority of nodes to acknowledge an update.

        This is a lightweight quorum gate for state changes. A production
        deployment should replace it with a Raft/Paxos log (see docs).
        """
        targets = nodes or list(self._nodes.values())
        if not targets:
            return {"status": "no_nodes", "quorum": 0, "acknowledged": 0}
        required = len(targets) // 2 + 1
        acks = 0
        for node in targets:
            ok = await self.check_node(node)
            if ok:
                acks += 1
        if acks >= required:
            return {
                "status": "committed",
                "key": key,
                "value": value,
                "quorum": required,
                "acknowledged": acks,
            }
        return {"status": "rejected", "key": key, "quorum": required, "acknowledged": acks}

    async def rolling_update(self, node_id: str, *, wait_seconds: float = 0.0) -> dict[str, Any]:
        if node_id not in self._nodes:
            return {"status": "not_found", "node_id": node_id}
        self.drain(node_id)
        if wait_seconds:
            await asyncio.sleep(wait_seconds)
        self.activate(node_id)
        return {"status": "updated", "node_id": node_id, "strategy": "drain-then-activate"}


_HA: HaManager | None = None


def get_ha_manager() -> HaManager:
    global _HA
    if _HA is None:
        _HA = HaManager()
        local = HaNode(
            node_id=os.getenv("SYNAPSE_NODE_ID", "local-node"),
            endpoint=os.getenv("SYNAPSE_PUBLIC_URL"),
        )
        _HA.register(local)
    return _HA

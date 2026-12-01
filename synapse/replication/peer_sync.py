"""Lightweight live peer synchronization and conflict resolution.

This is a first, local-transport implementation: peers are registered by URL and
bundles/metadata are exchanged through the same process or an HTTP peer. It
does not claim multi-region durability; it provides the protocol surface and
deterministic conflict resolution that the portable bundle path lacked.
"""

from __future__ import annotations

import json as _json
import os
import time
from pathlib import Path
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = "1.0"


@dataclass
class Peer:
    peer_id: str
    base_url: str
    last_seen: float = field(default_factory=time.time)
    version: int = 0


class PeerSyncManager:
    def __init__(self, storage_path: str | Path | None = None) -> None:
        self.storage_path = Path(storage_path or os.getenv("SYNAPSE_PEER_SYNC_PATH", str(Path.cwd() / ".synapse" / "peer_sync.json")))
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        self._peers: dict[str, Peer] = {}
        self._state: dict[str, dict[str, Any]] = {}
        self._conflicts: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if self.storage_path.is_file():
            try:
                data = _json.loads(self.storage_path.read_text(encoding="utf-8"))
                self._peers = {p["peer_id"]: Peer(**p) for p in data.get("peers", [])}
                self._state = data.get("state", {})
                self._conflicts = data.get("conflicts", [])
            except Exception:
                pass

    def _save(self) -> None:
        try:
            self.storage_path.parent.mkdir(parents=True, exist_ok=True)
            self.storage_path.write_text(_json.dumps({
                "peers": [{"peer_id": p.peer_id, "base_url": p.base_url, "last_seen": p.last_seen, "version": p.version} for p in self._peers.values()],
                "state": self._state,
                "conflicts": self._conflicts,
            }, indent=2), encoding="utf-8")
        except Exception:
            pass

    def register_peer(self, peer_id: str, base_url: str) -> Peer:
        peer = Peer(peer_id=peer_id, base_url=base_url.rstrip("/"))
        self._peers[peer_id] = peer
        self._save()
        return peer

    def peers(self) -> list[dict[str, Any]]:
        return [
            {"peer_id": p.peer_id, "base_url": p.base_url, "last_seen": p.last_seen, "version": p.version}
            for p in self._peers.values()
        ]

    def apply_remote(self, key: str, value: Any, version: int, peer_id: str) -> dict[str, Any]:
        current = self._state.get(key)
        if current is None or version > current["version"]:
            self._state[key] = {"value": value, "version": version, "source": peer_id, "updated_at": time.time()}
            if peer_id in self._peers:
                self._peers[peer_id].version = max(self._peers[peer_id].version, version)
                self._peers[peer_id].last_seen = time.time()
            self._save()
            return {"status": "applied", "key": key, "version": version}
        if version == current["version"] and value == current["value"]:
            return {"status": "duplicate", "key": key, "version": version}
        self._conflicts.append({
            "key": key, "local_version": current["version"], "remote_version": version,
            "peer_id": peer_id, "detected_at": time.time(),
        })
        return {"status": "conflict", "key": key, "local_version": current["version"], "remote_version": version}

    def resolve_conflict(self, key: str, chosen_version: int, value: Any | None = None) -> dict[str, Any]:
        if value is None and key in self._state:
            value = self._state[key]["value"]
        self._state[key] = {"value": value, "version": chosen_version, "source": "resolved", "updated_at": time.time()}
        self._conflicts = [c for c in self._conflicts if c["key"] != key]
        self._save()
        return {"status": "resolved", "key": key, "version": chosen_version}

    def push_state(self, key: str, value: Any, version: int) -> list[dict[str, Any]]:
        results = []
        for peer in list(self._peers.values()):
            try:
                import httpx
                resp = httpx.post(
                    f"{peer.base_url}/api/v1/replication/sync/apply",
                    json={"key": key, "value": value, "version": version, "peer_id": "local"},
                    timeout=5.0,
                )
                results.append({"peer_id": peer.peer_id, "status_code": resp.status_code, "body": resp.json() if resp.headers.get("content-type","").startswith("application/json") else resp.text})
            except Exception as exc:
                results.append({"peer_id": peer.peer_id, "error": str(exc)})
        return results
        return {k: {"version": v["version"], "source": v["source"]} for k, v in self._state.items()}

    def conflicts(self) -> list[dict[str, Any]]:
        return list(self._conflicts)


_PEER_SYNC: PeerSyncManager | None = None


def get_peer_sync_manager() -> PeerSyncManager:
    global _PEER_SYNC
    if _PEER_SYNC is None:
        _PEER_SYNC = PeerSyncManager()
    return _PEER_SYNC

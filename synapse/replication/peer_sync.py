"""Lightweight live peer synchronization and conflict resolution.

This is a first, local-transport implementation: peers are registered by URL and
bundles/metadata are exchanged through the same process or an HTTP peer. It
does not claim multi-region durability or authenticated peer identity; it
provides the protocol surface, atomic persistence and deterministic conflict
resolution that the portable bundle path lacked.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json as _json
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

PROTOCOL_VERSION = "1.0"
_PEER_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_MAX_CONFLICTS = 1000
_MAX_KEY_LENGTH = 256
_LOCAL_HOSTS = {"localhost", "localhost.localdomain"}


class PeerSyncError(RuntimeError):
    """Raised when peer synchronization state or configuration is unsafe."""


@dataclass
class Peer:
    peer_id: str
    base_url: str
    last_seen: float = field(default_factory=time.time)
    version: int = 0


def _loopback_allowed() -> bool:
    return os.getenv("SYNAPSE_PEER_ALLOW_LOOPBACK", "").strip().lower() in {"1", "true", "yes"}


def validate_peer_url(raw: str) -> str:
    """Validate a peer base URL and reject local/private SSRF targets by default."""
    if not isinstance(raw, str) or not raw.strip():
        raise PeerSyncError("peer base_url is required")
    parsed = urlparse(raw.strip())
    if parsed.username or parsed.password:
        raise PeerSyncError("peer base_url must not contain credentials")
    if parsed.query or parsed.fragment:
        raise PeerSyncError("peer base_url must not contain query or fragment")
    if parsed.path not in {"", "/"}:
        raise PeerSyncError("peer base_url must be an origin without a path")
    try:
        port = parsed.port
    except ValueError as exc:
        raise PeerSyncError("peer base_url has an invalid port") from exc
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise PeerSyncError("peer base_url host is required")
    allow_local = _loopback_allowed()
    if parsed.scheme == "https":
        pass
    elif parsed.scheme == "http":
        if not (allow_local and host in _LOCAL_HOSTS | {"127.0.0.1", "::1"}):
            raise PeerSyncError("peer base_url must use https")
    else:
        raise PeerSyncError("peer base_url must use http(s)")
    if host in _LOCAL_HOSTS or host.endswith((".local", ".internal")):
        if not allow_local:
            raise PeerSyncError("loopback/private peer host is not allowed")
    else:
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if (
            address is not None
            and not allow_local
            and (
                address.is_private
                or address.is_loopback
                or address.is_link_local
                or address.is_reserved
                or address.is_multicast
                or address.is_unspecified
            )
        ):
            raise PeerSyncError("loopback/private peer address is not allowed")
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        netloc = f"{netloc}:{port}"
    return f"{parsed.scheme}://{netloc}"


def _value_digest(value: Any) -> str:
    raw = _json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class PeerSyncManager:
    def __init__(self, storage_path: str | Path | None = None) -> None:
        self.storage_path = (
            Path(
                storage_path
                or os.getenv(
                    "SYNAPSE_PEER_SYNC_PATH",
                    str(Path.cwd() / ".synapse" / "peer_sync.json"),
                )
            )
            .expanduser()
            .resolve()
        )
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._peers: dict[str, Peer] = {}
        self._state: dict[str, dict[str, Any]] = {}
        self._conflicts: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self.storage_path.is_file():
            return
        try:
            data = _json.loads(self.storage_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("peer state file must contain an object")
            self._peers = {p["peer_id"]: Peer(**p) for p in data.get("peers", [])}
            self._state = dict(data.get("state", {}))
            self._conflicts = list(data.get("conflicts", []))
        except Exception as exc:
            raise PeerSyncError(f"corrupt peer sync state: {self.storage_path}") from exc

    def _write_state_locked(self) -> None:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "peers": [
                {
                    "peer_id": p.peer_id,
                    "base_url": p.base_url,
                    "last_seen": p.last_seen,
                    "version": p.version,
                }
                for p in self._peers.values()
            ],
            "state": self._state,
            "conflicts": self._conflicts,
        }
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self.storage_path.stem}-",
            suffix=".tmp",
            dir=self.storage_path.parent,
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                _json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self.storage_path)
        except Exception as exc:
            try:
                os.unlink(temp_name)
            except OSError:
                pass
            raise PeerSyncError("could not persist peer sync state") from exc

    def _save(self) -> None:
        with self._lock:
            self._write_state_locked()

    def register_peer(self, peer_id: str, base_url: str) -> Peer:
        if not isinstance(peer_id, str) or not _PEER_ID_RE.fullmatch(peer_id):
            raise PeerSyncError("invalid peer_id")
        normalized_url = validate_peer_url(base_url)
        with self._lock:
            peer = Peer(peer_id=peer_id, base_url=normalized_url)
            previous = self._peers.get(peer_id)
            self._peers[peer_id] = peer
            try:
                self._write_state_locked()
            except Exception:
                if previous is None:
                    self._peers.pop(peer_id, None)
                else:
                    self._peers[peer_id] = previous
                raise
            return peer

    def peers(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "peer_id": p.peer_id,
                    "base_url": p.base_url,
                    "last_seen": p.last_seen,
                    "version": p.version,
                }
                for p in self._peers.values()
            ]

    def _conflict_matches(
        self, key: str, peer_id: str, version: int, digest: str
    ) -> dict[str, Any] | None:
        for conflict in self._conflicts:
            if (
                conflict.get("key") == key
                and conflict.get("peer_id") == peer_id
                and conflict.get("remote_version") == version
                and conflict.get("remote_digest") == digest
            ):
                return conflict
        return None

    def apply_remote(self, key: str, value: Any, version: int, peer_id: str) -> dict[str, Any]:
        if not isinstance(key, str) or not key.strip() or len(key) > _MAX_KEY_LENGTH:
            raise PeerSyncError("invalid sync key")
        if not isinstance(version, int) or isinstance(version, bool) or version < 0:
            raise PeerSyncError("version must be a non-negative integer")
        digest = _value_digest(value)
        with self._lock:
            current = self._state.get(key)
            if current is None or version > current["version"]:
                previous_state = dict(current) if current is not None else None
                previous_peer = (
                    {
                        "version": self._peers[peer_id].version,
                        "last_seen": self._peers[peer_id].last_seen,
                    }
                    if peer_id in self._peers
                    else None
                )
                self._state[key] = {
                    "value": value,
                    "version": version,
                    "digest": digest,
                    "source": peer_id,
                    "updated_at": time.time(),
                }
                if peer_id in self._peers:
                    self._peers[peer_id].version = max(self._peers[peer_id].version, version)
                    self._peers[peer_id].last_seen = time.time()
                try:
                    self._write_state_locked()
                except Exception:
                    if previous_state is None:
                        self._state.pop(key, None)
                    else:
                        self._state[key] = previous_state
                    if previous_peer is not None:
                        self._peers[peer_id].version = previous_peer["version"]
                        self._peers[peer_id].last_seen = previous_peer["last_seen"]
                    elif peer_id in self._peers:
                        self._peers.pop(peer_id, None)
                    raise
                return {"status": "applied", "key": key, "version": version}
            if version == current["version"] and value == current["value"]:
                return {"status": "duplicate", "key": key, "version": version}
            existing = self._conflict_matches(key, peer_id, version, digest)
            if existing is None:
                existing = {
                    "key": key,
                    "local_version": current["version"],
                    "remote_version": version,
                    "peer_id": peer_id,
                    "remote_digest": digest,
                    "detected_at": time.time(),
                }
                previous_conflicts = list(self._conflicts)
                self._conflicts.append(existing)
                if len(self._conflicts) > _MAX_CONFLICTS:
                    self._conflicts = self._conflicts[-_MAX_CONFLICTS:]
                try:
                    self._write_state_locked()
                except Exception:
                    self._conflicts = previous_conflicts
                    raise
            return {
                "status": "conflict",
                "key": key,
                "local_version": current["version"],
                "remote_version": version,
            }

    def resolve_conflict(
        self, key: str, chosen_version: int, value: Any | None = None
    ) -> dict[str, Any]:
        if not isinstance(key, str) or not key.strip():
            raise PeerSyncError("invalid sync key")
        if (
            not isinstance(chosen_version, int)
            or isinstance(chosen_version, bool)
            or chosen_version < 0
        ):
            raise PeerSyncError("chosen_version must be a non-negative integer")
        with self._lock:
            conflict = next((c for c in self._conflicts if c.get("key") == key), None)
            if conflict is None:
                return {"status": "not_found", "key": key}
            current = self._state.get(key)
            current_version = int(current["version"]) if current is not None else -1
            if chosen_version < current_version:
                return {"status": "rejected", "key": key, "reason": "version_regression"}
            if value is None and current is not None:
                value = current["value"]
            previous_state = dict(current) if current is not None else None
            previous_conflicts = list(self._conflicts)
            self._state[key] = {
                "value": value,
                "version": chosen_version,
                "digest": _value_digest(value),
                "source": "resolved",
                "updated_at": time.time(),
            }
            self._conflicts = [c for c in self._conflicts if c.get("key") != key]
            try:
                self._write_state_locked()
            except Exception:
                if previous_state is None:
                    self._state.pop(key, None)
                else:
                    self._state[key] = previous_state
                self._conflicts = previous_conflicts
                raise
            return {"status": "resolved", "key": key, "version": chosen_version}

    def push_state(self, key: str, value: Any, version: int) -> list[dict[str, Any]]:
        results = []
        with self._lock:
            peers = list(self._peers.values())
        for peer in peers:
            try:
                target = validate_peer_url(peer.base_url)
                import httpx

                with httpx.Client(timeout=5.0, follow_redirects=False, trust_env=False) as client:
                    resp = client.post(
                        f"{target}/api/v1/replication/sync/apply",
                        json={
                            "key": key,
                            "value": value,
                            "version": version,
                            "peer_id": "local",
                        },
                    )
                content_type = resp.headers.get("content-type", "")
                body = (
                    resp.json() if content_type.startswith("application/json") else resp.text[:2000]
                )
                results.append(
                    {
                        "peer_id": peer.peer_id,
                        "status_code": resp.status_code,
                        "body": body,
                    }
                )
            except Exception as exc:
                results.append({"peer_id": peer.peer_id, "error": str(exc)})
        return results

    def conflicts(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._conflicts]


_PEER_SYNC: PeerSyncManager | None = None
_PEER_SYNC_LOCK = threading.Lock()


def get_peer_sync_manager() -> PeerSyncManager:
    global _PEER_SYNC
    if _PEER_SYNC is None:
        with _PEER_SYNC_LOCK:
            if _PEER_SYNC is None:
                _PEER_SYNC = PeerSyncManager()
    return _PEER_SYNC


__all__ = [
    "PROTOCOL_VERSION",
    "Peer",
    "PeerSyncError",
    "PeerSyncManager",
    "get_peer_sync_manager",
    "validate_peer_url",
]

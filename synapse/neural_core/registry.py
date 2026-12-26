"""Durable, versioned candidate registry for the experimental own core.

Every grown candidate is an isolated directory under
``.synapse/neural_core/versions/<version_id>/`` with ``checkpoint.pt`` and
``manifest.json``; ``versions.json`` is an atomically replaced index. Nothing
here activates or serves a candidate: there is deliberately no active pointer.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROTOCOL_VERSION = "1.0"
_VERSION_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class CoreRegistry:
    """Workspace-local candidate version index and manifest reader."""

    def __init__(self, workspace_root: str | Path) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.root = self.workspace_root / ".synapse" / "neural_core"
        self.versions_dir = self.root / "versions"
        self.index_path = self.root / "versions.json"
        self._lock = threading.RLock()

    def _atomic_write_json(self, path: Path, payload: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            temp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
                encoding="utf-8",
            )
            os.replace(temp, path)
        finally:
            if temp.exists():
                try:
                    temp.unlink()
                except OSError:
                    pass

    def _validate_version_id(self, version_id: str) -> str:
        if not isinstance(version_id, str) or not _VERSION_RE.fullmatch(version_id):
            raise ValueError("invalid core version id")
        candidate = (self.versions_dir / version_id).resolve()
        root = self.versions_dir.resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise ValueError("core version path escapes registry") from exc
        return version_id

    def list_versions(self) -> list[dict[str, Any]]:
        with self._lock:
            if not self.index_path.exists():
                return []
            try:
                data = json.loads(self.index_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return []
            raw = data.get("versions") if isinstance(data, dict) else None
            if not isinstance(raw, list):
                return []
            versions = [dict(item) for item in raw if isinstance(item, dict)]
        versions.sort(
            key=lambda item: (
                str(item.get("created_at") or ""),
                str(item.get("version_id") or ""),
            ),
            reverse=True,
        )
        return versions

    def latest_version(self) -> dict[str, Any] | None:
        versions = self.list_versions()
        return versions[0] if versions else None

    def version_dir(self, version_id: str) -> Path:
        return self.versions_dir / self._validate_version_id(version_id)

    def checkpoint_path(self, version_id: str) -> Path:
        return self.version_dir(version_id) / "checkpoint.pt"

    def manifest_path(self, version_id: str) -> Path:
        return self.version_dir(version_id) / "manifest.json"

    def get_manifest(self, version_id: str) -> dict[str, Any] | None:
        try:
            path = self.manifest_path(version_id)
        except ValueError:
            return None
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def record_version(self, manifest: dict[str, Any]) -> dict[str, Any]:
        version_id = self._validate_version_id(str(manifest.get("version_id") or ""))
        entry = {
            "version_id": version_id,
            "created_at": str(manifest.get("created_at") or _now_iso()),
            "base_version": manifest.get("base_version"),
            "status": str(manifest.get("status") or "candidate"),
            "activated": False,
            "promoted": False,
            "checkpoint_sha256": manifest.get("checkpoint_sha256"),
            "parameter_count": manifest.get("parameter_count"),
        }
        with self._lock:
            existing = self.list_versions()
            if any(item.get("version_id") == version_id for item in existing):
                raise ValueError(f"core version already registered: {version_id}")
            payload = {
                "protocol_version": PROTOCOL_VERSION,
                "activated_pointer": None,
                "versions": [entry, *existing],
            }
            self._atomic_write_json(self.index_path, payload)
        return manifest

    def status(self) -> dict[str, Any]:
        versions = self.list_versions()
        latest = self.get_manifest(str(versions[0]["version_id"])) if versions else None
        return {
            "root": str(self.root),
            "versions_count": len(versions),
            "latest_version": versions[0]["version_id"] if versions else None,
            "latest_candidate": latest,
            "versions": versions,
            "activation_pointer": None,
            "activated": False,
            "promoted": False,
            "note": ("candidates only; this registry never activates or serves a core"),
            "protocol_version": PROTOCOL_VERSION,
        }


__all__ = ["CoreRegistry", "PROTOCOL_VERSION"]

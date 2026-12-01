"""Durable stable-model pointer with real health-checked activation and rollback."""
from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synapse.models.model_merge import reload_and_check

PROTOCOL_VERSION: str = "1.0"
FALLBACK_ID: str = "adopted-upstream-fallback"


class RuntimeActivationError(RuntimeError):
    """Activation or rollback could not be verified."""


class StableRuntimeManager:
    """Atomic pointer over verified checkpoints; never a second ModelRegistry."""

    def __init__(self, workspace_root: str | Path | None = None):
        root = Path(workspace_root or os.getenv("SYNAPSE_WORKSPACE_ROOT", Path.cwd())).expanduser().resolve()
        self.root = root / ".synapse" / "models"
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "stable_runtime.json"

    def _read(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"active": None, "history": [], "protocol_version": PROTOCOL_VERSION}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"active": None, "history": [], "protocol_version": PROTOCOL_VERSION}

    def _write(self, payload: dict[str, Any]) -> None:
        payload["protocol_version"] = PROTOCOL_VERSION
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def active(self) -> dict[str, Any] | None:
        return self._read().get("active")

    def activate(
        self,
        *,
        model_id: str,
        path: str | Path,
        revision: str,
        artifact_hash: str,
        authorized: bool,
    ) -> dict[str, Any]:
        if not authorized:
            raise RuntimeActivationError("stable activation requires explicit authorization")
        target = Path(path).expanduser().resolve()
        if not (target / "config.json").is_file():
            raise RuntimeActivationError("candidate checkpoint is incomplete")
        health = reload_and_check(target)
        if not health["success"]:
            raise RuntimeActivationError(f"health check failed: {health.get('error')}")
        current = self._read()
        previous = current.get("active")
        record = {
            "model_id": model_id,
            "path": str(target),
            "revision": revision,
            "artifact_hash": artifact_hash,
            "health": health,
            "activated_at": datetime.now(UTC).isoformat(),
            "deployment_id": f"deploy_{uuid.uuid4().hex}",
        }
        history = list(current.get("history") or [])
        history.append(record)
        if previous:
            record["previous"] = previous
        self._write({"active": record, "history": history})
        return record

    def rollback(self) -> dict[str, Any]:
        current = self._read()
        active = current.get("active")
        previous = (active or {}).get("previous")
        if not previous:
            raise RuntimeActivationError("no verified previous configuration")
        target = Path(previous["path"])
        health = reload_and_check(target)
        if not health["success"]:
            raise RuntimeActivationError("previous checkpoint failed reload; no rollback performed")
        restored = dict(previous)
        restored["health"] = health
        restored["rolled_back_at"] = datetime.now(UTC).isoformat()
        history = list(current.get("history") or [])
        history.append({"event": "rollback", "restored": restored["model_id"]})
        self._write({"active": restored, "history": history})
        return restored


__all__ = ["FALLBACK_ID", "PROTOCOL_VERSION", "RuntimeActivationError", "StableRuntimeManager"]

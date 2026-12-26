"""Allow-listed actions executable by a Synapse Node."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import time
from typing import Any

PROTOCOL_VERSION = "1.0"
NODE_ACTIONS: dict[str, tuple[str, ...]] = {
    "node/system.inspect": ("node:inspect",),
}
_STARTED = time.monotonic()


def execute(action_key: str, params: dict[str, Any]) -> dict[str, Any]:
    """Execute one registered action; never evaluate payload code."""
    if action_key not in NODE_ACTIONS:
        return {"status": "unsupported", "error": f"unknown action: {action_key}"}
    if action_key == "node/system.inspect":
        result = {
            "node_runtime_version": PROTOCOL_VERSION,
            "os_family": platform.system().lower(),
            "uptime_seconds": round(time.monotonic() - _STARTED, 3),
            "supported_protocol_version": PROTOCOL_VERSION,
            "runtime_status": "available",
            "protocol_version": PROTOCOL_VERSION,
        }
        digest = hashlib.sha256(
            json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return {
            "status": "success",
            "result": result,
            "evidence": {
                "result_digest": digest,
                "action_key": action_key,
                "executed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "result_source": "node_local_inspection",
                "environment_exposed": False,
                "filesystem_read": False,
            },
        }
    return {"status": "unsupported", "error": "action is not implemented"}

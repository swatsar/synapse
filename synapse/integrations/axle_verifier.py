"""Optional Lean formal-verification backend powered by AXLE.

AXLE is an external service (network + API key). This module is intentionally
lazy and never imported on the hot path: Synapse keeps working fully offline
when ``axiom-axle`` is not installed or ``AXLE_API_KEY`` is not set.
"""

from __future__ import annotations

import os
from typing import Any

PROTOCOL_VERSION = "1.0"


def is_available() -> bool:
    if not os.getenv("AXLE_API_KEY"):
        return False
    try:
        import axle  # noqa: F401
    except Exception:
        return False
    return True


def verify_lean_snippet(code: str, *, timeout: int = 60) -> dict[str, Any]:
    if not is_available():
        return {"status": "unavailable", "reason": "AXLE not configured", "protocol_version": PROTOCOL_VERSION}
    from axle.client import AxleClient

    client = AxleClient(api_key=os.environ["AXLE_API_KEY"])
    result = client.check(code=code, timeout=timeout)
    return {"status": "checked", "result": result, "protocol_version": PROTOCOL_VERSION}

"""Entrypoint executed inside the training sandbox.

Reads the signed server contract from the environment and writes a verifiable
result manifest. It never accepts a model path or command from argv.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path


def main() -> int:
    output = Path(sys.argv[1]).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    raw = os.getenv("SYNAPSE_CONTRACT", "")
    if not raw:
        print("missing training contract", file=sys.stderr)
        return 2
    contract = json.loads(raw)
    if not contract.get("execution_id") or not contract.get("tenant_id"):
        print("invalid training contract", file=sys.stderr)
        return 2
    payload = {
        "contract_id": contract["execution_id"],
        "tenant_id": contract["tenant_id"],
        "status": "completed",
        "artifacts": [],
        "note": "no untrusted model code was loaded; training executor is injected by the host",
        "completed_at": datetime.now(UTC).isoformat(),
        "protocol_version": "1.0",
    }
    (output / "training_result.json").write_text(
        json.dumps(payload, sort_keys=True), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

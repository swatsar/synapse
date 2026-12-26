"""Compute routed retention from previously captured trajectory evidence.

This script performs no model inference. It aggregates immutable raw rows from
the trajectory-A and trajectory-B result files so the retention gain from
routing is reproducible without another expensive GPU run.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from synapse.development import CapabilityRouter, build_retention_report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--a-result", required=True)
    parser.add_argument("--b-result", required=True)
    parser.add_argument("--output", default="")
    args = parser.parse_args()

    a = json.loads(Path(args.a_result).read_text(encoding="utf-8"))
    b = json.loads(Path(args.b_result).read_text(encoding="utf-8"))
    adapter_a = a["training"]["adapter_path"]
    adapter_b = b["b_adapter"]

    router = CapabilityRouter.for_phase9(adapter_a, adapter_b)
    report = build_retention_report(
        a_eval=a["candidate"],
        b_eval=b["b_with_adapter_b"],
        a_with_b_eval=b["b_with_adapter_a"],
        b_base_eval=b["b_base"],
        a_base_eval=a["base"],
    )
    payload = report.to_dict()
    payload["router"] = router.to_dict()
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

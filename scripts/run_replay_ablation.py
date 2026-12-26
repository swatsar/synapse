"""Run the replay-vs-modular continual-learning ablation.

Both sequential arms continue the existing trajectory-A adapter: one sees only
divisibility examples, the other mixes in verified fraction rehearsal examples.
The sealed fraction exam and a disjoint divisibility exam are evaluated after
training. No adapter is activated and the parent adapter is never modified.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from synapse.development import ReplayAblationConfig, run_replay_ablation


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", default=os.getenv("SYNAPSE_WORKSPACE_ROOT", "."))
    parser.add_argument(
        "--base-model",
        default=str(
            Path(__file__).resolve().parent.parent / ".synapse" / "models" / "Qwen--Qwen3-1.7B"
        ),
    )
    parser.add_argument("--adapter-a", required=True)
    parser.add_argument("--adapter-b", required=True)
    parser.add_argument("--n-a-replay", type=int, default=8)
    parser.add_argument("--n-b-train", type=int, default=8)
    parser.add_argument("--n-exam-a", type=int, default=80)
    parser.add_argument("--n-exam-b", type=int, default=80)
    parser.add_argument("--steps", type=int, default=4)
    parser.add_argument("--owner-id", default="demo")
    parser.add_argument("--output", default="")
    parser.add_argument("--owner-approved", action="store_true")
    args = parser.parse_args()

    config = ReplayAblationConfig(
        n_a_replay=args.n_a_replay,
        n_b_train=args.n_b_train,
        n_exam_a=args.n_exam_a,
        n_exam_b=args.n_exam_b,
        steps=args.steps,
    )
    result = run_replay_ablation(
        args.workspace,
        args.base_model,
        adapter_a=args.adapter_a,
        adapter_b=args.adapter_b,
        config=config,
        owner_id=args.owner_id,
        owner_approved=args.owner_approved,
    )
    payload = result.to_dict()
    # Raw per-row evidence is kept in the output file; do not print it twice.
    summary = {
        "config": payload["config"],
        "evaluations": {
            strategy: {
                capability: {k: v for k, v in item.items() if k != "rows"}
                for capability, item in capabilities.items()
            }
            for strategy, capabilities in payload["evaluations"].items()
        },
        "comparisons": payload["comparisons"],
        "training": payload["training"],
        "adapters": payload["adapters"],
        "base_model_hash": payload["base_model_hash"],
        "limitations": payload["limitations"],
        "protocol_version": payload["protocol_version"],
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    completed = all(item.get("status") == "completed" for item in payload["training"].values())
    return 0 if completed else 1


if __name__ == "__main__":
    raise SystemExit(main())

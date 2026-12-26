"""Run trajectory B and the modular return-to-A retention check.

Prerequisite: a trajectory-A adapter and its measured A-exam accuracy. Both
adapters stay isolated candidates; neither is activated.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from synapse.development import RetentionConfig, run_trajectory_b_and_retention


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", default=os.getenv("SYNAPSE_WORKSPACE_ROOT", "."))
    parser.add_argument(
        "--base-model",
        default=str(Path(__file__).resolve().parent.parent / ".synapse" / "models" / "Qwen--Qwen3-1.7B"),
    )
    parser.add_argument("--adapter-a", required=True)
    parser.add_argument("--a-reference-accuracy", type=float, required=True)
    parser.add_argument("--n-train", type=int, default=8)
    parser.add_argument("--n-exam", type=int, default=20)
    parser.add_argument("--steps", type=int, default=2)
    parser.add_argument("--owner-id", default="demo")
    parser.add_argument("--output", default="")
    parser.add_argument("--owner-approved", action="store_true")
    args = parser.parse_args()

    config = RetentionConfig(
        n_train=args.n_train,
        n_exam=args.n_exam,
        steps=args.steps,
        trainer_kwargs={
            "chat_template": True,
            "p116_class_focused": True,
            "p116_alpha": 0.8,
            "micro_batch_size": 2,
            "gradient_accumulation_steps": 2,
        },
    )
    result = run_trajectory_b_and_retention(
        args.workspace,
        args.base_model,
        config=config,
        adapter_a=args.adapter_a,
        a_reference_accuracy=args.a_reference_accuracy,
        owner_id=args.owner_id,
        owner_approved=args.owner_approved,
    )
    text = json.dumps(result.to_dict(), indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    print(text)
    return 0 if result.training.get("status") == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())

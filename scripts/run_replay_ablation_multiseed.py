"""Powered multi-seed replay-vs-modular retention experiment.

Runs the pre-registered single-seed replay ablation once per independent
training seed, keeping exams, parent adapter, base model, optimizer and replay
ratio fixed. Both arms within a seed share the same RNG seed, so the only
within-seed difference is rehearsal. Results are aggregated descriptively
across seeds; no pooled significance test is claimed and no adapter is
activated. Requires ``--owner-approved``.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from synapse.development import (
    ReplayAblationConfig,
    aggregate_multiseed,
    run_replay_ablation,
)


def _parse_seeds(raw: str) -> list[int]:
    seeds: list[int] = []
    for token in raw.replace(",", " ").split():
        seeds.append(int(token))
    if not seeds:
        raise ValueError("at least one seed is required")
    return seeds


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
    parser.add_argument("--seeds", default="1,2,3", help="comma- or space-separated training seeds")
    parser.add_argument("--n-a-replay", type=int, default=8)
    parser.add_argument("--n-b-train", type=int, default=8)
    parser.add_argument("--n-exam-a", type=int, default=80)
    parser.add_argument("--n-exam-b", type=int, default=80)
    parser.add_argument("--steps", type=int, default=4)
    parser.add_argument("--owner-id", default="demo")
    parser.add_argument("--output", default="")
    parser.add_argument("--owner-approved", action="store_true")
    args = parser.parse_args()

    if not args.owner_approved:
        print(json.dumps({"status": "blocked", "blockers": ["owner_approval_required"]}, indent=2))
        return 1

    seeds = _parse_seeds(args.seeds)
    root = Path(args.workspace).expanduser()
    results: list[dict] = []
    for seed in seeds:
        config = ReplayAblationConfig(
            trajectory_id=f"replay_ablation_multiseed_s{seed}",
            seed=seed,
            b_train_seed=seed,
            n_a_replay=args.n_a_replay,
            n_b_train=args.n_b_train,
            n_exam_a=args.n_exam_a,
            n_exam_b=args.n_exam_b,
            steps=args.steps,
        )
        outcome = run_replay_ablation(
            root / f"seed_{seed}",
            args.base_model,
            adapter_a=args.adapter_a,
            adapter_b=args.adapter_b,
            config=config,
            owner_id=args.owner_id,
            owner_approved=True,
        ).to_dict()
        results.append(outcome)
        print(
            json.dumps(
                {
                    "seed": seed,
                    "status": "completed" if outcome.get("comparisons") else "incomplete",
                    "replay_vs_no_replay_on_a": (outcome.get("comparisons") or {})
                    .get("replay_vs_no_replay_on_a", {})
                    .get("delta_accuracy"),
                },
                ensure_ascii=False,
            ),
            flush=True,
        )

    aggregated = aggregate_multiseed(results)
    payload = {
        "seeds": seeds,
        "n_seeds": len(seeds),
        "results": results,
        "aggregated": aggregated,
        "base_model_hash": results[0].get("base_model_hash") if results else "",
        "note": "no adapter activated; parents and base model unchanged; pre-registered config per seed",
    }
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8")
    print(json.dumps(aggregated, indent=2, ensure_ascii=False))
    completed = all(r.get("comparisons") for r in results)
    return 0 if completed else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Build or verify the extended sealed A exam; never runs model inference.

Examples:
    python scripts/freeze_powered_exam.py --output exam_a.json
    python scripts/freeze_powered_exam.py --verify exam_a.json
    python scripts/freeze_powered_exam.py --output exam_a.json --n 800 --seed 20261202

Exit codes: 0 = frozen/verified, 1 = error or verification failure.
"""

from __future__ import annotations

import argparse
import json

from synapse.development.powered_exam import (
    DEFAULT_TRAINING_SEEDS,
    EXAM_A_N,
    build_frozen_exam_a,
    exam_a_summary,
    freeze_exam_a,
    verify_frozen_exam_a,
)
from synapse.learning.p117_exam import EXTENDED_SEED


def _parse_seeds(raw: str) -> tuple[int, ...]:
    seeds: list[int] = []
    for token in raw.replace(",", " ").split():
        seeds.append(int(token))
    if not seeds:
        raise ValueError("at least one training seed is required")
    return tuple(seeds)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="", help="write the sealed exam manifest here")
    parser.add_argument("--verify", default="", help="verify an existing sealed manifest")
    parser.add_argument("--n", type=int, default=EXAM_A_N)
    parser.add_argument("--seed", type=int, default=EXTENDED_SEED)
    parser.add_argument(
        "--training-seeds",
        default=",".join(str(value) for value in DEFAULT_TRAINING_SEEDS),
    )
    parser.add_argument(
        "--allow-original-exam-overlap",
        action="store_true",
        help="do not exclude the original 80-case sealed exam (not recommended)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="replace an existing sealed file (a sealed exam should normally never be replaced)",
    )
    args = parser.parse_args(argv)

    try:
        if args.verify:
            payload = verify_frozen_exam_a(args.verify)
            print(
                json.dumps(
                    {
                        "status": "verified",
                        "path": args.verify,
                        "dataset_sha256": payload["dataset_sha256"],
                        "n": payload["n"],
                        "seed": payload["seed"],
                    },
                    ensure_ascii=False,
                )
            )
            return 0
        if not args.output:
            parser.error("either --output or --verify is required")
        exam = build_frozen_exam_a(
            n=args.n,
            seed=args.seed,
            training_seeds=_parse_seeds(args.training_seeds),
            exclude_original_exam=not args.allow_original_exam_overlap,
        )
        sealed = freeze_exam_a(args.output, exam, force=args.force)
        summary = exam_a_summary(exam)
        summary["sealed"] = True
        summary["path"] = args.output
        summary["seal_sha256"] = sealed["seal_sha256"]
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

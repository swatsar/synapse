"""P1.17 statistical evaluation: CIs, paired metrics, exact McNemar."""
from __future__ import annotations

import math
from typing import Any

PROTOCOL_VERSION: str = "p117-stats-v1"
CONFIDENCE: float = 0.95


def wilson_interval(successes: int, total: int, confidence: float = CONFIDENCE) -> dict[str, float]:
    """Wilson score interval for a binomial proportion (no scipy needed)."""
    if total <= 0:
        raise ValueError("total must be positive")
    z = 1.959963984540054 if confidence == 0.95 else _z_for(confidence)
    p = successes / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return {
        "point": round(p, 4),
        "low": round(max(0.0, center - half), 4),
        "high": round(min(1.0, center + half), 4),
        "confidence": confidence,
        "method": "wilson_score",
    }


def _z_for(confidence: float) -> float:
    # Small normal-quantile table for common levels; 0.95 uses the exact value.
    table = {0.90: 1.6448536269514722, 0.99: 2.5758293035489004}
    if confidence not in table:
        raise ValueError("unsupported confidence level")
    return table[confidence]


def mcnemar_exact(b: int, c: int) -> dict[str, Any]:
    """Exact binomial McNemar test on discordant pairs b (base only right), c (adapter only right)."""
    n = b + c
    if n == 0:
        return {
            "b": b, "c": c,
            "p_value": 1.0,
            "method": "mcnemar_exact_binomial",
            "note": "no discordant pairs",
        }
    # Two-sided exact binomial with p=0.5: sum of probabilities <= observed.
    k = min(b, c)
    probs = [math.comb(n, i) / (2 ** n) for i in range(n + 1)]
    observed = probs[k]
    p_value = min(1.0, sum(pr for pr in probs if pr <= observed + 1e-12))
    return {
        "b": b, "c": c, "n_discordant": n,
        "p_value": round(p_value, 6),
        "method": "mcnemar_exact_binomial",
        "significant_at_0_05": p_value < 0.05,
    }


def paired_metrics(base_correct: list[bool], adapter_correct: list[bool]) -> dict[str, Any]:
    """Paired improvement/regression counts and transition matrix."""
    if len(base_correct) != len(adapter_correct):
        raise ValueError("paired lists must have equal length")
    both = sum(1 for a, b in zip(base_correct, adapter_correct) if a and b)
    fixed = sum(1 for a, b in zip(base_correct, adapter_correct) if not a and b)
    broken = sum(1 for a, b in zip(base_correct, adapter_correct) if a and not b)
    neither = sum(1 for a, b in zip(base_correct, adapter_correct) if not a and not b)
    return {
        "both_correct": both, "fixed_by_adapter": fixed,
        "regressed_by_adapter": broken, "both_wrong": neither,
        "transition_matrix": {
            "base_right_adapter_right": both,
            "base_wrong_adapter_right": fixed,
            "base_right_adapter_wrong": broken,
            "base_wrong_adapter_wrong": neither,
        },
    }


def balanced_accuracy_ci(
    pairs: list[tuple[bool, bool | None]], *, n_boot: int = 2000, seed: int = 17,
    confidence: float = CONFIDENCE,
) -> dict[str, Any]:
    """Stratified bootstrap CI for balanced accuracy (class balance preserved)."""
    import random

    if n_boot < 100:
        raise ValueError("n_boot too small")
    rng = random.Random(seed)
    pos = [p for e, p in pairs if e]
    neg = [p for e, p in pairs if not e]
    if not pos or not neg:
        raise ValueError("both classes required")

    def bal(sample):
        tp = sum(1 for e, p in sample if e and p)
        tn = sum(1 for e, p in sample if not e and not p)
        return ((tp / len(pos)) + (tn / len(neg))) / 2

    values = []
    for _ in range(n_boot):
        bp = [rng.choice(pos) for _ in pos]
        bn = [rng.choice(neg) for _ in neg]
        values.append(bal([(True, p) for p in bp] + [(False, p) for p in bn]))
    values.sort()
    alpha = 1 - confidence
    lo = values[int(alpha / 2 * n_boot)]
    hi = values[min(n_boot - 1, int((1 - alpha / 2) * n_boot))]
    return {
        "point": round(bal(pairs), 4),
        "low": round(lo, 4), "high": round(hi, 4),
        "confidence": confidence, "n_boot": n_boot, "seed": seed,
        "method": "stratified_bootstrap_balanced_accuracy",
    }


def paired_balanced_diff_ci(
    base_pairs: list[tuple[bool, bool | None]],
    adapter_pairs: list[tuple[bool, bool | None]],
    *, n_boot: int = 2000, seed: int = 17, confidence: float = CONFIDENCE,
) -> dict[str, Any]:
    """Stratified bootstrap CI for adapter-minus-base balanced accuracy."""
    import random

    if len(base_pairs) != len(adapter_pairs):
        raise ValueError("paired lists must have equal length")
    rng = random.Random(seed)
    n = len(base_pairs)
    idx = list(range(n))
    pos_idx = [i for i in idx if base_pairs[i][0]]
    neg_idx = [i for i in idx if not base_pairs[i][0]]

    def bal(pairs, p_idx, n_idx):
        tp = sum(1 for i in p_idx if pairs[i][1] is True)
        tn = sum(1 for i in n_idx if pairs[i][1] is False)
        return ((tp / len(p_idx)) + (tn / len(n_idx))) / 2

    point = bal(adapter_pairs, pos_idx, neg_idx) - bal(base_pairs, pos_idx, neg_idx)
    values = []
    for _ in range(n_boot):
        bp = [rng.choice(pos_idx) for _ in pos_idx]
        bn = [rng.choice(neg_idx) for _ in neg_idx]
        values.append(
            bal(adapter_pairs, bp, bn) - bal(base_pairs, bp, bn)
        )
    values.sort()
    alpha = 1 - confidence
    lo = values[int(alpha / 2 * n_boot)]
    hi = values[min(n_boot - 1, int((1 - alpha / 2) * n_boot))]
    return {
        "point": round(point, 4),
        "low": round(lo, 4), "high": round(hi, 4),
        "confidence": confidence, "n_boot": n_boot, "seed": seed,
        "method": "stratified_bootstrap_paired_balanced_diff",
    }


__all__ = [
    "CONFIDENCE", "PROTOCOL_VERSION", "balanced_accuracy_ci",
    "mcnemar_exact", "paired_balanced_diff_ci", "paired_metrics",
    "wilson_interval",
]

"""Multiplicity control and power/sample-size for retention experiments.

Pure, dependency-free statistics (uses ``statistics.NormalDist``). Nothing here
changes an evaluation, a model, a seed or a promotion gate; these helpers only
re-read already captured p-values / deltas (e.g. the ``aggregated`` output of
``synapse.development.aggregate_multiseed``).

Honesty notes:

* Holm-Bonferroni controls family-wise error rate; it does not create
  significance, and adjusted p-values are not evidence of effect size.
* The power/sample-size model is a transparent **paired normal approximation**
  for the per-case correctness difference (paired t/z), not exact McNemar
  power. For paired binary correctness, sigma_diff = sqrt(p10 + p01 - (p10 -
  p01)^2); it is unknown and must be estimated or set conservatively.
* Across-seed power uses the empirical SD of per-seed deltas; with very few
  seeds that SD is itself noisy, so ``n_seeds_needed`` is a rough plan number,
  not a guarantee.
"""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"

import math
import statistics
from typing import Any

_NORMAL = statistics.NormalDist()


def apply_global_holm(aggregated: dict[str, Any], alpha: float = 0.05, keys=None) -> dict[str, Any]:
    """Holm-Bonferroni over ONE global family: every key x seed p-value.

    `aggregated` is `aggregate_multiseed` output. `keys` defaults to
    `aggregated["aggregates"].keys()`. Returns a single adjusted list aligned
    with `items`, plus `n_total` (all keys x seeds considered) and
    `n_with_pvalue`. Stricter than the two separate families in
    `apply_holm_to_multiseed`; no new test is run; no pooled effect claimed.
    """
    per_seed = list(aggregated.get("per_seed") or [])
    if keys is None:
        keys = list((aggregated.get("aggregates") or {}).keys())
    keys = list(keys)
    items = []
    for item in per_seed:
        seed = item.get("seed")
        for key in keys:
            items.append({"key": key, "seed": seed, "p_value": _pvalue(item, key)})
    pvals = [entry["p_value"] for entry in items]
    result = holm_bonferroni(pvals, alpha=alpha)
    adjusted = result["adjusted_p"]
    rejected = result["rejected"]
    out_items = [
        {**entry, "adjusted_p": adjusted[i], "rejected": rejected[i]}
        for i, entry in enumerate(items)
    ]
    return {
        "alpha": alpha,
        "keys": keys,
        "n_total": len(items),
        "n_with_pvalue": sum(1 for p in pvals if p is not None),
        "n_rejected": sum(1 for r in rejected if r),
        "items": out_items,
        "method": "Holm-Bonferroni (global family: key x seed)",
        "note": "stricter than per-key or per-seed families; not pooled effect evidence",
    }


def mcnemar_exact_power_from_rows(
    left_rows, right_rows, *, n_cases=None, alpha=0.05, correct_key="correct"
) -> dict[str, Any]:
    """Exact McNemar power + paired model inferred from saved raw paired rows.

    Returns `n_cases`, `n_discordant`, `pi_d`, `sigma_diff`,
    `mcnemar_exact_power`, `sigma_diff_for_paired_normal`. No inference; re-reads
    captured correctness. `n_cases` defaults to `n_pairs`.
    """
    discord = paired_discordance_from_rows(left_rows, right_rows, correct_key=correct_key)
    n = int(n_cases if n_cases is not None else discord["n_pairs"])
    power = mcnemar_exact_power(discord["p_left_only"], discord["p_right_only"], n, alpha=alpha)
    return {
        **discord,
        "n_cases": n,
        "alpha": alpha,
        "mcnemar_exact_power": round(power, 4),
        "sigma_diff_for_paired_normal": discord["sigma_diff"],
        "note": "exact conditional McNemar; re-reads captured rows; no new inference",
    }


__all__ = [
    "apply_global_holm",
    "apply_holm_to_multiseed",
    "holm_bonferroni",
    "mcnemar_exact_power",
    "mcnemar_exact_power_from_rows",
    "paired_binary_sigma",
    "paired_difference_power",
    "paired_discordance_from_rows",
    "retention_power_report",
    "sample_size_paired",
    "sample_size_seeds",
    "sigma_diff_from_rows",
]


def holm_bonferroni(pvalues: list[float | None], alpha: float = 0.05) -> dict[str, Any]:
    """Holm-Bonferroni adjusted p-values for a family of tests.

    ``None`` entries (missing tests) are dropped from the family. Returns
    original-order adjusted p-values and a rejection mask at ``alpha``.
    """
    indexed = [(float(p), i) for i, p in enumerate(pvalues) if isinstance(p, (int, float))]
    n = len(indexed)
    adjusted: list[float | None] = [None] * len(pvalues)
    rejected: list[bool] = [False] * len(pvalues)
    if n == 0:
        return {
            "n": 0,
            "alpha": alpha,
            "adjusted_p": adjusted,
            "rejected": rejected,
            "method": "Holm-Bonferroni",
        }
    ordered = sorted(indexed, key=lambda item: item[0])
    running = 0.0
    for rank, (p, original_index) in enumerate(ordered):
        multiplier = n - rank  # Holm: p_(k) * (n - k + 1), k 1-based
        running = max(running, multiplier * p)
        adj = round(min(1.0, running), 6)
        adjusted[original_index] = adj
        rejected[original_index] = adj <= alpha
    return {
        "n": n,
        "alpha": alpha,
        "adjusted_p": adjusted,
        "rejected": rejected,
        "method": "Holm-Bonferroni",
    }


def paired_difference_power(delta: float, sigma_diff: float, n: int, alpha: float = 0.05) -> float:
    """Approximate two-sided power for a paired mean difference.

    ``sigma_diff`` is the SD of per-case paired differences; ``n`` is the number
    of paired cases. Returns power in [0, 1]. ``delta == 0`` yields ~alpha.
    """
    if n <= 0:
        return 0.0
    if sigma_diff < 0:
        raise ValueError("sigma_diff must be >= 0")
    if sigma_diff == 0.0:
        return 1.0 if delta != 0 else alpha
    z_crit = _NORMAL.inv_cdf(1.0 - alpha / 2.0)
    noncentrality = abs(delta) / (sigma_diff / math.sqrt(n))
    power = 1.0 - _NORMAL.cdf(z_crit - noncentrality) + _NORMAL.cdf(-z_crit - noncentrality)
    return max(0.0, min(1.0, power))


def sample_size_paired(
    delta: float, sigma_diff: float, alpha: float = 0.05, power: float = 0.8
) -> int:
    """Paired cases needed to detect ``delta`` with given power (normal approx)."""
    if delta == 0:
        raise ValueError("delta must be non-zero to compute a sample size")
    if sigma_diff < 0:
        raise ValueError("sigma_diff must be >= 0")
    if sigma_diff == 0.0:
        return 1
    z_alpha = _NORMAL.inv_cdf(1.0 - alpha / 2.0)
    z_beta = _NORMAL.inv_cdf(power)
    n = ((z_alpha + z_beta) * sigma_diff / abs(delta)) ** 2
    return max(1, math.ceil(n))


def sample_size_seeds(
    delta: float, sigma_seeds: float, alpha: float = 0.05, power: float = 0.8
) -> int:
    """Independent seeds/runs needed to detect a mean retention ``delta``.

    Same normal approximation applied across runs; ``sigma_seeds`` is the
    across-seed SD of the per-seed delta. Not a substitute for per-case power.
    """
    if delta == 0:
        raise ValueError("delta must be non-zero to compute a sample size")
    if sigma_seeds < 0:
        raise ValueError("sigma_seeds must be >= 0")
    if sigma_seeds == 0.0:
        return 1
    z_alpha = _NORMAL.inv_cdf(1.0 - alpha / 2.0)
    z_beta = _NORMAL.inv_cdf(power)
    n = ((z_alpha + z_beta) * sigma_seeds / abs(delta)) ** 2
    return max(1, math.ceil(n))


def _pvalue(item: dict[str, Any], key: str) -> float | None:
    comparison = item.get("comparisons", {}).get(key) or {}
    mcnemar = comparison.get("mcnemar") if isinstance(comparison, dict) else None
    if isinstance(mcnemar, dict) and isinstance(mcnemar.get("p_value"), (int, float)):
        return float(mcnemar["p_value"])
    return None


def apply_holm_to_multiseed(aggregated: dict[str, Any], alpha: float = 0.05) -> dict[str, Any]:
    """Apply Holm-Bonferroni to ``aggregate_multiseed`` output.

    Two families are reported separately:

    * across comparison keys **within each seed**;
    * across **seeds** for each key.

    No new test is run; only captured p-values are re-read.
    """
    keys = list((aggregated.get("aggregates") or {}).keys())
    per_seed = list(aggregated.get("per_seed") or [])

    within_seed = []
    for item in per_seed:
        pvals = [_pvalue(item, key) for key in keys]
        within_seed.append({"seed": item.get("seed"), **holm_bonferroni(pvals, alpha=alpha)})

    across_seeds = {}
    for key in keys:
        pvals = [_pvalue(item, key) for item in per_seed]
        across_seeds[key] = holm_bonferroni(pvals, alpha=alpha)

    return {
        "alpha": alpha,
        "keys": keys,
        "holm_across_comparisons_per_seed": within_seed,
        "holm_across_seeds_per_key": across_seeds,
        "note": "multiplicity control over captured p-values; not new evidence of effect",
    }


def retention_power_report(
    aggregated: dict[str, Any],
    key: str,
    *,
    delta: float | None = None,
    sigma_diff: float | None = None,
    n_cases: int | None = None,
    sigma_seeds: float | None = None,
    alpha: float = 0.05,
    power: float = 0.8,
) -> dict[str, Any]:
    """Power/sample-size summary for a retention key from multiseed output.

    * Per-seed deltas are read from ``aggregated["per_seed"]``.
    * ``delta`` defaults to the across-seed mean delta; ``sigma_seeds`` defaults
      to the across-seed SD; with <2 seeds SD is unknown (None).
    * Per-case power is reported only if ``sigma_diff`` and ``n_cases`` are
      given; it is a paired normal approximation, not exact McNemar power.
    """
    per_seed = list(aggregated.get("per_seed") or [])
    deltas = [
        float((item.get("comparisons", {}).get(key) or {}).get("delta_accuracy"))
        for item in per_seed
        if isinstance(
            (item.get("comparisons", {}).get(key) or {}).get("delta_accuracy"), (int, float)
        )
    ]
    n_seeds = len(deltas)
    n_seeds_total = int(aggregated.get("n_seeds", len(per_seed)) or len(per_seed))
    mean_delta = (sum(deltas) / n_seeds) if n_seeds else None
    if delta is None:
        delta = mean_delta
    sd_across = statistics.stdev(deltas) if n_seeds >= 2 else None
    if sigma_seeds is None:
        sigma_seeds = sd_across

    report: dict[str, Any] = {
        "key": key,
        "alpha": alpha,
        "target_power": power,
        "n_seeds_observed": n_seeds,  # alias of n_seeds_with_data
        "n_seeds_total": n_seeds_total,
        "n_seeds_with_data": n_seeds,
        "per_seed_deltas": [round(d, 4) for d in deltas],
        "mean_delta": None if mean_delta is None else round(mean_delta, 4),
        "sd_across_seeds": None if sd_across is None else round(sd_across, 4),
        "delta_used": None if delta is None else round(delta, 4),
    }

    # Across-seeds planning (number of independent runs to detect delta).
    if delta and sigma_seeds:
        report["n_seeds_needed"] = sample_size_seeds(delta, sigma_seeds, alpha=alpha, power=power)
    else:
        report["n_seeds_needed"] = None
        report["n_seeds_needed_reason"] = "need non-zero delta and across-seed SD (>=2 seeds)"

    # Within-exam paired planning (number of paired cases per seed).
    if sigma_diff is not None and n_cases is not None and delta:
        report["cases"] = {
            "n_cases_observed": n_cases,
            "sigma_diff_assumed": sigma_diff,
            "power_at_observed_n": round(
                paired_difference_power(delta, sigma_diff, n_cases, alpha=alpha), 4
            ),
            "n_cases_needed": sample_size_paired(delta, sigma_diff, alpha=alpha, power=power),
        }
    else:
        report["cases"] = None
        report["cases_reason"] = (
            "provide sigma_diff and n_cases; not derivable from aggregated output"
        )

    report["note"] = (
        "paired normal approximation; across-seed SD from few seeds is noisy; not exact McNemar power"
    )
    return report


def _correct_flags(rows, correct_key):
    out = []
    for row in rows:
        value = row.get(correct_key)
        if isinstance(value, bool):
            out.append(value)
        elif isinstance(value, (int, float)):
            out.append(bool(value))
    return out


def paired_discordance_from_rows(
    left_rows, right_rows, *, correct_key="correct", case_key="case_id"
):
    """Paired binary model (pi_d, discordance) from saved raw evaluation rows.

    Returns counts and probabilities for a paired left/right correctness design.
    ``p_left_only`` = left correct & right wrong; ``p_right_only`` = left wrong &
    right correct. ``pi_d = p_left_only + p_right_only``; ``delta = p_right_only
    - p_left_only``; ``sigma_diff = sqrt(pi_d - delta^2)``.
    """
    left = _correct_flags(left_rows, correct_key)
    right = _correct_flags(right_rows, correct_key)
    if len(left) != len(right):
        raise ValueError("paired rows must have equal length")
    n = len(left)
    left_only = right_only = both = neither = 0
    for l, r in zip(left, right):
        if l and r:
            both += 1
        elif l and not r:
            left_only += 1
        elif r and not l:
            right_only += 1
        else:
            neither += 1
    n_pairs = n if n else 1
    p_left_only = left_only / n_pairs
    p_right_only = right_only / n_pairs
    pi_d = p_left_only + p_right_only
    delta = p_right_only - p_left_only
    sigma = paired_binary_sigma(p_left_only, p_right_only)
    return {
        "n_pairs": n,
        "n_discordant": left_only + right_only,
        "both_correct": both,
        "neither_correct": neither,
        "left_only": left_only,
        "right_only": right_only,
        "p_left_only": round(p_left_only, 6),
        "p_right_only": round(p_right_only, 6),
        "pi_d": round(pi_d, 6),
        "delta": round(delta, 6),
        "sigma_diff": round(sigma, 6),
    }


def paired_binary_sigma(p_left_only, p_right_only):
    """SD of per-case correctness difference for a paired binary design."""
    pi_d = float(p_left_only) + float(p_right_only)
    delta = float(p_right_only) - float(p_left_only)
    var = pi_d - delta * delta
    return math.sqrt(max(0.0, var))


def sigma_diff_from_rows(left_rows, right_rows, *, correct_key="correct"):
    """Infer per-case ``sigma_diff`` from saved paired raw evaluation rows."""
    return paired_discordance_from_rows(left_rows, right_rows, correct_key=correct_key)[
        "sigma_diff"
    ]


def _binom_pmf(k, n, p):
    if k < 0 or k > n:
        return 0.0
    p = min(1.0, max(0.0, float(p)))
    return math.comb(n, k) * (p**k) * ((1.0 - p) ** (n - k))


def _binom_cdf(k, n, p):
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    return sum(_binom_pmf(i, n, p) for i in range(0, k + 1))


def mcnemar_exact_power(p_left_only, p_right_only, n, alpha=0.05):
    """Exact conditional McNemar power (paired binary, two-sided).

    Conditional on ``m`` discordant pairs, the left-only count is
    Binomial(m, p_left_only / pi_d); ``m`` is Binomial(n, pi_d). Power is the
    probability the exact two-sided test rejects, i.e. reject when
    `mcnemar_exact(b, m - b).p_value <= alpha` (two-sided "sum of probabilities
    <= observed", matching ``synapse.learning.p117_stats.mcnemar_exact``). This
    is exact conditional power, not the paired-normal approximation. Returns 0
    if there are no discordant pairs under H1. Honest limits: small-n
    conservatism, two-sided, independent pairs assumed.
    """
    p_left_only = float(p_left_only)
    p_right_only = float(p_right_only)
    n = int(n)
    if n <= 0:
        return 0.0
    pi_d = p_left_only + p_right_only
    if pi_d <= 0.0:
        return 0.0
    p_cond = p_left_only / pi_d

    def _mcnemar_exact_pvalue(b, c):
        # Match synapse.learning.p117_stats.mcnemar_exact: two-sided, sum probs <= observed.
        m = b + c
        if m == 0:
            return 1.0
        probs = [math.comb(m, i) / (2**m) for i in range(m + 1)]
        observed = probs[min(b, c)]
        return min(1.0, sum(pr for pr in probs if pr <= observed + 1e-12))

    def _rejprob(m):
        prob = 0.0
        for b in range(0, m + 1):
            if _mcnemar_exact_pvalue(b, m - b) <= alpha:
                prob += _binom_pmf(b, m, p_cond)
        return prob

    power = 0.0
    for m in range(0, n + 1):
        power += _binom_pmf(m, n, pi_d) * _rejprob(m)
    return max(0.0, min(1.0, power))

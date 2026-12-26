"""Recompute the registered two-test family from paired per-seed records."""

import argparse
import json
import math
import statistics
from pathlib import Path

from synapse.learning.retention_stats import holm_bonferroni


def sign_test(values, target, sd, size, tail, lower):
    if not all(math.isfinite(x) for x in values):
        raise ValueError("non-finite difference")
    n = sum(x != 0 for x in values)
    count = min(sum(x > 0 for x in values), sum(x < 0 for x in values))
    p = min(1.0, 2 * sum(math.comb(n, k) for k in range(count + 1)) / 2**n)
    minimum = min(1.0, 2 / 2**n)
    q = statistics.NormalDist().cdf(target / sd)
    power = sum(
        math.comb(size, k) * q**k * (1 - q) ** (size - k)
        for k in range(size + 1)
        if min(k, size - k) <= tail
    )
    result = dict(
        deltas=values,
        effective_n=n,
        raw_p=p if len(values) == size else 1,
        minimum_p=minimum,
        threshold=target,
        planned_power=power,
    )
    if len(values) == size:
        ordered = sorted(values)
        result.update(
            mean=statistics.mean(values),
            sd=statistics.stdev(values),
            median=statistics.median(values),
            median_interval=[ordered[lower - 1], ordered[-lower]],
        )
    return result


def replication(values):
    result = sign_test(values, 0.02, 0.025, 32, 9, 10)
    result["supported"] = result["raw_p"] <= 0.025 and result.get("median", 0) >= 0.02
    return result


def inference(growth, continual):
    results = {
        "G": sign_test(growth, 0.05, 0.033, 12, 1, 3),
        "C": sign_test(continual, 0.02, 0.010, 12, 1, 3),
    }
    holm = holm_bonferroni([t["raw_p"] for t in results.values()])
    for t, adj, reject in zip(results.values(), holm["adjusted_p"], holm["rejected"]):
        t.update(holm=adj, supported=reject and t.get("median", 0) >= t["threshold"])
    return results


def analyze(root):
    def paired(folder, arms, seeds, key):
        diffs = []
        for seed in seeds:
            paths = [folder / f"{arm}-{seed}.json" for arm in arms]
            if not all(p.is_file() for p in paths):
                continue
            a, b = [json.loads(p.read_bytes()) for p in paths]
            for arm, row in zip(arms, (a, b)):
                if row["seed"] != seed or row["arm"] != arm.removeprefix("growth-"):
                    raise ValueError("wrong seed or arm")
            diffs.append(key(a) - key(b))
        return diffs

    g = paired(
        root, ("growth-scratch", "growth-staged"), range(1201, 1213), lambda r: r["test"]["ce"]
    )
    c = paired(
        root / "tasks-v1.1",
        ("replay", "sequential"),
        range(1301, 1313),
        lambda r: r["metrics"]["average"],
    )
    results = inference(g, c)
    if (root / "tasks-v2").exists():
        results["C2"] = replication(
            paired(
                root / "tasks-v2",
                ("replay", "sequential"),
                range(1351, 1383),
                lambda r: r["metrics"]["average"],
            )
        )
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    print(json.dumps(analyze(parser.parse_args().root), indent=2))

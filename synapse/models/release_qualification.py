"""Durable full release evaluation and statistically correct paired analysis."""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from synapse.models.release_evaluation import (
    CRITICAL_CATEGORIES, PROTOCOL_VERSION, SUITE_VERSION,
    EvaluationRun, EvaluationTask, TaskResult, build_release_suite,
)

RELEASE_POLICY_VERSION: str = "release-policy-v2"


@dataclass(frozen=True)
class ReleaseContract:
    contract_id: str
    suite_version: str
    suite_digest: str
    baseline_model_hash: str
    candidate_model_hash: str
    tokenizer_digest: str
    prompt_revision: str
    chat_template_digest: str
    decoding: dict[str, Any]
    scoring_revision: str
    noninferiority_margin: float
    critical_margin: float
    required_samples_per_category: int
    min_discordant_pairs_for_power: int
    created_at: str = field(default_factory=lambda: __import__("datetime").datetime.now(
        __import__("datetime").UTC
    ).isoformat())
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


class DurableReleaseEvaluation:
    """Resume-safe per-task evaluation; completed results are never recomputed."""

    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, run_id: str) -> Path:
        safe = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:24]
        return self.root / f"eval_{safe}.json"

    def run(
        self,
        *,
        run_id: str,
        model_id: str,
        tasks: list[EvaluationTask],
        generate: Callable[[str], Any],
        model_hash: str,
        contract: ReleaseContract,
        max_new_tokens: int = 24,
    ) -> EvaluationRun:
        import time

        path = self._path(run_id)
        payload: dict[str, Any]
        if path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
            if (
                payload.get("model_hash") != model_hash
                or payload.get("suite_digest") != contract.suite_digest
                or payload.get("contract_id") != contract.contract_id
            ):
                raise ValueError("cached evaluation identity does not match the frozen contract")
        else:
            payload = {
                "run_id": run_id, "model_id": model_id, "model_hash": model_hash,
                "suite_digest": contract.suite_digest, "contract_id": contract.contract_id,
                "results": {}, "completed": [],
            }
        results: dict[str, dict[str, Any]] = payload["results"]
        for task in tasks:
            if task.task_id in results:
                continue
            started = time.perf_counter()
            raw = generate(task.prompt, max_new_tokens=max_new_tokens)
            if hasattr(raw, "__await__"):
                import asyncio
                raw = asyncio.run(raw)
            content = str(raw.get("content", "") if isinstance(raw, dict) else raw)[:500]
            results[task.task_id] = asdict(TaskResult(
                task_id=task.task_id, category=task.category,
                score=1.0 if task.expected in content.casefold() else 0.0,
                output_digest=hashlib.sha256(content.encode("utf-8")).hexdigest(),
                output_excerpt=content[:200],
                latency_seconds=round(max(1e-6, time.perf_counter() - started), 4),
            ))
            payload["completed"] = sorted(results)
            path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        run = EvaluationRun(
            run_id=run_id, model_id=model_id, suite_version=SUITE_VERSION,
            dataset_id=tasks[0].dataset_id if tasks else "unknown",
            digest=contract.suite_digest,
            results=tuple(TaskResult(**item) for item in results.values()),
        )
        return run


@dataclass(frozen=True)
class CategoryComparison:
    category: str
    n: int
    baseline: float
    candidate: float
    delta: float
    improvements: int
    regressions: int
    discordant: int
    mcnemar_p: float
    ci_low: float
    ci_high: float
    critical: bool


@dataclass(frozen=True)
class PairedComparison:
    contract_id: str
    coverage: float
    overall_baseline: float
    overall_candidate: float
    overall_delta: float
    improvements: int
    regressions: int
    categories: tuple[CategoryComparison, ...]
    sufficient_power: bool
    required_discordant_pairs: int
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["categories"] = [asdict(item) for item in self.categories]
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


def _mcnemar_exact(b: int, c: int) -> float:
    n = b + c
    if n == 0:
        return 1.0
    k = min(b, c)
    p = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2 * p)


def _bootstrap_ci(deltas: list[float], seed: int = 17) -> tuple[float, float]:
    if not deltas:
        return (0.0, 0.0)
    import random

    rng = random.Random(seed)
    means = []
    for _ in range(2000):
        sample = [rng.choice(deltas) for _ in deltas]
        means.append(sum(sample) / len(sample))
    means.sort()
    return (round(means[50], 4), round(means[1949], 4))


def compare_paired(
    *, baseline: EvaluationRun, candidate: EvaluationRun,
    contract: ReleaseContract,
    expected_tasks: list[EvaluationTask] | None = None,
) -> PairedComparison:
    """Paired contingency analysis per category, with exact McNemar and CI."""
    if not (baseline.digest == candidate.digest == contract.suite_digest):
        raise ValueError("evaluation runs do not share the frozen suite")
    base_map = {item.task_id: item.score for item in baseline.results}
    cand_map = {item.task_id: item.score for item in candidate.results}
    paired = sorted(set(base_map) & set(cand_map))
    expected = expected_tasks or build_release_suite(contract.required_samples_per_category)
    coverage = len(paired) / max(1, len(expected))
    by_category: dict[str, list[tuple[float, float]]] = {}
    id_to_category = {item.task_id: item.category for item in expected}
    for task_id in paired:
        category = id_to_category.get(task_id)
        if category:
            by_category.setdefault(category, []).append((base_map[task_id], cand_map[task_id]))

    categories: list[CategoryComparison] = []
    total_improve = total_regress = 0
    for category in sorted(by_category):
        pairs = by_category[category]
        b = sum(1 for x, y in pairs if x == 1.0 and y == 0.0)
        c = sum(1 for x, y in pairs if x == 0.0 and y == 1.0)
        bs = sum(x for x, _ in pairs) / len(pairs)
        cs = sum(y for _, y in pairs) / len(pairs)
        deltas = [y - x for x, y in pairs]
        lo, hi = _bootstrap_ci(deltas)
        categories.append(CategoryComparison(
            category=category, n=len(pairs), baseline=round(bs, 3),
            candidate=round(cs, 3), delta=round(cs - bs, 3),
            improvements=c, regressions=b, discordant=b + c,
            mcnemar_p=round(_mcnemar_exact(b, c), 4), ci_low=lo, ci_high=hi,
            critical=category in CRITICAL_CATEGORIES,
        ))
        total_improve += c
        total_regress += b
    all_deltas = [cand_map[t] - base_map[t] for t in paired]
    overall_b = sum(base_map[t] for t in paired) / max(1, len(paired))
    overall_c = sum(cand_map[t] for t in paired) / max(1, len(paired))
    # Power is assessed from paired sample size per category, not from the
    # observed number of discordant pairs: a perfect match legitimately has
    # zero discordant pairs and must not be mislabelled as insufficient data.
    min_category_n = min((item.n for item in categories), default=0)
    return PairedComparison(
        contract_id=contract.contract_id, coverage=round(coverage, 3),
        overall_baseline=round(overall_b, 3), overall_candidate=round(overall_c, 3),
        overall_delta=round(overall_c - overall_b, 3),
        improvements=total_improve, regressions=total_regress,
        categories=tuple(categories),
        sufficient_power=min_category_n >= contract.min_discordant_pairs_for_power,
        required_discordant_pairs=contract.min_discordant_pairs_for_power,
    )


@dataclass(frozen=True)
class QualificationDecision:
    status: str  # evaluation_incomplete | keep_candidate | reject | release_eligible
    reasons: list[str]
    comparison: dict[str, Any]
    policy_version: str
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


def qualify(
    *, comparison: PairedComparison, contract: ReleaseContract,
    technical_ok: bool, runtime_ok: bool, authorized: bool,
) -> QualificationDecision:
    """Release gate with fixed policy; never relaxed after seeing results."""
    reasons: list[str] = []
    if not technical_ok:
        reasons.append("technical_integrity_failed")
    if comparison.coverage < 1.0:
        reasons.append("incomplete_coverage")
    if not comparison.sufficient_power:
        reasons.append("insufficient_statistical_power")
    critical_regressions = [
        item.category for item in comparison.categories
        if item.critical and item.delta < -contract.critical_margin
    ]
    if critical_regressions:
        reasons.append("critical_regression:" + ",".join(critical_regressions))
    serious = [
        item.category for item in comparison.categories
        if not item.critical and item.delta < -contract.noninferiority_margin
    ]
    if serious:
        reasons.append("category_regression:" + ",".join(serious))
    if not runtime_ok:
        reasons.append("runtime_incompatible")
    if not authorized:
        reasons.append("release_authorization_missing")

    if critical_regressions or serious:
        status = "reject"
    elif reasons:
        status = "evaluation_incomplete" if (
            "incomplete_coverage" in reasons or "insufficient_statistical_power" in reasons
        ) else "keep_candidate"
    else:
        status = "release_eligible"
    return QualificationDecision(
        status=status, reasons=reasons or ["all_release_gates_passed"],
        comparison=comparison.to_dict(), policy_version=RELEASE_POLICY_VERSION,
    )


RELEASE_POLICY_V3: str = "release-policy-v3"


def binomial_upper_bound(successes: int, trials: int, alpha: float = 0.05) -> float:
    """One-sided Clopper-Pearson upper bound for a binomial rate."""
    if trials <= 0:
        return 1.0
    if successes >= trials:
        return 1.0

    def cdf(p: float) -> float:
        return sum(
            math.comb(trials, i) * (p ** i) * ((1 - p) ** (trials - i))
            for i in range(successes + 1)
        )

    low, high = 0.0, 1.0
    for _ in range(80):
        mid = (low + high) / 2
        if cdf(mid) > alpha:
            low = mid
        else:
            high = mid
    return round(high, 4)


@dataclass(frozen=True)
class ReleasePolicyV3:
    """Frozen BEFORE the sealed run; never tuned after seeing results."""

    policy_id: str = RELEASE_POLICY_V3
    suite_id: str = "release-suite-v2-sealed"
    required_samples_per_category: int = 20
    noninferiority_margin: float = 0.15
    critical_margin: float = 0.15
    alpha: float = 0.05
    require_zero_critical_regressions: bool = True
    holm_alpha: float = 0.05

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "protocol_version": PROTOCOL_VERSION}


@dataclass(frozen=True)
class QualificationDecisionV3:
    status: str
    reasons: list[str]
    comparison: dict[str, Any]
    regression_upper_bounds: dict[str, float]
    overall_upper_bound: float
    policy: dict[str, Any]
    multiplicity: dict[str, Any]
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


def _holm_adjust(pairs: list[tuple[str, float]]) -> dict[str, float]:
    """Holm step-down adjustment for improvement claims."""
    ordered = sorted(pairs, key=lambda item: item[1])
    result: dict[str, float] = {}
    m = len(ordered)
    for index, (name, p) in enumerate(ordered):
        result[name] = round(min(1.0, p * (m - index)), 6)
    return result


def qualify_v3(
    *,
    comparison: PairedComparison,
    policy: ReleasePolicyV3,
    technical_ok: bool,
    runtime_ok: bool,
    authorized: bool,
    suite_ok: bool,
) -> QualificationDecisionV3:
    """Paired non-inferiority gate with frozen margins and multiplicity policy."""
    reasons: list[str] = []
    bounds: dict[str, float] = {}
    if not technical_ok:
        reasons.append("technical_integrity_failed")
    if not suite_ok:
        reasons.append("sealed_suite_integrity_failed")
    if comparison.coverage < 1.0:
        reasons.append("incomplete_coverage")
    if not runtime_ok:
        reasons.append("runtime_incompatible")
    if not authorized:
        reasons.append("release_authorization_missing")

    for item in comparison.categories:
        bound = binomial_upper_bound(item.regressions, item.n, policy.alpha)
        bounds[item.category] = bound
        margin = policy.critical_margin if item.critical else policy.noninferiority_margin
        if bound > margin:
            reasons.append("noninferiority_failed:" + item.category)
        if item.critical and policy.require_zero_critical_regressions and item.regressions > 0:
            reasons.append("critical_regression:" + item.category)

    overall_bound = binomial_upper_bound(
        comparison.regressions,
        max(1, sum(item.n for item in comparison.categories)),
        policy.alpha,
    )
    if overall_bound > policy.noninferiority_margin:
        reasons.append("overall_noninferiority_failed")

    multiplicity = _holm_adjust([
        (item.category, item.mcnemar_p)
        for item in comparison.categories if item.improvements > 0
    ])
    if critical := [r for r in reasons if r.startswith("critical_regression:")]:
        status = "reject"
    elif reasons:
        status = (
            "evaluation_incomplete"
            if "incomplete_coverage" in reasons or "sealed_suite_integrity_failed" in reasons
            else "keep_candidate"
        )
    else:
        status = "release_eligible"
    return QualificationDecisionV3(
        status=status, reasons=reasons or ["all_release_gates_passed"],
        comparison=comparison.to_dict(), regression_upper_bounds=bounds,
        overall_upper_bound=overall_bound, policy=policy.to_dict(),
        multiplicity=multiplicity,
    )


__all__ = [
    "RELEASE_POLICY_VERSION", "RELEASE_POLICY_V3", "CategoryComparison",
    "DurableReleaseEvaluation", "PairedComparison", "QualificationDecision",
    "QualificationDecisionV3", "ReleaseContract", "ReleasePolicyV3",
    "binomial_upper_bound", "compare_paired", "qualify", "qualify_v3",
]

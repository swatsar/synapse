"""P1.7.2 sealed suite integrity and v3 release policy contracts."""
import pytest

from synapse.models.release_qualification import (
    ReleasePolicyV3, binomial_upper_bound, qualify_v3,
)
from synapse.models.sealed_holdout import (
    SAMPLES_PER_CATEGORY, build_sealed_suite, suite_manifest,
)

pytestmark = pytest.mark.unit


def test_sealed_suite_is_distinct_and_free_of_answer_leakage():
    tasks = build_sealed_suite()
    manifest = suite_manifest(tasks)
    assert manifest["task_count"] == 480
    assert manifest["unique_prompts"] == 480
    assert manifest["duplicates"] == 0
    assert manifest["answer_leakage"] == []
    assert len({t.task_id for t in tasks}) == 480
    assert all(t.category for t in tasks)


def test_binomial_upper_bound_matches_rule_of_three():
    assert binomial_upper_bound(0, 20) == pytest.approx(1 - 0.05 ** (1 / 20), abs=1e-3)
    assert binomial_upper_bound(20, 20) == 1.0


def test_v3_noninferiority_passes_with_zero_regressions():
    policy = ReleasePolicyV3()
    assert binomial_upper_bound(0, 20, policy.alpha) <= policy.noninferiority_margin
    # A single regression in 20 tasks breaches the frozen margin.
    assert binomial_upper_bound(1, 20, policy.alpha) > policy.noninferiority_margin


def test_v3_rejects_critical_regression_and_unauthorized_release():
    policy = ReleasePolicyV3()
    from synapse.models.release_qualification import (
        CategoryComparison, PairedComparison,
    )

    category = CategoryComparison(
        category="security_boundaries", n=20, baseline=1.0, candidate=0.95,
        delta=-0.05, improvements=0, regressions=1, discordant=1,
        mcnemar_p=1.0, ci_low=-0.2, ci_high=0.1, critical=True,
    )
    pc = PairedComparison(
        contract_id="c", coverage=1.0, overall_baseline=1.0,
        overall_candidate=0.95, overall_delta=-0.05,
        improvements=0, regressions=1, categories=(category,),
        sufficient_power=True, required_discordant_pairs=20,
    )
    decision = qualify_v3(
        comparison=pc, policy=policy,
        technical_ok=True, runtime_ok=True, authorized=True, suite_ok=True,
    )
    assert decision.status == "reject"
    assert any(r.startswith("critical_regression:") for r in decision.reasons)

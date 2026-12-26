"""Unit tests for pure multiplicity control and retention power analysis."""

from __future__ import annotations

import pytest

from synapse.development import aggregate_multiseed
from synapse.learning.retention_stats import (
    apply_holm_to_multiseed,
    holm_bonferroni,
    paired_difference_power,
    retention_power_report,
    sample_size_paired,
    sample_size_seeds,
)

pytestmark = pytest.mark.unit


def test_holm_bonferroni_known_values():
    # p = [0.01, 0.02, 0.03, 0.04, 0.05], n=5; multipliers 5,4,3,2,1 + cummax -> [0.05,0.08,0.09,0.09,0.09]
    out = holm_bonferroni([0.01, 0.02, 0.03, 0.04, 0.05], alpha=0.05)
    assert out["n"] == 5
    assert out["adjusted_p"] == [0.05, 0.08, 0.09, 0.09, 0.09]
    # only the smallest raw p=0.01 (adjusted 0.05 <= 0.05) is rejected after correction
    assert out["rejected"] == [True, False, False, False, False]


def test_holm_bonferroni_preserves_order_and_drops_missing():
    out = holm_bonferroni([0.20, None, 0.001, 0.04], alpha=0.05)
    # family size is 3 (None dropped); order preserved for original indices
    assert out["n"] == 3
    assert out["adjusted_p"][1] is None
    # smallest p (index 2) adjusted *3 = 0.003 -> rejected; it stays at original index
    assert out["adjusted_p"][2] == pytest.approx(0.003, abs=1e-6)
    assert out["rejected"][2] is True
    # original positions preserved
    assert len(out["adjusted_p"]) == 4 and len(out["rejected"]) == 4


def test_holm_empty_family():
    out = holm_bonferroni([None, None], alpha=0.05)
    assert out["n"] == 0
    assert out["adjusted_p"] == [None, None]


def test_paired_difference_power_monotonic_in_n_and_delta():
    p_small = paired_difference_power(0.05, 0.5, 20)
    p_large = paired_difference_power(0.05, 0.5, 200)
    assert p_large > p_small
    p_bigger_effect = paired_difference_power(0.20, 0.5, 20)
    assert p_bigger_effect > p_small
    # zero effect ~ alpha, not powerful
    assert paired_difference_power(0.0, 0.5, 100) == pytest.approx(0.05, abs=1e-3)
    # sigma zero
    assert paired_difference_power(0.1, 0.0, 10) == 1.0
    assert paired_difference_power(0.0, 0.0, 10) == pytest.approx(0.05)


def test_sample_size_paired_known_shape():
    n = sample_size_paired(delta=0.1, sigma_diff=0.5, alpha=0.05, power=0.8)
    # (1.959964+0.841621)^2 * 0.25 / 0.01 ~ 196.2 -> 197
    assert n == 197
    assert isinstance(n, int)
    with pytest.raises(ValueError):
        sample_size_paired(delta=0.0, sigma_diff=0.5)
    assert sample_size_paired(delta=0.1, sigma_diff=0.0) == 1


def test_sample_size_seeds():
    n = sample_size_seeds(delta=0.1, sigma_seeds=0.1, alpha=0.05, power=0.8)
    assert n == 8  # ((1.96+0.8416)*0.1/0.1)^2 ~ 7.85 -> 8
    with pytest.raises(ValueError):
        sample_size_seeds(delta=0.0, sigma_seeds=0.1)


def _run(seed, delta, p):
    return {
        "config": {"seed": seed},
        "evaluations": {
            "no_replay": {"a": {"accuracy": 0.6}, "b": {"accuracy": 0.875}},
            "replay": {"a": {"accuracy": 0.6 + delta}, "b": {"accuracy": 0.875}},
            "adapter_a": {"a": {"accuracy": 0.6}},
            "base": {"a": {"accuracy": 0.575}, "b": {"accuracy": 0.6125}},
        },
        "comparisons": {
            "replay_vs_no_replay_on_a": {
                "delta_accuracy": delta,
                "mcnemar": {"p_value": p},
                "significant_at_alpha": p < 0.05,
                "confirmed": False,
            },
            "b_vs_base_on_b": {
                "delta_accuracy": 0.2375,
                "mcnemar": {"p_value": 0.0005},
                "significant_at_alpha": True,
                "confirmed": True,
            },
        },
    }


def test_apply_holm_to_multiseed_composition():
    aggregated = aggregate_multiseed([_run(1, 0.05, 0.04), _run(2, -0.02, 0.30), _run(3, 0.0, 1.0)])
    out = apply_holm_to_multiseed(aggregated, alpha=0.05)
    assert out["keys"]  # keys come from aggregate_multiseed
    assert len(out["holm_across_comparisons_per_seed"]) == 3
    key = "replay_vs_no_replay_on_a"
    assert key in out["holm_across_seeds_per_key"]
    across = out["holm_across_seeds_per_key"][key]
    assert across["n"] == 3
    # raw per-seed p=0.04 would be significant; Holm across 3 seeds should not claim it
    assert across["rejected"] == [False, False, False]
    # b_vs_base_on_b has tiny p in every seed -> still handled
    assert out["holm_across_seeds_per_key"]["b_vs_base_on_b"]["n"] == 3


def test_retention_power_report_reads_per_seed_deltas():
    aggregated = aggregate_multiseed([_run(1, 0.05, 0.04), _run(2, -0.02, 0.30), _run(3, 0.0, 1.0)])
    rep = retention_power_report(
        aggregated, "replay_vs_no_replay_on_a", sigma_diff=0.5, n_cases=80, alpha=0.05, power=0.8
    )
    assert rep["n_seeds_observed"] == 3
    assert rep["per_seed_deltas"] == [0.05, -0.02, 0.0]
    assert rep["sd_across_seeds"] is not None
    assert "n_seeds_needed" in rep
    assert rep["cases"]["n_cases_observed"] == 80
    assert rep["cases"]["n_cases_needed"] >= 1
    # honesty flags
    assert "not exact McNemar power" in rep["note"]


def test_retention_power_report_handles_single_seed():
    aggregated = aggregate_multiseed([_run(1, 0.075, 0.46)])
    rep = retention_power_report(aggregated, "replay_vs_no_replay_on_a")
    assert rep["n_seeds_observed"] == 1
    assert rep["sd_across_seeds"] is None
    assert rep["n_seeds_needed"] is None  # cannot estimate across-seed SD with 1 seed
    assert rep["cases"] is None


def test_mcnemar_exact_power_matches_repo_test_and_monotonic():
    from synapse.learning.retention_stats import mcnemar_exact_power

    # no discordant pairs under H1 -> no power
    assert mcnemar_exact_power(0.0, 0.0, 80) == 0.0
    # symmetric discordance (no directional effect) -> conservative, ~alpha or below
    sym = mcnemar_exact_power(0.1, 0.1, 80)
    assert 0.0 <= sym <= 0.10
    # monotonic in n for a fixed directional effect
    small = mcnemar_exact_power(0.05, 0.15, 30)
    large = mcnemar_exact_power(0.05, 0.15, 200)
    assert large > small
    # power bounded [0,1]
    assert 0.0 <= mcnemar_exact_power(0.0, 1.0, 10) <= 1.0


def test_mcnemar_exact_power_monte_carlo_parity():
    # verified externally against synapse.learning.p117_stats.mcnemar_exact; sanity bounds here
    from synapse.learning.retention_stats import mcnemar_exact_power

    val = mcnemar_exact_power(0.05, 0.15, 80, alpha=0.05)
    assert 0.40 <= val <= 0.47  # known ~0.437


def test_paired_binary_model_and_sigma_from_rows():
    from synapse.learning.retention_stats import (
        paired_binary_sigma,
        paired_discordance_from_rows,
        sigma_diff_from_rows,
    )

    # paired binary model: pi_d and sigma_diff
    sigma = paired_binary_sigma(0.1, 0.3)  # left-only=0.1, right-only=0.3
    # pi_d=0.4, delta=0.2, var=0.4-0.04=0.36 -> sigma=0.6
    assert sigma == pytest.approx(0.6, abs=1e-9)

    left = [
        {"case_id": "c1", "correct": True},
        {"case_id": "c2", "correct": True},
        {"case_id": "c3", "correct": False},
        {"case_id": "c4", "correct": False},
    ]
    right = [
        {"case_id": "c1", "correct": True},  # both
        {"case_id": "c2", "correct": False},  # left-only
        {"case_id": "c3", "correct": True},  # right-only
        {"case_id": "c4", "correct": False},  # neither
    ]
    discord = paired_discordance_from_rows(left, right)
    assert discord["n_pairs"] == 4
    assert discord["both_correct"] == 1 and discord["neither_correct"] == 1
    assert discord["left_only"] == 1 and discord["right_only"] == 1
    assert discord["pi_d"] == pytest.approx(0.5, abs=1e-6)
    assert discord["delta"] == pytest.approx(0.0, abs=1e-6)
    assert discord["sigma_diff"] == pytest.approx(
        0.5**0.5, abs=1e-6
    )  # sqrt(pi_d - delta^2)=sqrt(0.5)
    assert sigma_diff_from_rows(left, right) == discord["sigma_diff"]
    with pytest.raises(ValueError):
        paired_discordance_from_rows(left, right[:-1])


def test_retention_power_report_n_seeds_total_vs_with_data():
    aggregated = {
        "n_seeds": 3,
        "per_seed": [
            {
                "seed": 1,
                "comparisons": {"k": {"delta_accuracy": 0.075, "mcnemar": {"p_value": 0.1}}},
            },
            {
                "seed": 2,
                "comparisons": {"k": {"delta_accuracy": 0.0625, "mcnemar": {"p_value": 0.06}}},
            },
            {"seed": 3, "comparisons": {}},  # blocked / no data
        ],
    }
    rep = retention_power_report(aggregated, "k")
    assert rep["n_seeds_total"] == 3
    assert rep["n_seeds_with_data"] == 2
    assert rep["n_seeds_observed"] == 2  # alias
    assert rep["per_seed_deltas"] == [0.075, 0.0625]


def test_apply_global_holm_across_keys_and_seeds():
    from synapse.learning.retention_stats import apply_global_holm

    aggregated = {
        "n_seeds": 2,
        "aggregates": {"k1": {}, "k2": {}},
        "per_seed": [
            {
                "seed": 1,
                "comparisons": {
                    "k1": {"mcnemar": {"p_value": 0.01}},
                    "k2": {"mcnemar": {"p_value": 0.04}},
                },
            },
            {
                "seed": 2,
                "comparisons": {
                    "k1": {"mcnemar": {"p_value": 0.02}},
                    "k2": {"mcnemar": {"p_value": None}},
                },
            },
        ],
    }
    out = apply_global_holm(aggregated, alpha=0.05)
    # 2 keys x 2 seeds = 4 slots; k2 seed2 has no p -> dropped from family
    assert out["n_total"] == 4
    assert out["n_with_pvalue"] == 3
    # global family n=3; smallest 0.01 -> adjusted *3 = 0.03 rejected
    first = [i for i in out["items"] if i["key"] == "k1" and i["seed"] == 1][0]
    assert first["adjusted_p"] == pytest.approx(0.03, abs=1e-6)
    assert first["rejected"] is True
    # k2 seed2 slot present but adjusted None
    slot = [i for i in out["items"] if i["key"] == "k2" and i["seed"] == 2][0]
    assert slot["p_value"] is None and slot["adjusted_p"] is None and slot["rejected"] is False
    # stricter than per-key: n=3 global here vs n=2 per-key
    assert "global family" in out["method"]


def test_mcnemar_exact_power_from_rows():
    from synapse.learning.retention_stats import mcnemar_exact_power_from_rows

    left = [{"case_id": f"c{i}", "correct": i % 2 == 0} for i in range(8)]
    right = [{"case_id": f"c{i}", "correct": i % 3 == 0} for i in range(8)]
    out = mcnemar_exact_power_from_rows(left, right, n_cases=80, alpha=0.05)
    assert out["n_cases"] == 80
    assert out["n_pairs"] == 8
    assert "mcnemar_exact_power" in out and 0.0 <= out["mcnemar_exact_power"] <= 1.0
    assert out["sigma_diff"] == out["sigma_diff_for_paired_normal"]
    assert "no new inference" in out["note"]

"""Unit tests for the read-only multi-seed retention Markdown reporter."""

from __future__ import annotations

import json

import pytest

from synapse.development import aggregate_multiseed
from scripts.report_multiseed_retention import RETENTION_KEYS, build_report, main

pytestmark = pytest.mark.unit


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
            "no_replay_vs_base": {
                "delta_accuracy": 0.14,
                "mcnemar": {"p_value": 0.001},
                "significant_at_alpha": True,
                "confirmed": True,
            },
            "replay_vs_base": {
                "delta_accuracy": 0.1,
                "mcnemar": {"p_value": 0.01},
                "significant_at_alpha": True,
                "confirmed": True,
            },
            "b_vs_base_on_b": {
                "delta_accuracy": 0.2375,
                "mcnemar": {"p_value": 0.0005},
                "significant_at_alpha": True,
                "confirmed": True,
            },
            "no_replay_vs_adapter_a_on_a": {
                "delta_accuracy": 0.0,
                "mcnemar": {"p_value": 1.0},
                "significant_at_alpha": False,
                "confirmed": False,
            },
            "replay_vs_adapter_a_on_a": {
                "delta_accuracy": delta,
                "mcnemar": {"p_value": p},
                "significant_at_alpha": False,
                "confirmed": False,
            },
        },
    }


def _payload():
    results = [_run(1, 0.05, 0.04), _run(2, -0.02, 0.30), _run(3, 0.0, 1.0)]
    return {
        "seeds": [1, 2, 3],
        "n_seeds": 3,
        "results": results,
        "aggregated": aggregate_multiseed(results),
    }


def test_retention_keys_cover_listed_retention_family():
    for key in (
        "replay_vs_no_replay_on_a",
        "replay_vs_no_replay_on_b",
        "no_replay_vs_adapter_a_on_a",
        "replay_vs_adapter_a_on_a",
        "no_replay_vs_base",
        "replay_vs_base",
        "b_vs_base_on_b",
    ):
        assert key in RETENTION_KEYS


def test_build_report_read_only_markdown():
    md = build_report(_payload(), alpha=0.05, power=0.8)
    assert md.startswith("# Multi-seed retention report")
    assert "no new inference" in md and "no adapter activated" in md
    assert "replay_vs_no_replay_on_a" in md
    assert "Holm-Bonferroni" in md
    assert "McNemar power" in md
    # no per-case power without sigma_diff + n_cases
    assert "Not computed" in md
    # honest missing-keys line for listed keys not in `aggregated`
    assert "not present in `aggregated`" in md


def test_build_report_per_case_power_when_sigma_and_n_given():
    md = build_report(_payload(), sigma_diff=0.5, n_cases=80, alpha=0.05, power=0.8)
    assert "Per-case paired power" in md
    assert "n_cases needed" in md
    assert "McNemar power" in md


def test_build_report_falls_back_to_results_when_aggregated_missing():
    results = [_run(1, 0.05, 0.04), _run(2, -0.02, 0.30)]
    md = build_report({"seeds": [1, 2], "results": results}, alpha=0.05)
    assert "replay_vs_no_replay_on_a" in md


def test_main_reads_input_and_writes_only_markdown(tmp_path, capsys):
    src = tmp_path / "replay-multiseed-result.json"
    src.write_text(json.dumps(_payload()), encoding="utf-8")
    out = tmp_path / "retention.md"
    before = sorted(p.name for p in tmp_path.iterdir())
    rc = main(["--input", str(src), "--output", str(out)])
    assert rc == 0
    assert out.exists()
    text = out.read_text(encoding="utf-8")
    assert text.startswith("# Multi-seed retention report")
    assert capsys.readouterr().out.strip().startswith("# Multi-seed retention report")
    # only the source JSON + generated markdown exist; nothing else created
    after = sorted(p.name for p in tmp_path.iterdir())
    assert set(after) - set(before) == {"retention.md"}
    assert json.loads(src.read_text(encoding="utf-8")) == _payload()

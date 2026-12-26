import math

import pytest

from synapse.neural_core.config import TINY_CORE_CONFIG
from synapse.neural_core.continual import (
    ContinualBatcher,
    ContinualProtocol,
    paired_signflip_test,
    run_continual_arm,
    summarise_continual_runs,
)


def _protocol(**overrides):
    values = dict(
        steps_per_task=3,
        batch_size=6,
        replay_fraction=0.5,
        eval_examples=4,
        device="cpu",
        logit_every=1,
    )
    values.update(overrides)
    return ContinualProtocol(**values)


def test_protocol_validation_and_pad_length():
    protocol = _protocol()
    assert protocol.total_steps == 9
    assert protocol.pad_to == 27
    with pytest.raises(ValueError):
        ContinualProtocol(tasks=("copy", "copy", "mqar"))
    with pytest.raises(ValueError):
        ContinualProtocol(tasks=("copy", "mqar", "unknown"))
    with pytest.raises(ValueError):
        ContinualProtocol(replay_fraction=1.0)


def test_batcher_patterns_exposure_and_determinism():
    protocol = _protocol(steps_per_task=4, batch_size=6)
    sequential = ContinualBatcher("sequential", protocol, seed=5)
    joint = ContinualBatcher("joint", protocol, seed=5)
    replay = ContinualBatcher("replay", protocol, seed=5)
    assert sequential.total_exposure == {
        "modular_arithmetic": 24,
        "copy": 24,
        "associative_recall": 24,
    }
    assert joint.total_exposure == {
        "modular_arithmetic": 24,
        "copy": 24,
        "associative_recall": 24,
    }
    assert replay.total_exposure["modular_arithmetic"] > 24
    assert replay.total_exposure["copy"] > 0
    # First phase is pure current task for sequential and replay.
    assert set(sequential.patterns[0]) == {"modular_arithmetic"}
    assert set(replay.patterns[0]) == {"modular_arithmetic"}
    # Replay phases mix current and previous tasks.
    assert set(replay.patterns[4]) == {"modular_arithmetic", "copy"}
    assert set(replay.patterns[8]) == {
        "modular_arithmetic",
        "copy",
        "associative_recall",
    }
    assert all(len(pattern) == 6 for pattern in replay.patterns)
    batch = replay.batch(8)
    assert batch["input_ids"].shape == (6, 27)
    assert batch["attention_mask"].shape == (6, 27)
    again = replay.batch(8)
    assert (batch["input_ids"] == again["input_ids"]).all()
    assert (batch["labels"] == again["labels"]).all()
    other = ContinualBatcher("replay", protocol, seed=6)
    different = other.batch(8)
    assert not (batch["input_ids"][:, :7] == different["input_ids"][:, :7]).all()
    with pytest.raises(ValueError):
        replay.batch(protocol.total_steps)


def test_paired_signflip_test_exact_sanity():
    zero = paired_signflip_test([0.0, 0.0, 0.0])
    assert zero["p_value_exact"] == 1.0
    positive = paired_signflip_test([1.0, 2.0, 3.0])
    assert positive["mean_diff"] == 2.0
    assert positive["p_value_exact"] == pytest.approx(0.25)
    assert positive["min_two_sided_p"] == pytest.approx(0.25)
    empty = paired_signflip_test([])
    assert empty["n"] == 0 and empty["mean_diff"] is None


def test_tiny_continual_arms_produce_phase_matrix_and_summary(tmp_path):
    protocol = _protocol(steps_per_task=2, batch_size=6, eval_examples=4)
    runs = []
    for arm in ("sequential", "replay"):
        result = run_continual_arm(
            arm,
            protocol,
            seed=123,
            output_dir=tmp_path / arm,
            model_config=TINY_CORE_CONFIG,
        )
        assert result["status"] == "completed"
        assert result["arm"] == arm
        assert len(result["matrix"]["accuracy_rows"]) == 4
        assert len(result["matrix"]["accuracy_rows"][0]) == 3
        assert result["matrix"]["boundary_steps"] == [0, 2, 4, 6]
        assert math.isfinite(result["metrics"]["average_accuracy"])
        assert math.isfinite(result["metrics"]["forgetting"])
        assert math.isfinite(result["metrics"]["retention"])
        assert result["learning_efficiency"]["optimizer_steps"] == 6
        assert result["learning_efficiency"]["total_input_tokens_all_arms_equal"] == 6 * 6 * 27
        assert result["checkpoint"]["sha256"]
        assert len(result["history"]) == 6
        runs.append(result)
    summary = summarise_continual_runs(runs)
    assert set(summary["aggregated"]) == {"sequential", "replay"}
    assert summary["aggregated"]["sequential"]["n_seeds"] == 1
    comparison_key = (
        "sequential_minus_replay"
        if "sequential_minus_replay" in summary["paired_comparisons"]
        else "replay_minus_sequential"
    )
    assert comparison_key in summary["paired_comparisons"]
    for metric in ("average_accuracy", "forgetting", "retention", "final_mean_ce"):
        assert metric in summary["paired_comparisons"][comparison_key]

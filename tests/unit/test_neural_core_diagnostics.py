"""Tests for the Phase 10 P1 training diagnostics script.

These tests check the diagnostic implementations (overfit, baselines, finite
difference gradient check, reference parity and reproducibility). They do not
claim intelligence, retention or generalization; diagnostics only.
"""

from __future__ import annotations

import importlib.util
import json
import math
import shutil
import tempfile
from pathlib import Path

import pytest

torch = pytest.importorskip("torch")

from synapse.neural_core.config import CoreConfig  # noqa: E402
from synapse.neural_core.growth import _collate  # noqa: E402
from synapse.neural_core.model import SynapseHybridCore  # noqa: E402
from synapse.neural_core.tokenizer import VOCAB_SIZE, ByteTokenizer  # noqa: E402

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "neural_core_diagnostics.py"


def _load_diagnostics():
    spec = importlib.util.spec_from_file_location("neural_core_diagnostics", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def diagnostics():
    return _load_diagnostics()


def _tiny_config() -> CoreConfig:
    return CoreConfig(
        dim=16,
        layers=2,
        heads=2,
        max_seq_len=32,
        experts=2,
        expert_hidden=24,
        top_k=1,
    )


def test_single_batch_overfit_reaches_ce_below_uniform(diagnostics):
    result = diagnostics.single_batch_overfit(_tiny_config(), steps=25, lr=5e-3, seed=42)
    assert result["all_finite"] is True
    assert len(result["losses"]) == 25
    assert result["initial_lm_loss"] >= result["uniform_reference"] - 0.25
    assert result["final_lm_loss"] < result["uniform_reference"]
    assert result["final_lm_loss"] < result["initial_lm_loss"] - 1.0
    assert result["loss_reduction"] > 1.0
    assert result["parameter_count"] > 0


def test_uniform_baseline_equals_ln_vocab_size():
    diagnostics = _load_diagnostics()
    result = diagnostics.random_uniform_baseline(VOCAB_SIZE)
    assert result["uniform_cross_entropy_analytic"] == pytest.approx(math.log(VOCAB_SIZE), abs=1e-6)
    assert result["uniform_cross_entropy_measured"] == pytest.approx(math.log(VOCAB_SIZE), abs=1e-5)
    with pytest.raises(ValueError):
        diagnostics.random_uniform_baseline(1)


def test_unigram_baseline_is_finite_and_not_better_than_data(diagnostics):
    train = ["abracadabra " * 8, "the single gate " * 8]
    held_out = ["abracadabra the single gate"]
    result = diagnostics.unigram_baseline(train, held_out)
    assert math.isfinite(result["unigram_cross_entropy"])
    assert result["train_bytes"] > 0
    assert result["eval_bytes"] == len(held_out[0].encode("utf-8"))
    assert result["uniform_cross_entropy"] == pytest.approx(math.log(VOCAB_SIZE), abs=1e-6)

    # Independent reference: Laplace-smoothed byte unigram NLL on identical
    # train/eval text must equal the hand-computed value, and be <= uniform.
    same = diagnostics.unigram_baseline(train, train)
    counts: dict[int, int] = {}
    byte_count = 0
    for text in train:
        for byte in text.encode("utf-8"):
            counts[byte] = counts.get(byte, 0) + 1
            byte_count += 1
    denominator = byte_count + 256.0
    manual_nll = 0.0
    for text in train:
        for byte in text.encode("utf-8"):
            manual_nll -= math.log((counts.get(byte, 0) + 1.0) / denominator)
    manual = manual_nll / byte_count
    assert same["unigram_cross_entropy"] == pytest.approx(manual, abs=1e-6)
    assert same["unigram_cross_entropy"] <= same["uniform_cross_entropy"] + 1e-9

    with pytest.raises(ValueError):
        diagnostics.unigram_baseline([], ["x"])


def test_gradient_check_matches_finite_differences(diagnostics):
    tokenizer = ByteTokenizer()
    texts = [
        "User: Explain feature 0\nAssistant: Feature 0 uses the single gate.",
        "User: Explain feature 1\nAssistant: Feature 1 uses the single gate.",
    ]
    items = diagnostics._make_items(texts, tokenizer, 32)
    batch = _collate(items)
    torch.manual_seed(42)
    model = SynapseHybridCore(_tiny_config())
    model.eval()
    result = diagnostics.gradient_check(model, batch)
    assert result["gradient_check_ok"] is True
    assert math.isfinite(result["analytic_grad"])
    assert math.isfinite(result["numerical_grad"])
    assert result["relative_error"] < 0.1
    assert result["abs_error"] == pytest.approx(
        abs(result["analytic_grad"] - result["numerical_grad"]), abs=1e-12
    )


def test_fp64_gradient_validation_and_accuracy_null_explain_historical_observations(diagnostics):
    tokenizer = ByteTokenizer()
    texts = [
        "User: Explain feature 0\nAssistant: Feature 0 uses the single gate.",
        "User: Explain feature 1\nAssistant: Feature 1 uses the single gate.",
    ]
    batch = _collate(diagnostics._make_items(texts, tokenizer, 32))
    torch.manual_seed(42)
    model = SynapseHybridCore(_tiny_config())
    model.eval()
    fp64 = diagnostics.fp64_gradient_check(
        model, batch, eps_values=(1e-3, 1e-4, 1e-5), gradient="lm_loss"
    )
    assert fp64["all_ok"] is True
    assert fp64["max_best_relative_error"] <= 1e-6
    assert len(fp64["eps_values"]) == 3
    total = diagnostics.fp64_gradient_check(
        model,
        batch,
        eps_values=(1e-3, 1e-4),
        gradient="loss",
        exclude_parameters=("token_embedding.weight",),
    )
    assert total["all_ok"] is True
    assert total["excluded_parameters"] == ["token_embedding.weight"]
    fp32 = diagnostics.fp32_single_element_check(model, batch, eps=1e-3)
    assert fp32["dtype"] == "float32"
    assert fp32["relative_error"] > 10 * fp64["max_best_relative_error"]

    alignment = diagnostics.accuracy_alignment_diagnostic(model, batch)
    assert alignment["alignment_correct"] is True
    assert alignment["manual_loop_agrees"] is True
    assert alignment["positions"] > 0
    assert alignment["uniform_null"]["vocab_size"] == VOCAB_SIZE
    historical = diagnostics.uniform_accuracy_null(vocab_size=259, positions=189, correct=0)
    assert historical["expected_correct"] == pytest.approx(189 / 259, abs=1e-12)
    assert historical["zero_is_plausible_under_uniform"] is True


def test_reference_implementation_parity_on_fixed_seed(diagnostics):
    tokenizer = ByteTokenizer()
    texts = [
        "User: Explain feature 0\nAssistant: Feature 0 uses the single gate.",
        "User: Explain feature 1\nAssistant: Feature 1 uses the single gate.",
    ]
    items = diagnostics._make_items(texts, tokenizer, 32)
    batch = _collate(items)
    # Include a rejected (lm_weight=0) row to verify masking parity too.
    batch["lm_weight"] = torch.tensor([1.0, 0.0])
    torch.manual_seed(42)
    model = SynapseHybridCore(_tiny_config())
    model.eval()
    result = diagnostics.reference_implementation_parity(model, batch)
    assert result["parity_ok"] is True
    assert result["max_abs_diff"] <= result["tolerance"]
    assert result["max_abs_diff"] < 1e-5
    assert result["model_lm_loss"] > 0.0


def test_loss_curve_is_reproducible_across_workspaces(diagnostics):
    config = _tiny_config()
    first = diagnostics.single_batch_overfit(config, steps=6, lr=5e-3, seed=42)
    second = diagnostics.single_batch_overfit(config, steps=6, lr=5e-3, seed=42)
    assert first["losses"] == second["losses"]
    assert first["final_lm_loss"] == second["final_lm_loss"]

    tiny_first = diagnostics.tiny_dataset_overfit(config, steps=6, lr=5e-3, seed=7)
    tiny_second = diagnostics.tiny_dataset_overfit(config, steps=6, lr=5e-3, seed=7)
    assert tiny_first["losses"] == tiny_second["losses"]


def test_diagnostics_cli_writes_outside_repo_and_rejects_repo_path(tmp_path, diagnostics, capsys):
    repo_root = Path(__file__).resolve().parents[2]
    rejected = diagnostics.main(["--output-dir", str(repo_root / "forbidden-diag")])
    assert rejected == 2
    assert "должен быть вне репозитория" in capsys.readouterr().err
    assert not (repo_root / "forbidden-diag").exists()

    # pytest's configured basetemp is repo-local, but the diagnostics CLI
    # deliberately refuses to write inside the repository; use an external
    # temp directory for the success path.
    output_dir = Path(tempfile.mkdtemp(prefix="synapse-diag-test-"))
    try:
        code = diagnostics.main(
            [
                "--output-dir",
                str(output_dir),
                "--steps",
                "5",
                "--learning-rate",
                "0.005",
                "--seed",
                "42",
            ]
        )
        assert code == 0
        payload = json.loads((output_dir / "diagnostics.json").read_text(encoding="utf-8"))
        assert payload["status"] == "completed"
        assert payload["protocol_version"] == "1.0"
        assert payload["random_uniform_baseline"]["uniform_cross_entropy_analytic"] == pytest.approx(
            math.log(VOCAB_SIZE), abs=1e-6
        )
        assert payload["reference_implementation_parity"]["parity_ok"] is True
        assert payload["gradient_check"]["gradient_check_ok"] is True
        assert payload["gradient_validation"]["fp64_lm_loss"]["all_ok"] is True
        assert payload["gradient_validation"]["fp64_lm_loss"]["max_best_relative_error"] <= 1e-6
        assert (
            payload["gradient_validation"]["fp64_total_loss_excluding_tied_embedding"]["all_ok"]
            is True
        )
        assert payload["accuracy_alignment"]["alignment_correct"] is True
        assert payload["accuracy_alignment"]["manual_loop_agrees"] is True
        assert payload["historical_zero_accuracy_null"]["p_zero_correct"] > 0.45
        assert payload["single_batch_overfit"]["steps"] == 5
        assert len(payload["single_batch_overfit"]["losses"]) == 5
        assert (
            (output_dir / "single_batch_loss.svg")
            .read_text(encoding="utf-8")
            .startswith('<?xml version="1.0"')
        )
        assert (output_dir / "tiny_dataset_loss.svg").stat().st_size > 0
    finally:
        shutil.rmtree(output_dir, ignore_errors=True)

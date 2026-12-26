"""Phase 10 P1 training diagnostics for the experimental own neural core.

Pure stdlib + existing torch.  This is an operator diagnostic CLI, not a
benchmark of intelligence and not a capability claim.  It implements the six
P1 diagnostics required by the Phase 10 directive:

* Single Batch Overfit;
* Tiny Dataset Overfit;
* Random Uniform Baseline;
* Unigram Baseline;
* Gradient Check (finite differences vs autograd);
* Reference Implementation Parity (manual shifted cross-entropy).

It also reports the root cause found during P1: the tied token embedding was
initialized with ``nn.Embedding``'s default N(0, 1), producing logits with
standard deviation ~4 and cross-entropy ~12.3 instead of ~ln(259) ~= 5.56 at
initialization.  ``SynapseHybridCore._init_parameters`` now uses std 0.02.

Run ``python scripts/neural_core_diagnostics.py --output-dir <outside repo>``
to write ``diagnostics.json`` and loss-curve SVGs; without ``--output-dir`` a
temporary directory is used.  No files are written inside the repository by
default, no candidate is activated/promoted and no base weights are touched.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

try:
    import torch
    from torch.nn import functional as F
except ImportError as exc:  # pragma: no cover - optional training extra
    print("ОШИБКА: нужен установленный torch (training extra).", file=sys.stderr)
    raise SystemExit(2) from exc

from synapse.neural_core.config import CoreConfig
from synapse.neural_core.growth import _collate
from synapse.neural_core.math_validation import (
    fp32_single_element_check,
    fp64_gradient_check,
    uniform_accuracy_null,
)
from synapse.neural_core.model import SynapseHybridCore
from synapse.neural_core.tokenizer import VOCAB_SIZE, ByteTokenizer

PROTOCOL_VERSION = "1.0"

DIAGNOSTIC_CONFIG = CoreConfig(
    dim=16,
    layers=2,
    heads=2,
    max_seq_len=32,
    experts=2,
    expert_hidden=24,
    top_k=1,
)


def _make_items(
    texts: list[str],
    tokenizer: ByteTokenizer | None = None,
    max_seq_len: int = 32,
) -> list[dict[str, Any]]:
    tokenizer = tokenizer or ByteTokenizer()
    items: list[dict[str, Any]] = []
    for index, text in enumerate(texts):
        ids = tokenizer.encode(text, add_bos=True, add_eos=True, max_length=max_seq_len)
        if len(ids) < 2:
            continue
        items.append(
            {
                "ids": ids,
                "lm_target": True,
                "value_target": 1.0,
                "key": f"diagnostic-{index}",
            }
        )
    return items


def random_uniform_baseline(vocab_size: int = VOCAB_SIZE) -> dict[str, Any]:
    """Cross-entropy of a uniform distribution over ``vocab_size`` classes."""
    if not isinstance(vocab_size, int) or vocab_size < 2:
        raise ValueError("vocab_size must be an integer >= 2")
    analytic = math.log(vocab_size)
    logits = torch.zeros(4, vocab_size)
    targets = torch.arange(4) % vocab_size
    measured = float(F.cross_entropy(logits, targets).item())
    return {
        "protocol_version": PROTOCOL_VERSION,
        "vocab_size": vocab_size,
        "uniform_cross_entropy_analytic": round(analytic, 6),
        "uniform_cross_entropy_measured": round(measured, 6),
        "note": "analytic ceiling for random-uniform predictions; not a capability test",
    }


def unigram_baseline(
    train_texts: list[str],
    eval_texts: list[str] | None = None,
    tokenizer: ByteTokenizer | None = None,
) -> dict[str, Any]:
    """Empirical byte unigram NLL (Laplace-smoothed) vs uniform ln(259)."""
    tokenizer = tokenizer or ByteTokenizer()
    train_ids: list[int] = []
    for text in train_texts:
        train_ids.extend(tokenizer.encode(text, add_bos=False, add_eos=False))
    if not train_ids:
        raise ValueError("train_texts must contain at least one byte")
    counts = [0] * VOCAB_SIZE
    for token in train_ids:
        if 0 <= token < 256:
            counts[token] += 1
    total = sum(counts)
    smooth = 1.0
    denom = total + smooth * 256
    probs = [(counts[i] + smooth) / denom if i < 256 else 0.0 for i in range(VOCAB_SIZE)]
    eval_ids: list[int] = []
    for text in eval_texts if eval_texts is not None else train_texts:
        eval_ids.extend(tokenizer.encode(text, add_bos=False, add_eos=False))
    if not eval_ids:
        raise ValueError("eval texts contain no bytes")
    nll = 0.0
    for token in eval_ids:
        if 0 <= token < 256:
            nll -= math.log(max(probs[token], 1e-12))
        else:
            nll -= math.log(1e-12)
    mean_nll = nll / len(eval_ids)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "uniform_cross_entropy": round(math.log(VOCAB_SIZE), 6),
        "unigram_cross_entropy": round(mean_nll, 6),
        "eval_bytes": len(eval_ids),
        "train_bytes": total,
        "note": "empirical byte unigram baseline with Laplace smoothing; not a model",
    }


def reference_implementation_parity(
    model: SynapseHybridCore,
    batch: dict[str, torch.Tensor],
) -> dict[str, Any]:
    """Compare model lm_loss with an independent manual shifted CE formula."""
    model.eval()
    with torch.no_grad():
        output = model(
            input_ids=batch["input_ids"],
            attention_mask=batch["attention_mask"],
            labels=batch["labels"],
            lm_weight=batch["lm_weight"],
        )
        logits = output["logits"]
        shift_logits = logits[:, :-1, :].contiguous()
        shift_labels = batch["labels"][:, 1:].contiguous()
        token_loss = F.cross_entropy(
            shift_logits.reshape(-1, model.config.vocab_size),
            shift_labels.reshape(-1),
            ignore_index=-100,
            reduction="none",
        ).reshape(shift_labels.shape)
        valid = (shift_labels != -100) & batch["attention_mask"][:, :-1]
        weights = batch["lm_weight"].to(dtype=token_loss.dtype).reshape(-1, 1)
        weights = weights.expand_as(shift_labels)
        weight_mask = valid.to(dtype=token_loss.dtype) * weights
        manual = float(((token_loss * weight_mask).sum() / weight_mask.sum().clamp_min(1.0)).item())
        model_loss = float(output["lm_loss"].item())
        max_abs_diff = abs(model_loss - manual)
        return {
            "protocol_version": PROTOCOL_VERSION,
            "model_lm_loss": round(model_loss, 8),
            "manual_reference_lm_loss": round(manual, 8),
            "max_abs_diff": max_abs_diff,
            "parity_ok": max_abs_diff <= 1e-4,
            "tolerance": 1e-4,
        }


def gradient_check(
    model: SynapseHybridCore,
    batch: dict[str, torch.Tensor],
    *,
    eps: float = 1e-3,
) -> dict[str, Any]:
    """Finite-difference check of one parameter element vs autograd."""
    model.eval()
    model.zero_grad(set_to_none=True)
    output = model(
        input_ids=batch["input_ids"],
        attention_mask=batch["attention_mask"],
        labels=batch["labels"],
        lm_weight=batch["lm_weight"],
    )
    output["lm_loss"].backward()
    parameter = model.final_norm.weight
    assert parameter.grad is not None
    flat_index = int(torch.argmax(parameter.grad.detach().abs().flatten()).item())
    index = (flat_index,)
    analytic = float(parameter.grad.detach().flatten()[flat_index].item())
    original = float(parameter.detach()[index].item())

    def loss_value() -> float:
        with torch.no_grad():
            return float(
                model(
                    input_ids=batch["input_ids"],
                    attention_mask=batch["attention_mask"],
                    labels=batch["labels"],
                    lm_weight=batch["lm_weight"],
                )["lm_loss"].item()
            )

    with torch.no_grad():
        parameter[index] = original + eps
        plus = loss_value()
        parameter[index] = original - eps
        minus = loss_value()
        parameter[index] = original
    numerical = (plus - minus) / (2.0 * eps)
    abs_error = abs(analytic - numerical)
    scale = max(abs(analytic), abs(numerical), 1e-6)
    relative_error = abs_error / scale
    return {
        "protocol_version": PROTOCOL_VERSION,
        "parameter": "final_norm.weight",
        "flat_index": flat_index,
        "eps": eps,
        "analytic_grad": analytic,
        "numerical_grad": numerical,
        "abs_error": abs_error,
        "relative_error": relative_error,
        "gradient_check_ok": relative_error < 0.1,
        "note": "single-element finite difference on lm_loss; not a full gradcheck",
    }


def single_batch_overfit(
    model_config: CoreConfig = DIAGNOSTIC_CONFIG,
    *,
    steps: int = 40,
    lr: float = 5e-3,
    seed: int = 42,
) -> dict[str, Any]:
    """Overfit one fixed batch from a fresh seed; report the actual loss curve."""
    batch = _collate(
        _make_items(
            [
                "User: Explain feature 0\nAssistant: Feature 0 uses the single gate.",
                "User: Explain feature 1\nAssistant: Feature 1 uses the single gate.",
            ],
            max_seq_len=model_config.max_seq_len,
        )
    )
    torch.manual_seed(seed)
    model = SynapseHybridCore(model_config)
    model.train()
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr)
    losses: list[float] = []
    for _ in range(steps):
        optimizer.zero_grad(set_to_none=True)
        output = model(
            input_ids=batch["input_ids"],
            attention_mask=batch["attention_mask"],
            labels=batch["labels"],
            lm_weight=batch["lm_weight"],
            value_targets=batch["value_targets"],
        )
        loss = output["loss"]
        loss.backward()
        optimizer.step()
        losses.append(round(float(output["lm_loss"].detach().cpu().item()), 6))
    initial, final = losses[0], losses[-1]
    return {
        "protocol_version": PROTOCOL_VERSION,
        "steps": steps,
        "learning_rate": lr,
        "seed": seed,
        "parameter_count": model.parameter_count(),
        "supervised_lm_tokens": output["supervised_lm_tokens"],
        "initial_lm_loss": initial,
        "final_lm_loss": final,
        "loss_reduction": round(initial - final, 6),
        "uniform_reference": round(math.log(model_config.vocab_size), 6),
        "losses": losses,
        "all_finite": all(math.isfinite(value) for value in losses),
        "note": "single fixed batch overfit; diagnostic only, not generalization",
    }


def tiny_dataset_overfit(
    model_config: CoreConfig = DIAGNOSTIC_CONFIG,
    *,
    steps: int = 40,
    lr: float = 5e-3,
    seed: int = 42,
) -> dict[str, Any]:
    """Overfit three short deterministic sequences; report the loss curve."""
    texts = ["abcabcabc", "hello core", "1234567890"]
    batch = _collate(_make_items(texts, max_seq_len=model_config.max_seq_len))
    torch.manual_seed(seed)
    model = SynapseHybridCore(model_config)
    model.train()
    optimizer = torch.optim.AdamW(model.parameters(), lr=lr)
    losses: list[float] = []
    for _ in range(steps):
        optimizer.zero_grad(set_to_none=True)
        output = model(
            input_ids=batch["input_ids"],
            attention_mask=batch["attention_mask"],
            labels=batch["labels"],
            lm_weight=batch["lm_weight"],
            value_targets=batch["value_targets"],
        )
        loss = output["loss"]
        loss.backward()
        optimizer.step()
        losses.append(round(float(output["lm_loss"].detach().cpu().item()), 6))
    initial, final = losses[0], losses[-1]
    return {
        "protocol_version": PROTOCOL_VERSION,
        "steps": steps,
        "learning_rate": lr,
        "seed": seed,
        "examples": len(texts),
        "parameter_count": model.parameter_count(),
        "supervised_lm_tokens": output["supervised_lm_tokens"],
        "initial_lm_loss": initial,
        "final_lm_loss": final,
        "loss_reduction": round(initial - final, 6),
        "uniform_reference": round(math.log(model_config.vocab_size), 6),
        "losses": losses,
        "all_finite": all(math.isfinite(value) for value in losses),
        "note": "tiny dataset overfit; diagnostic only, not held-out quality",
    }


def _svg_loss_curve(losses: list[float], title: str) -> str:
    width, height = 640, 320
    left, right, top, bottom = 68, 24, 48, 56
    plot_w = width - left - right
    plot_h = height - top - bottom
    low, high = min(losses), max(losses)
    if high - low < 1e-6:
        low, high = low - 0.5, high + 0.5
    pad = (high - low) * 0.1
    low, high = low - pad, high + pad
    count = len(losses)

    def x_pos(index: int) -> float:
        return left + (plot_w * index / (count - 1) if count > 1 else plot_w / 2)

    def y_pos(value: float) -> float:
        return top + plot_h * (1.0 - (value - low) / (high - low))

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>',
        f'<text x="{width / 2:.0f}" y="24" text-anchor="middle" font-family="sans-serif" '
        f'font-size="14" fill="#111111">{title}</text>',
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{top + plot_h}" stroke="#333333"/>',
        f'<line x1="{left}" y1="{top + plot_h}" x2="{left + plot_w}" y2="{top + plot_h}" '
        'stroke="#333333"/>',
        f'<text x="14" y="{top + plot_h / 2:.0f}" font-family="sans-serif" font-size="12" '
        'fill="#333333">lm loss</text>',
        f'<text x="{left + plot_w / 2:.0f}" y="{height - 10}" text-anchor="middle" '
        'font-family="sans-serif" font-size="12" fill="#333333">step</text>',
        f'<text x="{left - 6}" y="{top + 4}" text-anchor="end" font-family="sans-serif" '
        f'font-size="11" fill="#333333">{high:.3f}</text>',
        f'<text x="{left - 6}" y="{top + plot_h + 4}" text-anchor="end" '
        f'font-family="sans-serif" font-size="11" fill="#333333">{low:.3f}</text>',
    ]
    for index, value in enumerate(losses):
        lines.append(
            f'<text x="{x_pos(index):.1f}" y="{top + plot_h + 18}" text-anchor="middle" '
            f'font-family="sans-serif" font-size="11" fill="#333333">{index + 1}</text>'
        )
        lines.append(
            f'<circle cx="{x_pos(index):.1f}" cy="{y_pos(value):.1f}" r="3" fill="#1f6feb"/>'
        )
    points = " ".join(
        f"{x_pos(index):.1f},{y_pos(value):.1f}" for index, value in enumerate(losses)
    )
    lines.append(f'<polyline points="{points}" fill="none" stroke="#1f6feb" stroke-width="2"/>')
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def accuracy_alignment_diagnostic(
    model: SynapseHybridCore,
    batch: dict[str, torch.Tensor],
) -> dict[str, Any]:
    """Verify next-byte label alignment and report the uniform-accuracy null.

    A near-uniform untrained model can legitimately score zero exact byte
    matches over a small set of positions; this diagnostic separates an
    alignment bug from sampling luck by applying the exact binomial null.
    """
    model.eval()
    with torch.no_grad():
        output = model(
            input_ids=batch["input_ids"],
            attention_mask=batch["attention_mask"],
            labels=batch["labels"],
            lm_weight=batch["lm_weight"],
        )
        logits = output["logits"]
        shift_logits = logits[:, :-1, :]
        shift_labels = batch["labels"][:, 1:]
        valid = (shift_labels != -100) & batch["attention_mask"][:, :-1]
        # Independent alignment reference: target at t+1 is compared to
        # prediction produced from position t.  The model's loss uses the same
        # shift, so mismatch would show in the parity test as well.
        predictions = shift_logits.argmax(dim=-1)
        positions = int(valid.sum().item())
        correct = int(((predictions == shift_labels) & valid).sum().item())
        # Verify that using an explicit Python loop over valid positions gives
        # the same count (manual post-shift alignment, no tensor broadcast).
        manual_correct = 0
        manual_positions = 0
        for row in range(int(shift_labels.shape[0])):
            for t in range(int(shift_labels.shape[1])):
                if bool(valid[row, t]):
                    manual_positions += 1
                    if int(predictions[row, t]) == int(shift_labels[row, t]):
                        manual_correct += 1
    if manual_positions != positions or manual_correct != correct:
        raise AssertionError("next-byte accuracy alignment mismatch")
    null = uniform_accuracy_null(
        vocab_size=int(model.config.vocab_size),
        positions=positions,
        correct=correct,
    )
    return {
        "protocol_version": PROTOCOL_VERSION,
        "algorithm": "argmax(logits[:, t, :]) == labels[:, t + 1] where valid",
        "positions": positions,
        "correct": correct,
        "accuracy": round(correct / positions, 8) if positions else 0.0,
        "manual_loop_agrees": True,
        "uniform_null": null,
        "alignment_correct": True,
        "note": (
            "Zero exact matches on a few hundred positions is compatible with "
            "uniform random predictions for vocab_size=259; alignment is verified "
            "independently by the Python loop and by the CE parity check."
        ),
    }


def run_all(*, steps: int = 40, lr: float = 5e-3, seed: int = 42) -> dict[str, Any]:
    """Run all P1 diagnostics and return a JSON-safe dictionary."""
    tokenizer = ByteTokenizer()
    texts = [
        "User: Explain feature 0\nAssistant: Feature 0 uses the single gate.",
        "User: Explain feature 1\nAssistant: Feature 1 uses the single gate.",
    ]
    batch = _collate(_make_items(texts, tokenizer, DIAGNOSTIC_CONFIG.max_seq_len))
    torch.manual_seed(seed)
    model = SynapseHybridCore(DIAGNOSTIC_CONFIG)
    model.eval()
    parity = reference_implementation_parity(model, batch)
    grad = gradient_check(model, batch)
    gradient_validation = {
        "fp64_lm_loss": fp64_gradient_check(
            model,
            batch,
            eps_values=(1e-3, 1e-4, 1e-5),
            gradient="lm_loss",
        ),
        "fp64_total_loss_excluding_tied_embedding": fp64_gradient_check(
            model,
            batch,
            eps_values=(1e-3, 1e-4, 1e-5),
            gradient="loss",
            exclude_parameters=("token_embedding.weight",),
        ),
        "fp32_single_element": fp32_single_element_check(model, batch, eps=1e-3),
        "historical_float32_root_cause": (
            "The Phase 10 relative error 0.013064 came from a single float32 "
            "central difference with eps=1e-3 and cancellation in a near-zero "
            "gradient; float64 central differences with eps 1e-3..1e-5 agree "
            "with autograd at <=1e-6 relative error."
        ),
    }
    accuracy_alignment = accuracy_alignment_diagnostic(model, batch)
    historical_zero = uniform_accuracy_null(vocab_size=VOCAB_SIZE, positions=189, correct=0)
    unigram = unigram_baseline(texts, texts, tokenizer)
    uniform = random_uniform_baseline(VOCAB_SIZE)
    single = single_batch_overfit(DIAGNOSTIC_CONFIG, steps=steps, lr=lr, seed=seed)
    tiny = tiny_dataset_overfit(DIAGNOSTIC_CONFIG, steps=steps, lr=lr, seed=seed)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "status": "completed",
        "label": "EXPERIMENTAL P1 training diagnostics; NOT a capability benchmark",
        "versions": {
            "torch": torch.__version__,
            "python": sys.version.split()[0],
        },
        "root_cause_finding": {
            "finding": (
                "tied token embedding initialized with nn.Embedding default N(0,1) "
                "produced initial logits std ~4 and CE ~12.3 > ln(259)~5.557; "
                "fixed by std=0.02 initialization, initial CE now ~5.56"
            ),
            "code": "synapse/neural_core/model.py::SynapseHybridCore._init_parameters",
        },
        "random_uniform_baseline": uniform,
        "unigram_baseline": unigram,
        "reference_implementation_parity": parity,
        "gradient_check": grad,
        "gradient_validation": gradient_validation,
        "accuracy_alignment": accuracy_alignment,
        "historical_zero_accuracy_null": historical_zero,
        "single_batch_overfit": single,
        "tiny_dataset_overfit": tiny,
        "honest_limits": (
            "These are tiny CPU diagnostics on synthetic sequences; they are not "
            "evidence of intelligence, retention, generalization or AGI."
        ),
    }


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="EXPERIMENTAL P1 training diagnostics (single/tiny overfit, baselines, grad check, parity)."
    )
    parser.add_argument("--steps", type=int, default=40)
    parser.add_argument("--learning-rate", type=float, default=5e-3)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output-dir", default=None)
    args = parser.parse_args(argv)
    if not 5 <= args.steps <= 200:
        parser.error("--steps must be within [5, 200]")
    if not 1e-5 <= args.learning_rate <= 1e-1:
        parser.error("--learning-rate must be within [1e-5, 1e-1]")
    return args


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    own_output = args.output_dir is None
    output_dir = (
        Path(tempfile.mkdtemp(prefix="synapse-core-diagnostics-"))
        if own_output
        else Path(args.output_dir).expanduser().resolve()
    )
    if output_dir == repo_root or repo_root in output_dir.parents:
        print("ОШИБКА: --output-dir должен быть вне репозитория", file=sys.stderr)
        return 2
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        payload = run_all(steps=args.steps, lr=args.learning_rate, seed=args.seed)
        (output_dir / "diagnostics.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (output_dir / "single_batch_loss.svg").write_text(
            _svg_loss_curve(
                payload["single_batch_overfit"]["losses"],
                "Single batch overfit (EXPERIMENTAL)",
            ),
            encoding="utf-8",
        )
        (output_dir / "tiny_dataset_loss.svg").write_text(
            _svg_loss_curve(
                payload["tiny_dataset_overfit"]["losses"],
                "Tiny dataset overfit (EXPERIMENTAL)",
            ),
            encoding="utf-8",
        )
        parity = payload["reference_implementation_parity"]
        grad = payload["gradient_check"]
        single = payload["single_batch_overfit"]
        tiny = payload["tiny_dataset_overfit"]
        fp64 = payload["gradient_validation"]["fp64_lm_loss"]
        zero_null = payload["historical_zero_accuracy_null"]
        print(
            "P1 diagnostics completed (EXPERIMENTAL): "
            f"uniform={payload['random_uniform_baseline']['uniform_cross_entropy_analytic']}, "
            f"unigram={payload['unigram_baseline']['unigram_cross_entropy']}, "
            f"parity_diff={parity['max_abs_diff']}, "
            f"fp32_grad_rel_err={grad['relative_error']:.4g}, "
            f"fp64_grad_best_rel_err={fp64['max_best_relative_error']:.4g}, "
            f"P(zero accuracy|positions=189)={zero_null['p_zero_correct']:.4f}"
        )
        print(
            f"single_batch_overfit: {single['initial_lm_loss']} -> {single['final_lm_loss']} "
            f"({single['steps']} steps, lr={single['learning_rate']})"
        )
        print(
            f"tiny_dataset_overfit: {tiny['initial_lm_loss']} -> {tiny['final_lm_loss']} "
            f"({tiny['steps']} steps, lr={tiny['learning_rate']})"
        )
        print(f"Output: {output_dir}")
        return 0
    except (ValueError, RuntimeError, OSError) as exc:
        print(f"ОШИБКА: {type(exc).__name__}: {exc}", file=sys.stderr)
        if own_output:
            shutil.rmtree(output_dir, ignore_errors=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())

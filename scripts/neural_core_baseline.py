"""Explicit operator CLI: reproducible tiny training-quality baseline of the own core.

EXPERIMENTAL. This script measures an ACTUAL (but tiny) from-scratch training run
of ``SynapseHybridCore`` and reports a *tiny synthetic next-byte diagnostic*:
mean cross-entropy, perplexity and next-byte argmax accuracy on deterministic
held-out examples, plus wall-clock throughput and checkpoint/parameter memory
proxies. It is NOT a behavioral/intelligence exam, NOT a capability claim and
NOT evidence of COMPLETE/AGI. No new dependencies: stdlib + installed torch /
synapse modules only.

Isolation and owner approval:
  * training happens in ``tempfile.mkdtemp()`` (or an explicit ``--workspace``
    outside the repository); ExperienceStore and CoreRegistry files are written
    only there, never inside the repository; nothing is committed or pushed;
  * no activation pointer, no promotion, no adapter activation, no change to
    base/active weights or to existing approval gates: ``train_core`` only
    records one isolated candidate version (``resume=False`` keeps the
    measurement from-scratch);
  * ``owner_approved=True`` is passed because this is an *explicit local
    operator CLI* launched by hand with bounded arguments on an isolated
    temporary workspace. It does NOT bypass the platform owner-approval gate:
    the gated ``neural_core/train`` action and InvocationService approval are
    untouched. Passing ``False`` here would merely make the explicit CLI fail;
    the CLI itself is the operator's explicit consent.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import platform
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

try:
    import torch
    from torch.nn import functional as F
except ImportError as exc:  # the torch training extra is optional
    print(
        "ОШИБКА: нужен установленный torch (training extra); сценарий не запущен.", file=sys.stderr
    )
    raise SystemExit(2) from exc

from synapse.experience import ExperienceRecord, ExperienceStore
from synapse.neural_core.config import CoreConfig
from synapse.neural_core.data import build_corpus, split_corpus
from synapse.neural_core.growth import (
    CoreGrowthBlocked,
    CoreTrainConfig,
    _collate,
    _encode_examples,
    load_candidate,
    train_core,
)
from synapse.neural_core.hardware import hardware_report
from synapse.neural_core.registry import CoreRegistry
from synapse.neural_core.tokenizer import ByteTokenizer

PROTOCOL_VERSION = "1.0"

# Tiny architecture; all optional flags (rope, mtp, kv heads, ...) stay off.
TINY_CONFIG = CoreConfig(
    dim=16,
    layers=2,
    heads=2,
    max_seq_len=64,
    experts=2,
    expert_hidden=24,
    top_k=1,
)

_VALIDATION_FRACTION = 0.25
_PERPLEXITY_LOSS_CAP = 20.0


def _verified_records(count: int) -> list[ExperienceRecord]:
    """Deterministic synthetic verified records (fixed ids/texts, no secrets)."""
    records: list[ExperienceRecord] = []
    for index in range(count):
        prompt = f"Explain feature {index}"
        answer = f"Feature {index} uses the single gate."
        records.append(
            ExperienceRecord(
                experience_id=f"exp-core-baseline-verified-{index:03d}",
                task_id=f"task-{index}",
                run_id=f"run-{index}",
                objective=prompt,
                provider="opencode" if index % 2 == 0 else "local_transformers",
                model="opencode/teacher" if index % 2 == 0 else "local/qwen",
                execution_success=True,
                verifier_passed=True,
                verifier_status="passed",
                eligibility="eligible",
                feedback={"training_text": f"User: {prompt}\nAssistant: {answer}"},
                provenance={"source": "synthetic_operator_cli"},
                created_at=f"2026-12-25T01:{index % 60:02d}:00+00:00",
            )
        )
    return records


def _rejected_records(count: int) -> list[ExperienceRecord]:
    """Deterministic synthetic rejected records; supervise the value head only."""
    return [
        ExperienceRecord(
            experience_id=f"exp-core-baseline-rejected-{index:03d}",
            task_id=f"rejected-{index}",
            objective=f"Wrong answer {index}",
            provider="local_transformers",
            model="local/qwen",
            execution_success=True,
            verifier_passed=False,
            verifier_status="failed",
            eligibility="ineligible",
            feedback={
                "candidate_training_text": (
                    f"User: Wrong answer {index}\nAssistant: Incorrect {index}."
                ),
                "human_feedback": {"passed": False},
            },
            provenance={"source": "synthetic_operator_cli"},
            created_at=f"2026-12-25T02:{index % 60:02d}:00+00:00",
        )
        for index in range(count)
    ]


def _configure_stdout() -> None:
    """Keep the Russian summary readable in UTF-8 terminals (Windows defaults to cp1251)."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8")
        except (ValueError, OSError):
            pass


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "EXPERIMENTAL: tiny synthetic next-byte training-quality baseline of the own core "
            "(isolated temp workspace, no activation/promotion)."
        )
    )
    parser.add_argument("--steps", type=int, default=6)
    parser.add_argument("--batch-size", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--learning-rate", type=float, default=3e-4)
    parser.add_argument("--optimizer", choices=("adamw", "muonclip"), default="adamw")
    parser.add_argument("--verified-examples", type=int, default=12)
    parser.add_argument("--rejected-examples", type=int, default=3)
    parser.add_argument("--workspace", default=None)
    parser.add_argument("--output-dir", default=None)
    parser.add_argument("--gradient-accumulation", type=int, default=None)
    parser.add_argument("--gradient-checkpointing", action="store_true")
    args = parser.parse_args(argv)
    bounds: list[tuple[str, float, float, float]] = [
        ("steps", float(args.steps), 1.0, 50.0),
        ("batch-size", float(args.batch_size), 1.0, 16.0),
        ("verified-examples", float(args.verified_examples), 4.0, 128.0),
        ("rejected-examples", float(args.rejected_examples), 0.0, 32.0),
        ("learning-rate", args.learning_rate, 1e-6, 1e-2),
    ]
    for name, value, low, high in bounds:
        if not math.isfinite(value) or not low <= value <= high:
            parser.error(f"--{name} must be within [{low:g}, {high:g}] (got {value:g})")
    if args.gradient_accumulation is not None and not 1 <= args.gradient_accumulation <= 16:
        parser.error("--gradient-accumulation must be within [1, 16]")
    return args


def _inside_repo(path: Path, repo_root: Path) -> bool:
    return path == repo_root or repo_root in path.parents


def _make_train_config(
    args: argparse.Namespace,
) -> tuple[CoreTrainConfig, list[str], dict[str, Any]]:
    """Build CoreTrainConfig; optional fields are passed only when supported."""
    supported = {field.name for field in dataclasses.fields(CoreTrainConfig)}
    kwargs: dict[str, Any] = {
        "steps": args.steps,
        "batch_size": args.batch_size,
        "learning_rate": args.learning_rate,
        "seed": args.seed,
        "validation_fraction": _VALIDATION_FRACTION,
        "max_examples": max(128, args.verified_examples),
        "max_value_examples": max(128, args.verified_examples + args.rejected_examples),
        "min_training_examples": 2,
        "min_validation_examples": 1,
        "optimizer": args.optimizer,
    }
    ignored: list[str] = []
    if args.gradient_accumulation is not None:
        if "gradient_accumulation_steps" in supported:
            kwargs["gradient_accumulation_steps"] = args.gradient_accumulation
        else:
            ignored.append("--gradient-accumulation")
    if args.gradient_checkpointing:
        if "gradient_checkpointing" in supported:
            kwargs["gradient_checkpointing"] = True
        else:
            ignored.append("--gradient-checkpointing")
    train_cfg = CoreTrainConfig(**kwargs)
    # getattr defaults: this script works with either version of CoreTrainConfig.
    capabilities = {
        "gradient_accumulation_steps": getattr(train_cfg, "gradient_accumulation_steps", None),
        "gradient_checkpointing": getattr(train_cfg, "gradient_checkpointing", None),
        "stability_checks": getattr(train_cfg, "stability_checks", None),
    }
    return train_cfg, ignored, capabilities


def _evaluate_quality(
    model: Any,
    store: ExperienceStore,
    train_cfg: CoreTrainConfig,
    config: CoreConfig,
) -> dict[str, Any]:
    """Deterministic held-out next-byte diagnostic (NOT a competence exam)."""
    corpus = build_corpus(
        store,
        max_examples=train_cfg.max_examples,
        max_value_examples=train_cfg.max_value_examples,
    )
    _, validation_examples = split_corpus(
        corpus,
        validation_fraction=train_cfg.validation_fraction,
    )
    items = _encode_examples(validation_examples, ByteTokenizer(), config.max_seq_len)
    if not items:
        raise RuntimeError("удерживающая выборка пуста после токенизации")
    model.eval()
    loss_total = 0.0
    correct = 0
    positions = 0
    with torch.no_grad():
        for start in range(0, len(items), train_cfg.batch_size):
            batch = _collate(items[start : start + train_cfg.batch_size])
            output = model(
                input_ids=batch["input_ids"],
                attention_mask=batch["attention_mask"],
                labels=batch["labels"],
                lm_weight=batch["lm_weight"],
                value_targets=batch["value_targets"],
            )
            for key in ("logits", "loss", "lm_loss", "values"):
                if not bool(torch.isfinite(output[key]).all()):
                    raise RuntimeError(f"неконечный выход модели при оценке: {key}")
            logits = output["logits"]
            if logits.shape[1] < 2:
                continue
            shift_logits = logits[:, :-1, :].contiguous()
            shift_labels = batch["labels"][:, 1:].contiguous()
            token_loss = F.cross_entropy(
                shift_logits.reshape(-1, config.vocab_size),
                shift_labels.reshape(-1),
                ignore_index=-100,
                reduction="none",
            ).reshape(shift_labels.shape)
            weight = batch["lm_weight"].reshape(-1, 1).expand_as(shift_labels)
            valid = (shift_labels != -100) & batch["attention_mask"][:, :-1] & (weight > 0)
            if not bool(valid.any()):
                continue
            selected = token_loss[valid]
            if not bool(torch.isfinite(selected).all()):
                raise RuntimeError("неконечная кросс-энтропия на валидных позициях")
            loss_total += float(selected.sum().detach().cpu().item())
            predictions = shift_logits.argmax(dim=-1)
            correct += int((predictions[valid] == shift_labels[valid]).sum().item())
            positions += int(valid.sum().item())
    if positions == 0:
        raise RuntimeError("нет валидных LM-позиций для диагностики")
    loss = loss_total / positions
    accuracy = correct / positions
    perplexity = math.exp(min(loss, _PERPLEXITY_LOSS_CAP))
    for name, value in (
        ("mean_cross_entropy", loss),
        ("perplexity", perplexity),
        ("next_byte_accuracy", accuracy),
    ):
        if not math.isfinite(value):
            raise RuntimeError(f"неконечная метрика качества: {name}")
    return {
        "label": (
            "tiny synthetic next-byte diagnostic; NOT a behavioral/intelligence exam "
            "and NOT a capability claim"
        ),
        "validation_examples": len(items),
        "valid_lm_positions": positions,
        "mean_cross_entropy": round(loss, 6),
        "perplexity": round(perplexity, 6),
        "perplexity_loss_cap": _PERPLEXITY_LOSS_CAP,
        "next_byte_accuracy": round(accuracy, 6),
        "all_outputs_finite": True,
    }


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    return str(value)


def _svg_loss_curve(losses: list[float]) -> str:
    """Pure-stdlib SVG: step-loss polyline with labelled axes, no external deps."""
    width, height = 640, 320
    left, right, top, bottom = 68, 24, 48, 56
    plot_w = width - left - right
    plot_h = height - top - bottom
    low, high = min(losses), max(losses)
    if high - low < 1e-6:
        low, high = low - 0.5, high + 0.5
    padding = (high - low) * 0.1
    low, high = low - padding, high + padding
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
        'font-size="14" fill="#111111">Step loss: tiny synthetic diagnostic (EXPERIMENTAL)</text>',
        f'<line x1="{left}" y1="{top}" x2="{left}" y2="{top + plot_h}" stroke="#333333"/>',
        f'<line x1="{left}" y1="{top + plot_h}" x2="{left + plot_w}" y2="{top + plot_h}" '
        'stroke="#333333"/>',
        f'<text x="14" y="{top + plot_h / 2:.0f}" font-family="sans-serif" font-size="12" '
        'fill="#333333">loss</text>',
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


def _build_payload(
    *,
    args: argparse.Namespace,
    train_cfg: CoreTrainConfig,
    capabilities: dict[str, Any],
    ignored: list[str],
    result: dict[str, Any],
    manifest: dict[str, Any],
    quality: dict[str, Any],
    duration: float,
) -> dict[str, Any]:
    manifest = result.get("manifest") or manifest
    history = list(manifest.get("step_history") or [])
    step_losses = [
        float(item["loss"])
        for item in history
        if isinstance(item, dict) and item.get("loss") is not None
    ]
    if not step_losses or not all(math.isfinite(value) for value in step_losses):
        raise RuntimeError("step_history не содержит конечных значений loss")
    parameter_count = int(manifest.get("parameter_count") or result.get("parameter_count") or 0)
    steps = int(manifest.get("steps") or args.steps)
    evidence = {
        "status": result.get("status"),
        "trained": bool(result.get("trained")),
        "version_id": result.get("version_id"),
        "base_version": result.get("base_version"),
        "activated": bool(result.get("activated")),
        "promoted": bool(result.get("promoted")),
        "changes_base_weights": bool(result.get("changes_base_weights")),
        "parameter_count": parameter_count,
        "steps": steps,
        "step_losses": step_losses,
        "step_history": history,
        "validation_before": manifest.get("validation_before"),
        "validation_after": manifest.get("validation_after"),
        "validation_loss_improved": manifest.get("validation_loss_improved"),
        "weight_update": manifest.get("weight_update"),
        "checkpoint_sha256": manifest.get("checkpoint_sha256"),
        "checkpoint_compression_ratio": manifest.get("checkpoint_compression_ratio"),
        "checkpoint_bytes": manifest.get("checkpoint_bytes"),
        "checkpoint_fp32_tensor_bytes": manifest.get("checkpoint_fp32_tensor_bytes"),
        "objectives": manifest.get("objectives"),
        "diagnostics": manifest.get("diagnostics"),
        "optimizer": manifest.get("optimizer"),
        "training_engine": manifest.get("training_engine"),
        "corpus": manifest.get("corpus"),
        "training": {
            "wall_clock_seconds": round(duration, 6),
            "steps_per_second": round(steps / duration, 6) if duration > 0 else None,
            "measured_with": "time.perf_counter around train_core",
        },
        "memory_proxy": {
            "label": "checkpoint/parameter-size proxy; NOT actual peak VRAM or RSS",
            "actual_peak_memory_measured": False,
            "checkpoint_bytes": manifest.get("checkpoint_bytes"),
            "checkpoint_fp32_tensor_bytes": manifest.get("checkpoint_fp32_tensor_bytes"),
            "parameter_count": parameter_count,
            "fp32_parameter_bytes_estimate": parameter_count * 4,
        },
        "ignored_options": ignored,
        "optional_capabilities": capabilities,
    }
    return {
        "protocol_version": PROTOCOL_VERSION,
        "status": "completed",
        "label": "EXPERIMENTAL tiny synthetic next-byte training-quality baseline",
        "config": {
            "cli": {
                "steps": args.steps,
                "batch_size": args.batch_size,
                "seed": args.seed,
                "learning_rate": args.learning_rate,
                "optimizer": args.optimizer,
                "verified_examples": args.verified_examples,
                "rejected_examples": args.rejected_examples,
                "gradient_accumulation": args.gradient_accumulation,
                "gradient_checkpointing": args.gradient_checkpointing,
                "validation_fraction": _VALIDATION_FRACTION,
                "resume": False,
            },
            "seed": args.seed,
            "model_config": TINY_CONFIG.to_dict(),
            "train_config": train_cfg.to_dict(),
            "owner_approved": True,
            "owner_approval_note": (
                "explicit local operator CLI on an isolated temp workspace; "
                "platform owner-approval gates are unchanged, not bypassed"
            ),
        },
        "versions": {
            "script_protocol_version": PROTOCOL_VERSION,
            "core_config_protocol_version": TINY_CONFIG.to_dict().get("protocol_version"),
            "train_config_protocol_version": train_cfg.to_dict().get("protocol_version"),
            "manifest_protocol_version": manifest.get("protocol_version"),
            "torch_version": torch.__version__,
            "python_version": platform.python_version(),
        },
        "torch_version": torch.__version__,
        "hardware": hardware_report(),
        "quality": quality,
        "evidence": evidence,
        "artifacts": {"baseline_json": "baseline.json", "loss_curve_svg": "loss_curve.svg"},
        "note": (
            "EXPERIMENTAL measurement of one real, tiny, from-scratch training run of the "
            "own hybrid core on deterministic synthetic ExperienceRecords. The quality "
            "metrics are a tiny synthetic next-byte diagnostic on a deterministic held-out "
            "split, NOT a behavioral/intelligence exam, NOT a capability/retention claim. "
            "Memory figures are checkpoint/parameter-size proxies, not measured peak VRAM. "
            "Throughput is wall-clock around train_core. The candidate is neither activated "
            "nor promoted; no activation pointer, no base/active weight changes, no commit "
            "or push, no files inside the repository. owner_approved=True reflects the "
            "explicit operator invocation on an isolated workspace and does not bypass "
            "the platform approval gates. Results may be negative or noisy; report honestly."
        ),
    }


def _print_summary(payload: dict[str, Any], output_dir: Path) -> None:
    config = payload["config"]
    quality = payload["quality"]
    evidence = payload["evidence"]
    training = evidence["training"]
    print("Статус: completed (EXPERIMENTAL, маленький синтетический диагностический прогон)")
    print(
        f"Кандидат: {evidence['version_id']}, параметров: {evidence['parameter_count']}, "
        f"seed: {config['seed']}, шагов: {evidence['steps']}"
    )
    print(
        "Удерживающая выборка (НЕ экзамен на интеллект): "
        f"val_loss(mean CE)={quality['mean_cross_entropy']}, "
        f"perplexity={quality['perplexity']}, "
        f"next-byte accuracy={quality['next_byte_accuracy']}, "
        f"позиций={quality['valid_lm_positions']}"
    )
    print(
        "validation_before/after: "
        f"{(evidence['validation_before'] or {}).get('loss')} / "
        f"{(evidence['validation_after'] or {}).get('loss')}, "
        f"улучшение={evidence['validation_loss_improved']}"
    )
    print(
        f"Обучение: {training['wall_clock_seconds']} c, "
        f"{training['steps_per_second']} шагов/с; "
        f"сжатие чекпоинта x{evidence['checkpoint_compression_ratio']}"
    )
    print("Память: только прокси размера чекпоинта/параметров, НЕ реальный пик VRAM.")
    print(
        "Активации/продвижения нет; owner_approved=True — явный локальный CLI на "
        "изолированном временном workspace, гейты владельца не обходятся."
    )
    print(f"Файлы: {output_dir / 'baseline.json'}")
    print(f"       {output_dir / 'loss_curve.svg'}")
    print(
        "EXPERIMENTAL: это не экзамен на поведение/интеллект и не доказательство "
        "способностей; отрицательные/шумные результаты сообщаются честно."
    )


def main(argv: list[str] | None = None) -> int:
    _configure_stdout()
    args = _parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    own_output = args.output_dir is None
    own_workspace = args.workspace is None
    output_dir = (
        Path(tempfile.mkdtemp(prefix="synapse-core-baseline-out-"))
        if own_output
        else Path(args.output_dir).expanduser().resolve()
    )
    workspace = (
        Path(tempfile.mkdtemp(prefix="synapse-core-baseline-ws-"))
        if own_workspace
        else Path(args.workspace).expanduser().resolve()
    )

    def _fail(message: str) -> int:
        print(f"ОШИБКА: {message}", file=sys.stderr)
        if own_output:
            shutil.rmtree(output_dir, ignore_errors=True)
        if own_workspace:
            shutil.rmtree(workspace, ignore_errors=True)
        return 2

    if _inside_repo(output_dir, repo_root) or _inside_repo(workspace, repo_root):
        return _fail("workspace и output-dir должны находиться вне репозитория")
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        workspace.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _fail(f"не удалось создать изолированные каталоги: {exc}")

    train_cfg, ignored, capabilities = _make_train_config(args)
    for option in ignored:
        print(
            f"ПРЕДУПРЕЖДЕНИЕ: {option} не поддерживается этим CoreTrainConfig, параметр проигнорирован",
            file=sys.stderr,
        )
    store = ExperienceStore(workspace / ".synapse" / "experience.sqlite3")
    try:
        for record in _verified_records(args.verified_examples) + _rejected_records(
            args.rejected_examples
        ):
            store.append(record)
        # Seed before model construction so the initial weights are reproducible;
        # train_core seeds again internally for the training loop.
        torch.manual_seed(args.seed)
        started = time.perf_counter()
        result = train_core(
            workspace,
            store,
            owner_approved=True,
            model_config=TINY_CONFIG,
            train_config=train_cfg,
            resume=False,
        )
        duration = max(1e-9, time.perf_counter() - started)
        if result.get("status") != "completed" or result.get("trained") is not True:
            blockers = result.get("blockers") or []
            print(
                "ОШИБКА: обучение заблокировано, результат честно сообщается: "
                + json.dumps(
                    {"status": result.get("status"), "blockers": blockers}, ensure_ascii=False
                ),
                file=sys.stderr,
            )
            if own_output:
                shutil.rmtree(output_dir, ignore_errors=True)
            return 2
        registry = CoreRegistry(workspace)
        version_id = str(result.get("version_id") or "")
        model, loaded_config, manifest = load_candidate(registry, version_id)
        quality = _evaluate_quality(model, store, train_cfg, loaded_config)
        payload = _json_safe(
            _build_payload(
                args=args,
                train_cfg=train_cfg,
                capabilities=capabilities,
                ignored=ignored,
                result=result,
                manifest=manifest,
                quality=quality,
                duration=duration,
            )
        )
        step_losses = [float(value) for value in payload["evidence"]["step_losses"]]
        (output_dir / "baseline.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        (output_dir / "loss_curve.svg").write_text(_svg_loss_curve(step_losses), encoding="utf-8")
        _print_summary(payload, output_dir)
        return 0
    except (CoreGrowthBlocked, ValueError, RuntimeError, OSError, KeyError, TypeError) as exc:
        print(f"ОШИБКА: {type(exc).__name__}: {exc}", file=sys.stderr)
        if own_output:
            shutil.rmtree(output_dir, ignore_errors=True)
        return 2
    finally:
        store.close()
        if own_workspace:
            shutil.rmtree(workspace, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())

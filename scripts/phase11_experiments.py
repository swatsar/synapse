"""Bounded Phase 11 experiment runner (EXPERIMENTAL).

Runs P1-P5 protocols pre-registered in ``docs/models/phase11-preregistration.md``
and writes all artifacts/metrics/checkpoints **outside** the repository.

Usage example::

    python scripts/phase11_experiments.py \
        --output-dir C:\\Users\\...\\Temp\\opencode\\phase11_run1 \
        --cache-dir C:\\Users\\...\\Temp\\opencode\\phase11_cache \
        --device cuda --stages p1,p2,p3,p4,p5

This script never touches the trusted runtime/base models, active adapters or
serving paths.  Every model is an isolated candidate built in memory.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import math
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import torch

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from synapse.learning.p117_stats import wilson_interval  # noqa: E402
from synapse.learning.retention_stats import holm_bonferroni  # noqa: E402
from synapse.neural_core.architectures import (  # noqa: E402
    ARCHITECTURE_TABLE,
    ArchitectureSpec,
    VariantLM,
    architecture_metadata,
    architecture_parameter_counts,
    build_architecture,
)
from synapse.neural_core.benchmarks import (  # noqa: E402
    SYNTHETIC_TASKS,
    SyntheticTaskBatcher,
    evaluate_task,
    official_benchmark_registry,
    task_baseline_metrics,
    text_chunk_baselines,
)
from synapse.neural_core.config import DEFAULT_CORE_CONFIG  # noqa: E402
from synapse.neural_core.continual import (  # noqa: E402
    ContinualProtocol,
    paired_signflip_test,
    run_continual_arm,
    summarise_continual_runs,
)
from synapse.neural_core.experiments import (  # noqa: E402
    ByteChunkBatcher,
    TrainSpec,
    encode_documents,
    evaluate_lm,
    json_safe,
    load_tinystories,
    load_wikitext2,
    make_chunks,
    make_synthetic_lm_documents,
    sha256_bytes,
    sha256_file,
    split_documents_no_leakage,
    train_lm,
)
from synapse.neural_core.growth_experiment import (  # noqa: E402
    CONFIG_107K,
    CONFIG_1M,
    GrowthProtocol,
    run_growth_experiment,
)
from synapse.neural_core.model import SynapseHybridCore  # noqa: E402

PROTOCOL_VERSION = "1.0"
PRE_REGISTRATION_REL = "docs/models/phase11-preregistration.md"
DENSE_1M_HIDDEN = 4937
DENSE_107K_HIDDEN = 333

P1_SEEDS = (11, 12)
P1_SYNTHETIC_SEED = 31
P3_SEEDS = (101, 102, 103, 104, 105, 106)
P4_SEEDS = (201, 202, 203)
P2_SEEDS = (401, 402)
P5_SEEDS = (301, 302)
P1_STEPS_TINYSTORIES = 120
P1_STEPS_WIKITEXT = 100
P1_STEPS_SYNTHETIC = 60
P1_BATCH_SIZE = 128
P1_SEQ_LEN = 128
P1_LR = 1e-3
P1_MIN_LR_RATIO = 0.1
P1_WARMUP_RATIO = 0.1
P1_EVAL_MAX_CHUNKS = 256
P2_STEPS = 150
P2_BATCH_SIZE = 64
P2_LR = 3e-3
P2_WARMUP = 15
P3_STEPS = 80
P3_BATCH_SIZE = 128
P3_LR = 1e-3
P3_WARMUP = 8
P3_EVAL_MAX_CHUNKS = 256
P3_ALPHA = 0.05
P3_MIN_EFFECT = 0.05


def _validate_outside_repo(path: str | Path, label: str) -> Path:
    resolved = Path(path).expanduser().resolve()
    root = REPO_ROOT.resolve()
    try:
        resolved.relative_to(root)
    except ValueError:
        return resolved
    raise ValueError(f"{label} must be outside the repository: {resolved}")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_suffix(path.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(json_safe(payload), ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temp_path.replace(path)


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _git_head() -> str | None:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception:
        return None
    return result.stdout.strip() or None


def _environment_info(device_arg: str) -> dict[str, Any]:
    resolved = torch.device(
        "cuda"
        if device_arg == "auto" and torch.cuda.is_available()
        else ("cpu" if device_arg == "auto" else device_arg)
    )
    info: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "python_version": sys.version.split()[0],
        "torch_version": torch.__version__,
        "cuda_version": torch.version.cuda,
        "cuda_available": bool(torch.cuda.is_available()),
        "requested_device": device_arg,
        "resolved_device": str(resolved),
        "git_head": _git_head(),
        "pre_registration": {
            "path": PRE_REGISTRATION_REL,
            "sha256": (
                sha256_file(REPO_ROOT / PRE_REGISTRATION_REL)
                if (REPO_ROOT / PRE_REGISTRATION_REL).is_file()
                else None
            ),
        },
        "matmul_allow_tf32": bool(torch.backends.cuda.matmul.allow_tf32),
        "cudnn_allow_tf32": bool(torch.backends.cudnn.allow_tf32),
        "dtype": "float32",
        "mixed_precision": "none",
    }
    try:
        import psutil

        info["ram_total_bytes"] = int(psutil.virtual_memory().total)
        info["cpu_count"] = psutil.cpu_count()
    except Exception:
        info["ram_total_bytes"] = None
        info["cpu_count"] = os.cpu_count()
    if resolved.type == "cuda" and torch.cuda.is_available():
        properties = torch.cuda.get_device_properties(resolved)
        info["device_name"] = torch.cuda.get_device_name(resolved)
        info["device_total_memory_bytes"] = int(properties.total_memory)
        info["device_major_minor"] = f"{properties.major}.{properties.minor}"
    else:
        info["device_name"] = os.environ.get("PROCESSOR_IDENTIFIER") or "cpu"
        info["device_total_memory_bytes"] = None
    return info


def _resolve_device(device: str) -> str:
    if device == "auto":
        return "cuda" if torch.cuda.is_available() else "cpu"
    resolved = torch.device(device)
    if resolved.type == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA requested but not available")
    return str(resolved)


def _stream_digest(ids: list[int] | torch.Tensor) -> str:
    tensor = ids if torch.is_tensor(ids) else torch.tensor(ids, dtype=torch.long)
    array = tensor.detach().cpu().to(torch.int64).contiguous().numpy()
    return sha256_bytes(array.tobytes())


def _chunk_provenance(
    chunks: torch.Tensor,
    *,
    ids_length: int,
    seq_len: int,
) -> dict[str, Any]:
    return {
        "token_stream_length": int(ids_length),
        "chunks_count": int(chunks.shape[0]),
        "chunks_shape": list(chunks.shape),
        "seq_len": int(seq_len),
        "chunks_sha256": _stream_digest(chunks),
    }


def _prepare_p1_dataset(name: str, cache_dir: Path) -> dict[str, Any]:
    """Prepare deterministic train/validation/test byte chunks."""
    if name == "tinystories":
        raw = load_tinystories(cache_dir, train_slice_bytes=2_000_000, valid_sample_bytes=2_000_000)
        split = split_documents_no_leakage(
            raw["train_slice_documents"], seed=42, train_fraction=0.85, validation_fraction=0.15
        )
        train_ids = encode_documents(split["splits"]["train"])
        validation_ids = encode_documents(split["splits"]["validation"])
        test_ids = encode_documents(raw["valid_documents"], max_chars=1_000_000)
        seq_len = P1_SEQ_LEN
        train_chunks = make_chunks(train_ids, seq_len)
        validation_chunks = make_chunks(validation_ids, seq_len)
        test_chunks = make_chunks(test_ids, seq_len)
        provenance = {
            "name": raw["name"],
            "source": raw["source"],
            "revision": raw["revision"],
            "license": raw["license"],
            "split_protocol": raw["split_protocol"]
            + "; local hash split 85/15 of the train slice (seed 42); official valid "
            "prefix is held-out test only",
            "files": raw["files"],
            "split_audit": split["audit"],
            "encode_caps": {"train": None, "validation": None, "test": 1_000_000},
            "train": _chunk_provenance(train_chunks, ids_length=len(train_ids), seq_len=seq_len),
            "validation": _chunk_provenance(
                validation_chunks, ids_length=len(validation_ids), seq_len=seq_len
            ),
            "test": _chunk_provenance(test_chunks, ids_length=len(test_ids), seq_len=seq_len),
            "official_benchmark_status": "local_bounded_subset_not_full_official_protocol",
        }
    elif name == "wikitext2":
        raw = load_wikitext2(cache_dir)
        train_ids = encode_documents(raw["splits"]["train"], max_chars=2_000_000)
        validation_ids = encode_documents(raw["splits"]["validation"], max_chars=1_000_000)
        test_ids = encode_documents(raw["splits"]["test"], max_chars=1_000_000)
        seq_len = P1_SEQ_LEN
        train_chunks = make_chunks(train_ids, seq_len)
        validation_chunks = make_chunks(validation_ids, seq_len)
        test_chunks = make_chunks(test_ids, seq_len)
        provenance = {
            "name": raw["name"],
            "source": raw["source"],
            "revision": raw["revision"],
            "license": raw["license"],
            "split_protocol": raw["split_protocol"]
            + "; bounded prefix caps train 2M chars / validation 1M / test 1M",
            "files": raw["files"],
            "encode_caps": {"train": 2_000_000, "validation": 1_000_000, "test": 1_000_000},
            "train": _chunk_provenance(train_chunks, ids_length=len(train_ids), seq_len=seq_len),
            "validation": _chunk_provenance(
                validation_chunks, ids_length=len(validation_ids), seq_len=seq_len
            ),
            "test": _chunk_provenance(test_chunks, ids_length=len(test_ids), seq_len=seq_len),
            "official_benchmark_status": "local_bounded_subset_not_full_official_protocol",
        }
    elif name == "synthetic":
        documents = make_synthetic_lm_documents(seed=7, count=3000)
        split = split_documents_no_leakage(
            documents, seed=42, train_fraction=0.80, validation_fraction=0.10
        )
        train_ids = encode_documents(split["splits"]["train"])
        validation_ids = encode_documents(split["splits"]["validation"])
        test_ids = encode_documents(split["splits"]["test"])
        seq_len = P1_SEQ_LEN
        train_chunks = make_chunks(train_ids, seq_len)
        validation_chunks = make_chunks(validation_ids, seq_len)
        test_chunks = make_chunks(test_ids, seq_len)
        provenance = {
            "name": "synthetic-procedural-docs",
            "source": "synapse.neural_core.experiments.make_synthetic_lm_documents(seed=7,count=3000)",
            "revision": "local-deterministic-generator",
            "license": "local project-generated",
            "split_protocol": "hash split by normalized document hash 80/10/10 (seed 42)",
            "split_audit": split["audit"],
            "encode_caps": {"train": None, "validation": None, "test": None},
            "train": _chunk_provenance(train_chunks, ids_length=len(train_ids), seq_len=seq_len),
            "validation": _chunk_provenance(
                validation_chunks, ids_length=len(validation_ids), seq_len=seq_len
            ),
            "test": _chunk_provenance(test_chunks, ids_length=len(test_ids), seq_len=seq_len),
            "official_benchmark_status": "synthetic_local_diagnostic",
        }
    else:  # pragma: no cover - guarded by caller
        raise ValueError(f"unknown dataset {name!r}")
    for split_name, chunks in (
        ("train", train_chunks),
        ("validation", validation_chunks),
        ("test", test_chunks),
    ):
        if chunks.shape[0] < 2:
            raise RuntimeError(f"{name} {split_name} has too few chunks: {chunks.shape}")
    return {
        "name": name,
        "seq_len": seq_len,
        "train_chunks": train_chunks,
        "validation_chunks": validation_chunks,
        "test_chunks": test_chunks,
        "provenance": provenance,
    }


def _dense_spec(name: str, hidden: int) -> ArchitectureSpec:
    return ArchitectureSpec(
        name=name,
        use_ssm=False,
        use_attention=True,
        use_moe=False,
        dense_hidden=int(hidden),
        experts=0,
        expert_hidden=0,
        top_k=1,
    )


P1_ARM_SPECS: dict[str, dict[str, Any]] = {
    "core_107k": {"kind": "hybrid", "hidden": None},
    "core_1m": {"kind": "hybrid", "hidden": None},
    "dense_107k": {"kind": "dense", "hidden": DENSE_107K_HIDDEN},
    "dense_1m": {"kind": "dense", "hidden": DENSE_1M_HIDDEN},
}


def _build_p1_model(arm: str, seed: int, device: str) -> torch.nn.Module:
    if arm not in P1_ARM_SPECS:
        raise ValueError(f"unknown P1 arm {arm!r}")
    spec = P1_ARM_SPECS[arm]
    torch.manual_seed(int(seed))
    if spec["kind"] == "hybrid":
        config = CONFIG_107K if arm == "core_107k" else CONFIG_1M
        model: torch.nn.Module = SynapseHybridCore(config)
    else:
        model = VariantLM(_dense_spec(f"dense_transformer_{arm.split('_')[1]}", spec["hidden"]))
    return model.to(torch.device(device))


def _model_parameter_count(model: torch.nn.Module) -> int:
    counter = getattr(model, "parameter_count", None)
    if callable(counter):
        return int(counter())
    return int(sum(parameter.numel() for parameter in model.parameters()))


def _lm_train_spec(
    *,
    steps: int,
    batch_size: int,
    seq_len: int,
    warmup_steps: int,
    seed: int,
    device: str,
    learning_rate: float = P1_LR,
    min_lr_ratio: float = P1_MIN_LR_RATIO,
    logit_every: int = 10,
) -> TrainSpec:
    return TrainSpec(
        steps=int(steps),
        batch_size=int(batch_size),
        seq_len=int(seq_len),
        learning_rate=float(learning_rate),
        min_lr_ratio=float(min_lr_ratio),
        warmup_steps=int(warmup_steps),
        weight_decay=0.01,
        grad_clip=1.0,
        seed=int(seed),
        device=device,
        eval_every=0,
        checkpoint_every=0,
        logit_every=int(logit_every),
    )


def _training_curve_summary(result: dict[str, Any]) -> dict[str, Any]:
    history = result.get("history") or []
    losses = [float(row["loss"]) for row in history if "loss" in row]
    grad_norms = [float(row["grad_norm"]) for row in history if "grad_norm" in row]
    tokens_per_step = [
        float(row["tokens_per_second"]) for row in history if "tokens_per_second" in row
    ]
    return {
        "steps_completed": len(history),
        "first_train_loss": losses[0] if losses else None,
        "last_train_loss": losses[-1] if losses else None,
        "min_train_loss": min(losses) if losses else None,
        "max_grad_norm": max(grad_norms) if grad_norms else None,
        "mean_grad_norm": round(statistics.fmean(grad_norms), 6) if grad_norms else None,
        "mean_step_tokens_per_second": (
            round(statistics.fmean(tokens_per_step), 3) if tokens_per_step else None
        ),
        "all_losses_finite": all(math.isfinite(value) for value in losses),
        "all_grad_norms_finite": all(math.isfinite(value) for value in grad_norms),
    }


def _evaluate_model(
    model: torch.nn.Module,
    chunks: torch.Tensor,
    *,
    device: str,
    max_chunks: int = P1_EVAL_MAX_CHUNKS,
    batch_size: int = 64,
) -> dict[str, Any]:
    return evaluate_lm(
        model,
        chunks,
        batch_size=batch_size,
        device=device,
        max_chunks=max_chunks,
    )


def _run_p1_arm(
    *,
    dataset: str,
    arm: str,
    seed: int,
    steps: int,
    warmup_steps: int,
    train_chunks: torch.Tensor,
    validation_chunks: torch.Tensor,
    test_chunks: torch.Tensor,
    output_root: Path,
    device: str,
    resume_demo: bool = False,
    metadata_extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    run_dir = output_root / "p1" / dataset / f"seed_{seed}" / arm
    run_dir.mkdir(parents=True, exist_ok=True)
    model = _build_p1_model(arm, seed, device)
    spec = _lm_train_spec(
        steps=steps,
        batch_size=P1_BATCH_SIZE,
        seq_len=P1_SEQ_LEN,
        warmup_steps=warmup_steps,
        seed=seed,
        device=device,
    )
    batcher = ByteChunkBatcher(train_chunks, batch_size=P1_BATCH_SIZE, seed=seed, device=device)
    metadata = {
        "phase": "P1",
        "dataset": dataset,
        "arm": arm,
        "seed": seed,
        **(metadata_extra or {}),
    }
    resume_info: dict[str, Any] | None = None
    if resume_demo:
        half = int(steps) // 2
        first = train_lm(
            model,
            batcher,
            spec,
            output_dir=run_dir,
            metadata={**metadata, "segment": "first"},
            checkpoint_name="mid.pt",
            stop_at_step=half,
        )
        resumed_model = _build_p1_model(arm, seed + 1000, device)
        result = train_lm(
            resumed_model,
            batcher,
            spec,
            output_dir=run_dir,
            resume_checkpoint=first["checkpoint_path"],
            metadata={**metadata, "segment": "resumed"},
            checkpoint_name="checkpoint.pt",
        )
        total_wall = float(first["wall_clock_seconds"]) + float(result["wall_clock_seconds"])
        result["total_wall_clock_seconds"] = round(total_wall, 6)
        result["total_tokens_per_second"] = round(
            float(result["tokens_total"]) / max(1e-9, total_wall), 3
        )
        resume_info = {
            "mid_checkpoint": first["checkpoint"],
            "mid_steps": first["steps"],
            "mid_planned_steps": first["planned_steps"],
            "mid_history_rows": len(first["history"]),
            "resumed": result["resumed"],
            "start_step": result["start_step"],
            "final_history_rows": len(result["history"]),
            "total_wall_clock_seconds": result["total_wall_clock_seconds"],
        }
        model = resumed_model
    else:
        result = train_lm(
            model,
            batcher,
            spec,
            output_dir=run_dir,
            metadata=metadata,
            checkpoint_name="checkpoint.pt",
        )
    validation_eval = _evaluate_model(
        model, validation_chunks, device=device, max_chunks=P1_EVAL_MAX_CHUNKS
    )
    test_eval = _evaluate_model(model, test_chunks, device=device, max_chunks=P1_EVAL_MAX_CHUNKS)
    payload: dict[str, Any] = {
        "dataset": dataset,
        "arm": arm,
        "seed": int(seed),
        "parameter_count": _model_parameter_count(model),
        "training": result,
        "curve_summary": _training_curve_summary(result),
        "validation": validation_eval,
        "test": test_eval,
    }
    if resume_info is not None:
        payload["resume_demo"] = resume_info
    return payload


def run_p1(
    output_root: Path,
    cache_dir: Path,
    device: str,
    environment: dict[str, Any],
) -> dict[str, Any]:
    started = time.perf_counter()
    datasets = {
        name: _prepare_p1_dataset(name, cache_dir)
        for name in ("tinystories", "wikitext2", "synthetic")
    }
    baselines: dict[str, Any] = {}
    for name, data in datasets.items():
        baselines[name] = {
            "validation": text_chunk_baselines(data["train_chunks"], data["validation_chunks"]),
            "test": text_chunk_baselines(data["train_chunks"], data["test_chunks"]),
            "note": (
                "Uniform/unigram/bigram baselines fitted on train chunks; bigram counts "
                "within-chunk transitions only; smoothing=0.1."
            ),
        }
    runs: dict[str, Any] = {}
    # TinyStories: 2 seeds x 4 arms x 120 steps.
    runs["tinystories"] = {}
    for seed in P1_SEEDS:
        runs["tinystories"][f"seed_{seed}"] = {}
        for arm in ("core_107k", "core_1m", "dense_107k", "dense_1m"):
            run = _run_p1_arm(
                dataset="tinystories",
                arm=arm,
                seed=seed,
                steps=P1_STEPS_TINYSTORIES,
                warmup_steps=int(P1_STEPS_TINYSTORIES * P1_WARMUP_RATIO),
                train_chunks=datasets["tinystories"]["train_chunks"],
                validation_chunks=datasets["tinystories"]["validation_chunks"],
                test_chunks=datasets["tinystories"]["test_chunks"],
                output_root=output_root,
                device=device,
                metadata_extra={"dataset_revision": "f54c09fd23315a6f9c86f9dc80f725de7d8f9c64"},
            )
            runs["tinystories"][f"seed_{seed}"][arm] = run
    # WikiText-2: 2 seeds x 4 arms x 100 steps.
    runs["wikitext2"] = {}
    for seed in P1_SEEDS:
        runs["wikitext2"][f"seed_{seed}"] = {}
        for arm in ("core_107k", "core_1m", "dense_107k", "dense_1m"):
            run = _run_p1_arm(
                dataset="wikitext2",
                arm=arm,
                seed=seed,
                steps=P1_STEPS_WIKITEXT,
                warmup_steps=int(P1_STEPS_WIKITEXT * P1_WARMUP_RATIO),
                train_chunks=datasets["wikitext2"]["train_chunks"],
                validation_chunks=datasets["wikitext2"]["validation_chunks"],
                test_chunks=datasets["wikitext2"]["test_chunks"],
                output_root=output_root,
                device=device,
                metadata_extra={"dataset_revision": "b08601e04326c79dfdd32d625aee71d232d685c3"},
            )
            runs["wikitext2"][f"seed_{seed}"][arm] = run
    # Synthetic: 1 seed x (dense_107k + core_107k with real resume + uninterrupted ref).
    synthetic_run_dir = output_root / "p1" / "synthetic" / f"seed_{P1_SYNTHETIC_SEED}"
    synthetic_dense = _run_p1_arm(
        dataset="synthetic",
        arm="dense_107k",
        seed=P1_SYNTHETIC_SEED,
        steps=P1_STEPS_SYNTHETIC,
        warmup_steps=int(P1_STEPS_SYNTHETIC * P1_WARMUP_RATIO),
        train_chunks=datasets["synthetic"]["train_chunks"],
        validation_chunks=datasets["synthetic"]["validation_chunks"],
        test_chunks=datasets["synthetic"]["test_chunks"],
        output_root=output_root,
        device=device,
    )
    synthetic_resumed = _run_p1_arm(
        dataset="synthetic",
        arm="core_107k",
        seed=P1_SYNTHETIC_SEED,
        steps=P1_STEPS_SYNTHETIC,
        warmup_steps=int(P1_STEPS_SYNTHETIC * P1_WARMUP_RATIO),
        train_chunks=datasets["synthetic"]["train_chunks"],
        validation_chunks=datasets["synthetic"]["validation_chunks"],
        test_chunks=datasets["synthetic"]["test_chunks"],
        output_root=output_root,
        device=device,
        resume_demo=True,
    )
    # Uninterrupted reference on the exact same 60-step horizon.
    ref_dir = synthetic_run_dir / "core_107k_uninterrupted"
    ref_dir.mkdir(parents=True, exist_ok=True)
    ref_model = _build_p1_model("core_107k", P1_SYNTHETIC_SEED, device)
    ref_spec = _lm_train_spec(
        steps=P1_STEPS_SYNTHETIC,
        batch_size=P1_BATCH_SIZE,
        seq_len=P1_SEQ_LEN,
        warmup_steps=int(P1_STEPS_SYNTHETIC * P1_WARMUP_RATIO),
        seed=P1_SYNTHETIC_SEED,
        device=device,
    )
    ref_batcher = ByteChunkBatcher(
        datasets["synthetic"]["train_chunks"],
        batch_size=P1_BATCH_SIZE,
        seed=P1_SYNTHETIC_SEED,
        device=device,
    )
    ref_result = train_lm(
        ref_model,
        ref_batcher,
        ref_spec,
        output_dir=ref_dir,
        metadata={"phase": "P1", "dataset": "synthetic", "arm": "core_107k_uninterrupted"},
        checkpoint_name="checkpoint.pt",
    )
    ref_val = _evaluate_model(ref_model, datasets["synthetic"]["validation_chunks"], device=device)
    ref_test = _evaluate_model(ref_model, datasets["synthetic"]["test_chunks"], device=device)
    ref_payload = {
        "dataset": "synthetic",
        "arm": "core_107k_uninterrupted",
        "seed": P1_SYNTHETIC_SEED,
        "parameter_count": _model_parameter_count(ref_model),
        "training": ref_result,
        "curve_summary": _training_curve_summary(ref_result),
        "validation": ref_val,
        "test": ref_test,
    }
    runs["synthetic"] = {
        f"seed_{P1_SYNTHETIC_SEED}": {
            "dense_107k": synthetic_dense,
            "core_107k": synthetic_resumed,
            "core_107k_uninterrupted": ref_payload,
        }
    }
    losses_match = [row["loss"] for row in synthetic_resumed["training"]["history"]] == [
        row["loss"] for row in ref_result["history"]
    ]
    lrs_match = [row["lr"] for row in synthetic_resumed["training"]["history"]] == [
        row["lr"] for row in ref_result["history"]
    ]
    resume_equivalence = {
        "losses_match_uninterrupted": bool(losses_match),
        "lrs_match_uninterrupted": bool(lrs_match),
        "validation_ce_diff": round(
            float(synthetic_resumed["validation"]["mean_cross_entropy"])
            - float(ref_val["mean_cross_entropy"]),
            10,
        ),
        "test_ce_diff": round(
            float(synthetic_resumed["test"]["mean_cross_entropy"])
            - float(ref_test["mean_cross_entropy"]),
            10,
        ),
        "resume_demo": synthetic_resumed["resume_demo"],
        "note": (
            "Resumed core_107k run uses stop_at_step=30 then resume to 60 on the same "
            "60-step LR horizon; compared against an uninterrupted 60-step reference."
        ),
    }
    # Aggregate per dataset/arm across seeds.
    aggregates: dict[str, Any] = {}
    for dataset in ("tinystories", "wikitext2", "synthetic"):
        aggregates[dataset] = {}
        arms = sorted(
            {
                arm
                for seed_runs in runs[dataset].values()
                for arm in seed_runs
                if arm != "core_107k_uninterrupted"
            }
        )
        for arm in arms:
            entries = []
            for seed_key, seed_runs in runs[dataset].items():
                if arm in seed_runs:
                    entries.append(seed_runs[arm])
            if not entries:
                continue
            aggregates[dataset][arm] = {
                "n_seeds": len(entries),
                "parameter_count": entries[0]["parameter_count"],
                "validation_ce_mean": round(
                    statistics.fmean(
                        float(item["validation"]["mean_cross_entropy"]) for item in entries
                    ),
                    8,
                ),
                "validation_ce_std": (
                    round(
                        statistics.stdev(
                            [float(item["validation"]["mean_cross_entropy"]) for item in entries]
                        ),
                        8,
                    )
                    if len(entries) > 1
                    else 0.0
                ),
                "validation_accuracy_mean": round(
                    statistics.fmean(
                        float(item["validation"]["next_byte_accuracy"]) for item in entries
                    ),
                    8,
                ),
                "test_ce_mean": round(
                    statistics.fmean(float(item["test"]["mean_cross_entropy"]) for item in entries),
                    8,
                ),
                "wall_clock_seconds_mean": round(
                    statistics.fmean(
                        float(
                            item["training"].get(
                                "total_wall_clock_seconds", item["training"]["wall_clock_seconds"]
                            )
                        )
                        for item in entries
                    ),
                    6,
                ),
                "tokens_per_second_mean": round(
                    statistics.fmean(
                        float(
                            item["training"].get(
                                "total_tokens_per_second", item["training"]["tokens_per_second"]
                            )
                        )
                        for item in entries
                    ),
                    3,
                ),
                "peak_vram_bytes_max": max(
                    (int(item["training"]["peak_vram_bytes"] or 0) for item in entries),
                    default=0,
                ),
            }
    hardware_cost = {
        "stage_seconds": round(time.perf_counter() - started, 6),
        "training_runs": sum(
            len([arm for arm in seed_runs if arm != "core_107k_uninterrupted"])
            for dataset_runs in runs.values()
            for seed_runs in dataset_runs.values()
        ),
        "total_supervised_tokens": sum(
            int(item["training"]["tokens_total"])
            for dataset_runs in runs.values()
            for seed_runs in dataset_runs.values()
            for item in seed_runs.values()
        ),
        "training_wall_clock_seconds": sum(
            float(
                item["training"].get(
                    "total_wall_clock_seconds", item["training"]["wall_clock_seconds"]
                )
            )
            for dataset_runs in runs.values()
            for seed_runs in dataset_runs.values()
            for item in seed_runs.values()
        ),
        "approx_training_flops_proxy": sum(
            int(item["training"]["compute_proxy"]["approx_training_flops_6P_per_token"])
            for dataset_runs in runs.values()
            for seed_runs in dataset_runs.values()
            for item in seed_runs.values()
        ),
        "peak_vram_bytes_max": max(
            (
                int(item["training"]["peak_vram_bytes"] or 0)
                for dataset_runs in runs.values()
                for seed_runs in dataset_runs.values()
                for item in seed_runs.values()
            ),
            default=0,
        ),
    }
    return {
        "protocol_version": PROTOCOL_VERSION,
        "phase": "P1",
        "status": "completed",
        "preregistration": PRE_REGISTRATION_REL,
        "environment": environment,
        "datasets": {
            name: {
                "provenance": data["provenance"],
                "baselines": baselines[name],
            }
            for name, data in datasets.items()
        },
        "protocol": {
            "seeds_real": list(P1_SEEDS),
            "seeds_synthetic": [P1_SYNTHETIC_SEED],
            "steps": {
                "tinystories": P1_STEPS_TINYSTORIES,
                "wikitext2": P1_STEPS_WIKITEXT,
                "synthetic": P1_STEPS_SYNTHETIC,
            },
            "batch_size": P1_BATCH_SIZE,
            "seq_len": P1_SEQ_LEN,
            "learning_rate": P1_LR,
            "min_lr_ratio": P1_MIN_LR_RATIO,
            "warmup_ratio": P1_WARMUP_RATIO,
            "weight_decay": 0.01,
            "grad_clip": 1.0,
            "eval_max_chunks": P1_EVAL_MAX_CHUNKS,
            "arms": P1_ARM_SPECS,
        },
        "runs": runs,
        "aggregates": aggregates,
        "resume_equivalence": resume_equivalence,
        "hardware_cost": hardware_cost,
    }


def _evaluate_task_with_wilson(
    model: torch.nn.Module,
    task_name: str,
    *,
    eval_seed: int,
    device: str,
    num_examples: int = 256,
    batch_size: int = 64,
) -> dict[str, Any]:
    spec = SYNTHETIC_TASKS[task_name]
    result = evaluate_task(
        model,
        task_name,
        num_examples=num_examples,
        seed=eval_seed,
        split="eval",
        batch_size=batch_size,
        device=device,
        pad_to=spec.seq_len,
    )
    positions = int(result["supervised_positions"])
    successes = int(round(float(result["next_byte_accuracy"]) * positions))
    result["next_byte_accuracy_wilson_95"] = wilson_interval(successes, positions)
    return result


def run_p2(
    output_root: Path,
    cache_dir: Path,
    device: str,
    environment: dict[str, Any],
) -> dict[str, Any]:
    started = time.perf_counter()
    task_results: dict[str, Any] = {}
    for task_index, task_name in enumerate(SYNTHETIC_TASKS):
        spec = SYNTHETIC_TASKS[task_name]
        eval_seed = 12345 + task_index * 101
        baselines = task_baseline_metrics(
            task_name,
            train_seed=777,
            eval_seed=888,
            num_train_examples=1024,
            num_eval_examples=256,
            smoothing=0.1,
        )
        # Untrained reference at the same eval seed.
        torch.manual_seed(P2_SEEDS[0])
        init_model = SynapseHybridCore(DEFAULT_CORE_CONFIG).to(torch.device(device))
        init_eval = _evaluate_task_with_wilson(
            init_model, task_name, eval_seed=eval_seed, device=device
        )
        seed_runs: dict[str, Any] = {}
        for seed in P2_SEEDS:
            run_dir = output_root / "p2" / task_name / f"seed_{seed}"
            run_dir.mkdir(parents=True, exist_ok=True)
            torch.manual_seed(int(seed))
            model = SynapseHybridCore(DEFAULT_CORE_CONFIG).to(torch.device(device))
            batcher = SyntheticTaskBatcher(
                task_name,
                batch_size=P2_BATCH_SIZE,
                seed=int(seed),
                split="train",
                device=device,
                pad_to=spec.seq_len,
            )
            train_spec = TrainSpec(
                steps=P2_STEPS,
                batch_size=P2_BATCH_SIZE,
                seq_len=spec.seq_len,
                learning_rate=P2_LR,
                min_lr_ratio=0.1,
                warmup_steps=P2_WARMUP,
                weight_decay=0.01,
                grad_clip=1.0,
                seed=int(seed),
                device=device,
                eval_every=0,
                checkpoint_every=0,
                logit_every=25,
            )
            training = train_lm(
                model,
                batcher,
                train_spec,
                output_dir=run_dir,
                metadata={
                    "phase": "P2",
                    "task": task_name,
                    "seed": int(seed),
                    "official_status": spec.official_status,
                },
                checkpoint_name="checkpoint.pt",
            )
            evaluation = _evaluate_task_with_wilson(
                model, task_name, eval_seed=eval_seed, device=device
            )
            seed_runs[str(seed)] = {
                "seed": int(seed),
                "training": training,
                "curve_summary": _training_curve_summary(training),
                "evaluation": evaluation,
            }
        entries = list(seed_runs.values())
        task_results[task_name] = {
            "official_status": spec.official_status,
            "description": spec.description,
            "origin": spec.origin,
            "seq_len": spec.seq_len,
            "answer_tokens_per_example": spec.answer_tokens_per_example,
            "eval_seed": eval_seed,
            "baselines": baselines,
            "initial_untrained_eval": init_eval,
            "runs": seed_runs,
            "aggregate": {
                "n_seeds": len(entries),
                "mean_cross_entropy_mean": round(
                    statistics.fmean(
                        float(item["evaluation"]["mean_cross_entropy"]) for item in entries
                    ),
                    8,
                ),
                "mean_cross_entropy_std": (
                    round(
                        statistics.stdev(
                            [float(item["evaluation"]["mean_cross_entropy"]) for item in entries]
                        ),
                        8,
                    )
                    if len(entries) > 1
                    else 0.0
                ),
                "next_byte_accuracy_mean": round(
                    statistics.fmean(
                        float(item["evaluation"]["next_byte_accuracy"]) for item in entries
                    ),
                    8,
                ),
                "exact_match_accuracy_mean": round(
                    statistics.fmean(
                        float(item["evaluation"]["exact_match_accuracy"]) for item in entries
                    ),
                    8,
                ),
                "wall_clock_seconds_mean": round(
                    statistics.fmean(
                        float(item["training"]["wall_clock_seconds"]) for item in entries
                    ),
                    6,
                ),
            },
        }
    text_benchmarks: dict[str, Any] = {}
    p1_path = output_root / "p1.json"
    p1_payload = _load_json(p1_path)
    if p1_payload is not None:
        for dataset in ("tinystories", "wikitext2"):
            dataset_out: dict[str, Any] = {
                "provenance": p1_payload["datasets"][dataset]["provenance"],
                "baselines_validation": p1_payload["datasets"][dataset]["baselines"]["validation"],
                "baselines_test": p1_payload["datasets"][dataset]["baselines"]["test"],
                "arms": p1_payload["aggregates"][dataset],
                "reference_to": str(p1_path),
            }
            text_benchmarks[dataset] = dataset_out
    else:
        text_benchmarks = {
            "status": "not_available_p1_json_missing",
            "note": "Run P1 before P2 to attach TinyStories/WikiText-2 results.",
        }
    hardware_cost = {
        "stage_seconds": round(time.perf_counter() - started, 6),
        "training_runs": sum(len(task["runs"]) for task in task_results.values()),
        "total_supervised_tokens": sum(
            int(run["training"]["tokens_total"])
            for task in task_results.values()
            for run in task["runs"].values()
        ),
        "training_wall_clock_seconds": sum(
            float(run["training"]["wall_clock_seconds"])
            for task in task_results.values()
            for run in task["runs"].values()
        ),
        "approx_training_flops_proxy": sum(
            int(run["training"]["compute_proxy"]["approx_training_flops_6P_per_token"])
            for task in task_results.values()
            for run in task["runs"].values()
        ),
        "peak_vram_bytes_max": max(
            (
                int(run["training"]["peak_vram_bytes"] or 0)
                for task in task_results.values()
                for run in task["runs"].values()
            ),
            default=0,
        ),
    }
    return {
        "protocol_version": PROTOCOL_VERSION,
        "phase": "P2",
        "status": "completed",
        "preregistration": PRE_REGISTRATION_REL,
        "environment": environment,
        "protocol": {
            "seeds": list(P2_SEEDS),
            "steps": P2_STEPS,
            "batch_size": P2_BATCH_SIZE,
            "learning_rate": P2_LR,
            "warmup_steps": P2_WARMUP,
            "eval_num_examples": 256,
            "baseline_train_examples": 1024,
            "baseline_eval_examples": 256,
            "model": "SynapseHybridCore(DEFAULT_CORE_CONFIG) 107073 params",
            "official_status_note": (
                "The six local byte-level tasks are NOT official benchmark harnesses; "
                "TinyStories/WikiText-2 are bounded subsets of official splits."
            ),
        },
        "synthetic_tasks": task_results,
        "text_benchmarks": text_benchmarks,
        "official_benchmark_registry": official_benchmark_registry(),
        "hardware_cost": hardware_cost,
    }


def paired_bootstrap_ci(
    diffs: list[float],
    *,
    n_resamples: int = 2000,
    confidence: float = 0.95,
    seed: int = 20261226,
) -> dict[str, Any]:
    """Deterministic percentile paired bootstrap CI for the mean difference."""
    clean = [float(value) for value in diffs]
    n = len(clean)
    if n == 0:
        return {"n": 0, "mean": None, "low": None, "high": None, "resamples": 0}
    rng = random.Random(int(seed))
    means = []
    for _ in range(int(n_resamples)):
        sample = [rng.choice(clean) for _ in range(n)]
        means.append(sum(sample) / n)
    means.sort()
    alpha = 1.0 - float(confidence)
    low_index = max(0, int(math.floor(alpha / 2.0 * (len(means) - 1))))
    high_index = min(len(means) - 1, int(math.ceil((1.0 - alpha / 2.0) * (len(means) - 1))))
    return {
        "n": n,
        "mean": round(sum(clean) / n, 8),
        "low": round(means[low_index], 8),
        "high": round(means[high_index], 8),
        "confidence": float(confidence),
        "resamples": int(n_resamples),
        "note": "percentile bootstrap over seed-paired differences; small n -> wide/rough CI",
    }


def _aggregate_architecture_runs(
    runs: list[dict[str, Any]],
) -> dict[str, Any]:
    arms = list(ARCHITECTURE_TABLE)
    seeds = sorted({int(run["seed"]) for run in runs})
    by_arm: dict[str, dict[int, dict[str, Any]]] = {arm: {} for arm in arms}
    for run in runs:
        by_arm[run["arm"]][int(run["seed"])] = run
    aggregate: dict[str, Any] = {}
    for arm in arms:
        arm_runs = [by_arm[arm][seed] for seed in seeds if seed in by_arm[arm]]
        val_ce = [float(run["validation"]["mean_cross_entropy"]) for run in arm_runs]
        test_ce = [float(run["test"]["mean_cross_entropy"]) for run in arm_runs]
        test_holdout_ce = [float(run["test"]["mean_cross_entropy"]) for run in arm_runs]
        aggregate[arm] = {
            "n_seeds": len(arm_runs),
            "parameter_count": arm_runs[0]["parameter_count"],
            "validation_ce": {
                "mean": round(statistics.fmean(val_ce), 8),
                "std": round(statistics.stdev(val_ce), 8) if len(val_ce) > 1 else 0.0,
                "min": round(min(val_ce), 8),
                "max": round(max(val_ce), 8),
            },
            "validation_accuracy": {
                "mean": round(
                    statistics.fmean(
                        float(run["validation"]["next_byte_accuracy"]) for run in arm_runs
                    ),
                    8,
                ),
            },
            "test_ce": {
                "mean": round(statistics.fmean(test_ce), 8),
                "std": round(statistics.stdev(test_ce), 8) if len(test_ce) > 1 else 0.0,
            },
            "official_valid_prefix_ce": {
                "mean": round(statistics.fmean(test_holdout_ce), 8),
                "std": (
                    round(statistics.stdev(test_holdout_ce), 8) if len(test_holdout_ce) > 1 else 0.0
                ),
            },
            "first_train_loss_mean": round(
                statistics.fmean(
                    float(run["curve_summary"]["first_train_loss"]) for run in arm_runs
                ),
                6,
            ),
            "last_train_loss_mean": round(
                statistics.fmean(
                    float(run["curve_summary"]["last_train_loss"]) for run in arm_runs
                ),
                6,
            ),
            "wall_clock_seconds_mean": round(
                statistics.fmean(float(run["training"]["wall_clock_seconds"]) for run in arm_runs),
                6,
            ),
            "tokens_per_second_mean": round(
                statistics.fmean(float(run["training"]["tokens_per_second"]) for run in arm_runs),
                3,
            ),
            "peak_vram_bytes_max": max(
                (int(run["training"]["peak_vram_bytes"] or 0) for run in arm_runs),
                default=0,
            ),
            "max_grad_norm": max(float(run["curve_summary"]["max_grad_norm"]) for run in arm_runs),
            "all_finite": all(bool(run["curve_summary"]["all_losses_finite"]) for run in arm_runs),
        }
    # Pairwise comparisons on validation CE. Sign convention: left - right;
    # negative means left has lower CE (better).
    comparisons: dict[str, Any] = {}
    for left_index, left in enumerate(arms):
        for right in arms[left_index + 1 :]:
            shared = [seed for seed in seeds if seed in by_arm[left] and seed in by_arm[right]]
            if not shared:
                continue
            diffs_left_minus_right = [
                float(by_arm[left][seed]["validation"]["mean_cross_entropy"])
                - float(by_arm[right][seed]["validation"]["mean_cross_entropy"])
                for seed in shared
            ]
            comparisons[f"{left}_minus_{right}"] = {
                "shared_seeds": shared,
                "ce_diff_left_minus_right": paired_bootstrap_ci(diffs_left_minus_right),
                "signflip": paired_signflip_test(diffs_left_minus_right),
            }
    dense = "dense_transformer"
    hybrid = "synapse_hybrid"
    shared_primary = [int(run["seed"]) for run in runs if run["arm"] == hybrid]
    diffs_dense_minus_hybrid = []
    for seed in shared_primary:
        if seed in by_arm[dense]:
            diffs_dense_minus_hybrid.append(
                float(by_arm[dense][seed]["validation"]["mean_cross_entropy"])
                - float(by_arm[hybrid][seed]["validation"]["mean_cross_entropy"])
            )
    primary_test = paired_signflip_test(diffs_dense_minus_hybrid)
    primary_ci = paired_bootstrap_ci(diffs_dense_minus_hybrid)
    primary_supported = bool(
        len(diffs_dense_minus_hybrid) >= 2
        and primary_test["p_value_exact"] is not None
        and float(primary_test["p_value_exact"]) < P3_ALPHA
        and float(primary_test["mean_diff"]) >= P3_MIN_EFFECT
    )
    secondary_contrasts = []
    for arm in arms:
        if arm == dense:
            continue
        shared = [seed for seed in seeds if seed in by_arm[dense] and seed in by_arm[arm]]
        diffs = [
            float(by_arm[arm][seed]["validation"]["mean_cross_entropy"])
            - float(by_arm[dense][seed]["validation"]["mean_cross_entropy"])
            for seed in shared
        ]
        test = paired_signflip_test(diffs)
        secondary_contrasts.append(
            {
                "arm": arm,
                "contrast": f"{arm}_minus_{dense}",
                "shared_seeds": shared,
                "ce_diff": paired_bootstrap_ci(diffs),
                "signflip": test,
                "exploratory": True,
            }
        )
    holm = holm_bonferroni(
        [item["signflip"]["p_value_exact"] for item in secondary_contrasts],
        alpha=P3_ALPHA,
    )
    for item, adjusted, rejected in zip(secondary_contrasts, holm["adjusted_p"], holm["rejected"]):
        item["holm_adjusted_p"] = adjusted
        item["holm_rejected"] = bool(rejected)
    return {
        "n_seeds": len(seeds),
        "seeds": seeds,
        "arms": aggregate,
        "pairwise_comparisons": comparisons,
        "primary_h3a": {
            "hypothesis": "held-out validation CE of synapse_hybrid < dense_transformer",
            "direction": "positive effect means dense_transformer CE minus synapse_hybrid CE",
            "metric": "validation_mean_cross_entropy",
            "n_paired_seeds": len(diffs_dense_minus_hybrid),
            "alpha": P3_ALPHA,
            "min_effect_nats": P3_MIN_EFFECT,
            "paired_diffs_dense_minus_hybrid": diffs_dense_minus_hybrid,
            "bootstrap_ci": primary_ci,
            "exact_signflip": primary_test,
            "supported_by_preregistered_rule": primary_supported,
            "conclusion": (
                "supported"
                if primary_supported
                else "not_confirmed_underpowered_or_effect_below_threshold"
            ),
        },
        "secondary_contrasts_vs_dense": secondary_contrasts,
        "secondary_holm": holm,
        "note": (
            "n=6 seeds: minimum attainable two-sided exact sign-flip p is 0.03125. "
            "A negative result or inconsistent direction must be reported honestly; "
            "no hybrid-superiority claim is made unless the pre-registered rule passes."
        ),
    }


def run_p3(
    output_root: Path,
    cache_dir: Path,
    device: str,
    environment: dict[str, Any],
) -> dict[str, Any]:
    started = time.perf_counter()
    data = _prepare_p1_dataset("tinystories", cache_dir)
    train_chunks = data["train_chunks"]
    validation_chunks = data["validation_chunks"]
    test_chunks = data["test_chunks"]
    metadata_arch = architecture_metadata()
    runs: list[dict[str, Any]] = []
    for arm in ARCHITECTURE_TABLE:
        for seed in P3_SEEDS:
            run_dir = output_root / "p3" / arm / f"seed_{seed}"
            run_dir.mkdir(parents=True, exist_ok=True)
            model = build_architecture(arm, seed=int(seed), device=device)
            spec = _lm_train_spec(
                steps=P3_STEPS,
                batch_size=P3_BATCH_SIZE,
                seq_len=P1_SEQ_LEN,
                warmup_steps=P3_WARMUP,
                seed=int(seed),
                device=device,
                learning_rate=P3_LR,
            )
            batcher = ByteChunkBatcher(
                train_chunks, batch_size=P3_BATCH_SIZE, seed=int(seed), device=device
            )
            training = train_lm(
                model,
                batcher,
                spec,
                output_dir=run_dir,
                metadata={
                    "phase": "P3",
                    "architecture": arm,
                    "architecture_spec": ARCHITECTURE_TABLE[arm],
                    "seed": int(seed),
                    "dataset_revision": "f54c09fd23315a6f9c86f9dc80f725de7d8f9c64",
                    "protocol": {
                        "steps": P3_STEPS,
                        "batch_size": P3_BATCH_SIZE,
                        "seq_len": P1_SEQ_LEN,
                        "learning_rate": P3_LR,
                        "warmup_steps": P3_WARMUP,
                    },
                },
                checkpoint_name="checkpoint.pt",
            )
            validation = _evaluate_model(
                model, validation_chunks, device=device, max_chunks=P3_EVAL_MAX_CHUNKS
            )
            test_eval = _evaluate_model(
                model, test_chunks, device=device, max_chunks=P3_EVAL_MAX_CHUNKS
            )
            runs.append(
                {
                    "arm": arm,
                    "seed": int(seed),
                    "parameter_count": _model_parameter_count(model),
                    "training": training,
                    "curve_summary": _training_curve_summary(training),
                    "validation": validation,
                    "test": test_eval,
                }
            )
    aggregate = _aggregate_architecture_runs(runs)
    hardware_cost = {
        "stage_seconds": round(time.perf_counter() - started, 6),
        "training_runs": len(runs),
        "total_supervised_tokens": sum(int(run["training"]["tokens_total"]) for run in runs),
        "training_wall_clock_seconds": sum(
            float(run["training"]["wall_clock_seconds"]) for run in runs
        ),
        "approx_training_flops_proxy": sum(
            int(run["training"]["compute_proxy"]["approx_training_flops_6P_per_token"])
            for run in runs
        ),
        "peak_vram_bytes_max": max(
            (int(run["training"]["peak_vram_bytes"] or 0) for run in runs), default=0
        ),
    }
    return {
        "protocol_version": PROTOCOL_VERSION,
        "phase": "P3",
        "status": "completed",
        "preregistration": PRE_REGISTRATION_REL,
        "environment": environment,
        "data": {
            "name": "tinystories",
            "provenance": data["provenance"],
            "train_chunks": int(train_chunks.shape[0]),
            "validation_chunks": int(validation_chunks.shape[0]),
            "test_chunks": int(test_chunks.shape[0]),
            "eval_max_chunks": P3_EVAL_MAX_CHUNKS,
        },
        "architecture_metadata": metadata_arch,
        "protocol": {
            "seeds": list(P3_SEEDS),
            "steps": P3_STEPS,
            "batch_size": P3_BATCH_SIZE,
            "seq_len": P1_SEQ_LEN,
            "learning_rate": P3_LR,
            "warmup_steps": P3_WARMUP,
            "min_lr_ratio": 0.1,
            "weight_decay": 0.01,
            "grad_clip": 1.0,
            "supervised_tokens_per_arm_seed": P3_STEPS * P3_BATCH_SIZE * (P1_SEQ_LEN - 1),
            "alpha": P3_ALPHA,
            "min_effect_nats": P3_MIN_EFFECT,
        },
        "runs": runs,
        "aggregate": aggregate,
        "hardware_cost": hardware_cost,
    }


def run_p4(
    output_root: Path,
    device: str,
    environment: dict[str, Any],
) -> dict[str, Any]:
    started = time.perf_counter()
    protocol = ContinualProtocol(
        tasks=("modular_arithmetic", "copy", "associative_recall"),
        steps_per_task=60,
        batch_size=64,
        learning_rate=3e-3,
        min_lr_ratio=0.1,
        warmup_steps=18,
        weight_decay=0.01,
        grad_clip=1.0,
        replay_fraction=0.5,
        eval_examples=256,
        eval_seed=9001,
        device=device,
        logit_every=15,
    )
    runs: list[dict[str, Any]] = []
    for arm in ("sequential", "joint", "replay"):
        for seed in P4_SEEDS:
            result = run_continual_arm(
                arm,
                protocol,
                seed=int(seed),
                output_dir=output_root / "p4" / arm / f"seed_{seed}",
                checkpoint_name="last.pt",
            )
            runs.append(result)
    summary = summarise_continual_runs(runs)
    hardware_cost = {
        "stage_seconds": round(time.perf_counter() - started, 6),
        "training_runs": len(runs),
        "total_supervised_tokens": sum(
            int(run["learning_efficiency"]["supervised_tokens"]) for run in runs
        ),
        "total_input_tokens": sum(
            int(run["learning_efficiency"]["total_input_tokens_all_arms_equal"]) for run in runs
        ),
        "training_wall_clock_seconds_sum": round(
            sum(float(run["learning_efficiency"]["wall_clock_seconds"]) for run in runs), 6
        ),
        "peak_vram_bytes_max": max((int(run["peak_vram_bytes"] or 0) for run in runs), default=0),
    }
    for arm_entry in summary["aggregated"].values():
        arm_entry["note"] = (
            "Point estimates across seeds; n=3 min two-sided exact sign-flip p=0.25 "
            "(exploratory/underpowered); replay exposure differs by design."
        )
    return {
        "protocol_version": PROTOCOL_VERSION,
        "phase": "P4",
        "status": "completed",
        "preregistration": PRE_REGISTRATION_REL,
        "environment": environment,
        "protocol": protocol.to_dict(),
        "runs": runs,
        "summary": summary,
        "hardware_cost": hardware_cost,
    }


def _aggregate_growth_runs(
    runs: list[dict[str, Any]],
) -> dict[str, Any]:
    arms = ("expand_transfer", "1m_scratch", "107k_continued")
    seeds = [int(run["seed"]) for run in runs]
    aggregate: dict[str, Any] = {"n_seeds": len(runs), "seeds": seeds, "arms": {}}
    for arm in arms:
        values_final = [float(run["arms"][arm]["final_eval"]["mean_cross_entropy"]) for run in runs]
        values_final_acc = [
            float(run["arms"][arm]["final_eval"]["next_byte_accuracy"]) for run in runs
        ]
        values_test = [float(run["test_metrics"][arm]["mean_cross_entropy"]) for run in runs]
        aggregate["arms"][arm] = {
            "parameter_count": runs[0]["arms"][arm]["parameter_count"],
            "final_validation_ce_mean": round(statistics.fmean(values_final), 8),
            "final_validation_ce_std": (
                round(statistics.stdev(values_final), 8) if len(values_final) > 1 else 0.0
            ),
            "final_validation_accuracy_mean": round(statistics.fmean(values_final_acc), 8),
            "final_test_ce_mean": round(statistics.fmean(values_test), 8),
            "final_test_ce_std": (
                round(statistics.stdev(values_test), 8) if len(values_test) > 1 else 0.0
            ),
            "total_wall_clock_seconds_mean": round(
                statistics.fmean(
                    float(run["arms"][arm]["total_compute"]["wall_clock_seconds"]) for run in runs
                ),
                6,
            ),
            "total_flops_proxy_mean": round(
                statistics.fmean(
                    float(run["arms"][arm]["total_compute"]["approx_training_flops_6P_per_token"])
                    for run in runs
                ),
                3,
            ),
            "total_supervised_tokens_mean": round(
                statistics.fmean(
                    float(run["arms"][arm]["total_compute"]["supervised_tokens"]) for run in runs
                ),
                3,
            ),
        }
    expand_final = [
        float(run["arms"]["expand_transfer"]["final_eval"]["mean_cross_entropy"]) for run in runs
    ]
    scratch_final = [
        float(run["arms"]["1m_scratch"]["final_eval"]["mean_cross_entropy"]) for run in runs
    ]
    expanded_minus_scratch = [a - b for a, b in zip(expand_final, scratch_final)]
    expand_wall = [
        float(run["arms"]["expand_transfer"]["total_compute"]["wall_clock_seconds"]) for run in runs
    ]
    scratch_wall = [
        float(run["arms"]["1m_scratch"]["total_compute"]["wall_clock_seconds"]) for run in runs
    ]
    expand_flops = [
        int(run["arms"]["expand_transfer"]["total_compute"]["approx_training_flops_6P_per_token"])
        for run in runs
    ]
    scratch_flops = [
        int(run["arms"]["1m_scratch"]["total_compute"]["approx_training_flops_6P_per_token"])
        for run in runs
    ]
    aggregate["h5_comparisons"] = {
        "h5a_function_preservation_all_seeds": all(
            bool(run["expansion"]["function_preservation"]["function_preserved"]) for run in runs
        ),
        "h5a_immediate_eval_equal_all_seeds": all(
            bool(run["comparisons"]["expansion_immediate_ce_equals_107k_phase1_ce"]) for run in runs
        ),
        "h5b_expand_less_flops_than_scratch_all_seeds": all(
            e < s for e, s in zip(expand_flops, scratch_flops)
        ),
        "h5b_expand_less_wall_than_scratch_all_seeds": all(
            e < s for e, s in zip(expand_wall, scratch_wall)
        ),
        "h5c_expanded_minus_scratch_final_ce": {
            "seed_pairs": expanded_minus_scratch,
            "mean_diff": round(statistics.fmean(expanded_minus_scratch), 8),
            "signflip": paired_signflip_test(expanded_minus_scratch),
            "note": (
                "n=2 seeds; two-sided exact sign-flip min p=0.5; descriptive only, "
                "no inferential superiority claim possible."
            ),
        },
        "h5d_immediate_equals_source_phase1_ce": all(
            bool(run["comparisons"]["expansion_immediate_ce_equals_107k_phase1_ce"]) for run in runs
        ),
    }
    return aggregate


def run_p5(
    output_root: Path,
    cache_dir: Path,
    device: str,
    environment: dict[str, Any],
) -> dict[str, Any]:
    started = time.perf_counter()
    data = _prepare_p1_dataset("tinystories", cache_dir)
    train_chunks = data["train_chunks"]
    validation_chunks = data["validation_chunks"]
    test_chunks = data["test_chunks"]
    base_protocol = GrowthProtocol(
        pretrain_steps=60,
        continuation_steps=60,
        batch_size=128,
        seq_len=128,
        learning_rate=1e-3,
        min_lr_ratio=0.1,
        warmup_steps=6,
        weight_decay=0.01,
        grad_clip=1.0,
        eval_every=20,
        eval_batch_size=64,
        eval_max_chunks=256,
        seed=P5_SEEDS[0],
        device=device,
    )
    runs: list[dict[str, Any]] = []
    for seed in P5_SEEDS:
        protocol = dataclasses.replace(base_protocol, seed=int(seed))
        result = run_growth_experiment(
            protocol,
            train_chunks,
            validation_chunks,
            test_chunks=test_chunks,
            output_dir=output_root / "p5" / f"seed_{seed}",
            metadata={
                "phase": "P5",
                "seed": int(seed),
                "dataset": data["provenance"],
            },
        )
        result["seed"] = int(seed)
        runs.append(result)
    aggregate = _aggregate_growth_runs(runs)
    hardware_cost = {
        "stage_seconds": round(time.perf_counter() - started, 6),
        "seeds": list(P5_SEEDS),
        "arms_per_seed": 3,
        "total_arm_runs": len(runs) * 3,
        "arms_total_compute_wall_clock_seconds_sum": round(
            sum(
                float(run["arms"][arm]["total_compute"]["wall_clock_seconds"])
                for run in runs
                for arm in ("expand_transfer", "1m_scratch", "107k_continued")
            ),
            6,
        ),
        "peak_vram_bytes_max": max(
            (
                max(
                    int(run["arms"][arm][phase]["peak_vram_bytes"] or 0)
                    for arm in ("expand_transfer", "1m_scratch", "107k_continued")
                    for phase in ("phase1", "phase2")
                )
                for run in runs
            ),
            default=0,
        ),
    }
    return {
        "protocol_version": PROTOCOL_VERSION,
        "phase": "P5",
        "status": "completed",
        "preregistration": PRE_REGISTRATION_REL,
        "environment": environment,
        "protocol": base_protocol.to_dict(),
        "models": runs[0]["models"],
        "data": runs[0]["data"],
        "runs": runs,
        "aggregate": aggregate,
        "hardware_cost": hardware_cost,
    }


STAGE_FUNCTIONS = {
    "p1": "run_p1",
    "p2": "run_p2",
    "p3": "run_p3",
    "p4": "run_p4",
    "p5": "run_p5",
}


def _dry_run_plan(stages: list[str], device: str) -> dict[str, Any]:
    counts = architecture_parameter_counts()
    return {
        "protocol_version": PROTOCOL_VERSION,
        "dry_run": True,
        "preregistration": PRE_REGISTRATION_REL,
        "stages": stages,
        "resolved_device": _resolve_device(device),
        "estimated_wall_clock_budget": {
            "p1": "~16 min GPU",
            "p2": "~7 min GPU",
            "p3": "~22 min GPU",
            "p4": "~8 min GPU",
            "p5": "~12 min GPU",
            "total": "~65 min (owner budget 60-90 min)",
        },
        "p1": {
            "datasets": ["tinystories", "wikitext2", "synthetic"],
            "seeds": list(P1_SEEDS),
            "steps": {
                "tinystories": P1_STEPS_TINYSTORIES,
                "wikitext2": P1_STEPS_WIKITEXT,
                "synthetic": P1_STEPS_SYNTHETIC,
            },
            "batch_size": P1_BATCH_SIZE,
            "seq_len": P1_SEQ_LEN,
            "parameter_counts": {
                "core_107k": 107073,
                "core_1m": 1000249,
                "dense_107k": 107035,
                "dense_1m": 1000211,
            },
        },
        "p2": {
            "local_tasks": sorted(SYNTHETIC_TASKS),
            "seeds": list(P2_SEEDS),
            "steps": P2_STEPS,
            "batch_size": P2_BATCH_SIZE,
            "official_benchmarks_status": "verified_not_run",
        },
        "p3": {
            "arms": counts,
            "seeds": list(P3_SEEDS),
            "steps": P3_STEPS,
            "batch_size": P3_BATCH_SIZE,
            "alpha": P3_ALPHA,
            "min_effect_nats": P3_MIN_EFFECT,
        },
        "p4": {
            "arms": ["sequential", "joint", "replay"],
            "seeds": list(P4_SEEDS),
            "protocol": ContinualProtocol(device=_resolve_device(device)).to_dict(),
        },
        "p5": {
            "source_parameters": 107073,
            "target_parameters": 1000249,
            "seeds": list(P5_SEEDS),
            "protocol": GrowthProtocol(device=_resolve_device(device)).to_dict(),
        },
        "no_repository_writes": True,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir", required=True, help="external output directory (must be outside repo)"
    )
    parser.add_argument(
        "--cache-dir",
        default=None,
        help="external dataset cache directory (default: <temp>/opencode/phase11_cache)",
    )
    parser.add_argument("--device", default="cuda", choices=["auto", "cpu", "cuda"])
    parser.add_argument(
        "--stages",
        default="p1,p2,p3,p4,p5",
        help="comma-separated subset of p1,p2,p3,p4,p5",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print fixed plan JSON without running experiments or writing outputs",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    stages = [part.strip().lower() for part in args.stages.split(",") if part.strip()]
    if not stages:
        raise ValueError("no stages selected")
    for stage in stages:
        if stage not in STAGE_FUNCTIONS:
            raise ValueError(
                f"unknown stage {stage!r}; expected subset of {sorted(STAGE_FUNCTIONS)}"
            )
    device = _resolve_device(args.device)
    if args.dry_run:
        print(
            json.dumps(
                json_safe(_dry_run_plan(stages, device)),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    output_root = _validate_outside_repo(args.output_dir, "output-dir")
    cache_dir = (
        _validate_outside_repo(args.cache_dir, "cache-dir")
        if args.cache_dir is not None
        else _validate_outside_repo(
            Path(tempfile.gettempdir()) / "opencode" / "phase11_cache", "cache-dir"
        )
    )
    output_root.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    environment = _environment_info(device)
    _write_json(output_root / "environment.json", environment)
    summary_path = output_root / "phase11_summary.json"
    previous_summary = _load_json(summary_path) or {}
    stage_index: dict[str, Any] = dict(previous_summary.get("stages") or {})
    all_requested = list(
        dict.fromkeys(list(previous_summary.get("stages_requested") or []) + stages)
    )
    for stage in stages:
        stage_started = time.perf_counter()
        print(f"[phase11] starting {stage} -> {output_root}", flush=True)
        if stage == "p1":
            payload = run_p1(output_root, cache_dir, device, environment)
        elif stage == "p2":
            payload = run_p2(output_root, cache_dir, device, environment)
        elif stage == "p3":
            payload = run_p3(output_root, cache_dir, device, environment)
        elif stage == "p4":
            payload = run_p4(output_root, device, environment)
        elif stage == "p5":
            payload = run_p5(output_root, cache_dir, device, environment)
        else:  # pragma: no cover
            raise ValueError(stage)
        elapsed = round(time.perf_counter() - stage_started, 6)
        payload["stage_wall_clock_seconds"] = elapsed
        path = output_root / f"{stage}.json"
        _write_json(path, payload)
        stage_index[stage] = {
            "path": str(path),
            "sha256": sha256_file(path),
            "status": payload.get("status"),
            "stage_wall_clock_seconds": elapsed,
            "hardware_cost": payload.get("hardware_cost"),
            "stage_wall_clock_started_at_unix": round(time.time() - elapsed, 3),
        }
        print(
            f"[phase11] finished {stage} in {elapsed:.1f}s; saved {path}",
            flush=True,
        )
        # Write an incremental summary after each stage so partial runs remain auditable.
        complete = set(STAGE_FUNCTIONS).issubset(stage_index)
        _write_json(
            summary_path,
            {
                "protocol_version": PROTOCOL_VERSION,
                "status": "completed" if complete else "partial",
                "preregistration": PRE_REGISTRATION_REL,
                "environment": environment,
                "stages_requested": all_requested,
                "stages": stage_index,
            },
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

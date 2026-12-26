"""Phase 11 P5 controlled growth / weight-transfer experiment (EXPERIMENTAL).

Compares a 1M-parameter own hybrid core trained from scratch with a 107K core
trained first and then expanded to 1M by expert-width growth with compatible
weight transfer (exact function preservation; zero incoming rows, deterministic
small nonzero outgoing columns to avoid dead new units).

All arms are standalone isolated candidate models created in memory; no
trusted/active base model, adapter, registry entry or serving path is touched.
"""

from __future__ import annotations

import copy
import hashlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import torch

from synapse.neural_core.config import CoreConfig
from synapse.neural_core.experiments import (
    ByteChunkBatcher,
    TrainSpec,
    evaluate_lm,
    json_safe,
    sha256_file,
    train_lm,
)
from synapse.neural_core.model import SynapseHybridCore

PROTOCOL_VERSION = "1.0"
SYMMETRY_BREAK_STD = 0.02

CONFIG_107K = CoreConfig()
CONFIG_1M = CoreConfig(
    dim=48,
    layers=2,
    heads=4,
    max_seq_len=128,
    experts=4,
    expert_hidden=1215,
    top_k=1,
)

assert SynapseHybridCore(CONFIG_107K).parameter_count() == 107_073
# The exact count is returned by count_parameters below; keep this test-time
# assertion in the experiment helper tests rather than hard-coding a stale
# value after config edits.


def count_parameters(model: torch.nn.Module) -> int:
    counter = getattr(model, "parameter_count", None)
    if callable(counter):
        return int(counter())
    return int(sum(parameter.numel() for parameter in model.parameters()))


def _configs_compatible_for_width_growth(source: CoreConfig, target: CoreConfig) -> bool:
    source_dict = source.to_dict()
    target_dict = target.to_dict()
    source_dict.pop("protocol_version", None)
    target_dict.pop("protocol_version", None)
    for key in source_dict:
        if key == "expert_hidden":
            continue
        if source_dict[key] != target_dict[key]:
            return False
    return int(target.expert_hidden) >= int(source.expert_hidden)


def _outgoing_columns_expanded(source_tensor: torch.Tensor, target_tensor: torch.Tensor) -> bool:
    """True for an expanded 2D outgoing projection (extra hidden columns)."""
    return bool(
        source_tensor.ndim == 2
        and target_tensor.ndim == 2
        and target_tensor.shape[0] == source_tensor.shape[0]
        and target_tensor.shape[1] > source_tensor.shape[1]
    )


def _deterministic_symmetry_values(
    *,
    rows: int,
    cols: int,
    key: str,
    dtype: torch.dtype,
    std: float,
) -> torch.Tensor:
    digest = hashlib.sha256(f"phase11-symmetry-break:{key}".encode("utf-8")).digest()
    seed = int.from_bytes(digest[:8], "big") % (2**63 - 1)
    generator = torch.Generator(device="cpu").manual_seed(seed)
    values = torch.randn((rows, cols), generator=generator, dtype=torch.float32) * float(std)
    return values.to(dtype=dtype)


def transfer_weights_into(
    source: torch.nn.Module,
    target: torch.nn.Module,
    *,
    require_expansion: bool = True,
    symmetry_break_std: float = SYMMETRY_BREAK_STD,
) -> dict[str, Any]:
    """Copy compatible tensors and initialize expanded coordinates safely.

    New incoming rows/biases are zero, so for SiLU MLPs new hidden
    pre-activations are exactly zero and function preservation is exact.  New
    outgoing columns of expanded 2D projections receive deterministic small
    Gaussian values (seed derived from the parameter key) so the new units
    are not trapped at the dead ``zero-in -> zero-out`` saddle: gradients reach
    the new incoming rows on the first backward pass and the outgoing columns
    on the next step.  Setting ``symmetry_break_std=0`` restores pure zero
    padding (kept only for diagnostics/ablation).
    """
    if symmetry_break_std < 0.0:
        raise ValueError("symmetry_break_std must be non-negative")
    source_state = source.state_dict()
    target_state = target.state_dict()
    if list(source_state) != list(target_state):
        raise ValueError("source and target state_dict keys differ")
    new_state: dict[str, torch.Tensor] = {}
    copied_tensors: list[str] = []
    expanded_tensors: list[dict[str, Any]] = []
    copied_numel = 0
    padded_numel = 0
    zero_init_numel = 0
    symmetry_break_numel = 0
    for key, source_tensor in source_state.items():
        target_tensor = target_state[key]
        if source_tensor.shape == target_tensor.shape:
            new_state[key] = source_tensor.detach().cpu().clone()
            copied_tensors.append(key)
            copied_numel += int(source_tensor.numel())
            continue
        dominates = source_tensor.ndim == target_tensor.ndim and all(
            target_dim >= source_dim
            for source_dim, target_dim in zip(source_tensor.shape, target_tensor.shape)
        )
        if not dominates:
            raise ValueError(
                f"incompatible tensor {key}: source {tuple(source_tensor.shape)} "
                f"target {tuple(target_tensor.shape)}"
            )
        if not require_expansion:
            raise ValueError(f"unexpected shape expansion for {key}")
        expanded = torch.zeros(target_tensor.shape, dtype=source_tensor.dtype, device="cpu")
        slices = tuple(slice(0, int(dim)) for dim in source_tensor.shape)
        expanded[slices] = source_tensor.detach().cpu()
        copied = int(source_tensor.numel())
        padded = int(expanded.numel()) - copied
        tensor_break_numel = 0
        if symmetry_break_std > 0.0 and _outgoing_columns_expanded(source_tensor, target_tensor):
            new_cols = int(target_tensor.shape[1]) - int(source_tensor.shape[1])
            values = _deterministic_symmetry_values(
                rows=int(target_tensor.shape[0]),
                cols=new_cols,
                key=key,
                dtype=source_tensor.dtype,
                std=float(symmetry_break_std),
            )
            expanded[:, int(source_tensor.shape[1]) :] = values
            tensor_break_numel = int(values.numel())
        tensor_zero_numel = padded - tensor_break_numel
        new_state[key] = expanded
        copied_tensors.append(key)
        copied_numel += copied
        padded_numel += padded
        zero_init_numel += tensor_zero_numel
        symmetry_break_numel += tensor_break_numel
        expanded_tensors.append(
            {
                "key": key,
                "source_shape": list(source_tensor.shape),
                "target_shape": list(target_tensor.shape),
                "copied_numel": copied,
                "padded_numel": padded,
                "zero_init_numel": tensor_zero_numel,
                "symmetry_break_numel": tensor_break_numel,
                "init": ("small_random_outgoing_columns" if tensor_break_numel else "zero"),
            }
        )
    if require_expansion and not expanded_tensors:
        raise ValueError("no expanded tensors were produced")
    target.load_state_dict(new_state, strict=True)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "keys": len(new_state),
        "copied_tensors": copied_tensors,
        "expanded_tensors": expanded_tensors,
        "copied_numel": copied_numel,
        "padded_numel": padded_numel,
        "zero_padded_numel": zero_init_numel,
        "symmetry_break_numel": symmetry_break_numel,
        "symmetry_break": {
            "method": "deterministic_small_random_outgoing_columns",
            "std": float(symmetry_break_std),
            "seed_namespace": "phase11-symmetry-break:<state_dict_key>",
        },
        "source_parameter_count": count_parameters(source),
        "target_parameter_count": count_parameters(target),
        "weight_tying_preserved": bool(
            getattr(target, "lm_head", None) is not None
            and target.lm_head.weight is target.token_embedding.weight
        ),
    }


def expand_expert_width(
    source_model: SynapseHybridCore,
    target_config: CoreConfig | None = None,
) -> tuple[SynapseHybridCore, dict[str, Any]]:
    """Build a wider expert model and transfer source weights into it."""
    target_config = target_config or CONFIG_1M
    if not _configs_compatible_for_width_growth(source_model.config, target_config):
        raise ValueError(
            "target config must match source except for a non-decreasing expert_hidden"
        )
    # Construct without relying on global RNG consumption semantics.
    target = SynapseHybridCore(target_config)
    audit = transfer_weights_into(source_model, target, require_expansion=True)
    return target, audit


@torch.no_grad()
def verify_function_preservation(
    source_model: torch.nn.Module,
    expanded_model: torch.nn.Module,
    *,
    batch_size: int = 2,
    seq_len: int = 32,
    seed: int = 7,
    device: str | torch.device = "cpu",
) -> dict[str, Any]:
    """Compare logits/losses of source and expanded model on the same batch."""
    device = torch.device(device)
    source = copy.deepcopy(source_model).to(device).eval()
    expanded = copy.deepcopy(expanded_model).to(device).eval()
    generator = torch.Generator().manual_seed(int(seed))
    ids = torch.randint(1, 256, (batch_size, seq_len), generator=generator).to(device)
    labels = ids.clone()
    attention_mask = torch.ones((batch_size, seq_len), dtype=torch.bool, device=device)
    lm_weight = torch.ones(batch_size, dtype=torch.float32, device=device)
    value_targets = torch.full((batch_size,), float("nan"), dtype=torch.float32, device=device)
    common = dict(
        input_ids=ids,
        attention_mask=attention_mask,
        labels=labels,
        lm_weight=lm_weight,
        value_targets=value_targets,
    )
    source_out = source(**common)
    expanded_out = expanded(**common)
    logit_diff = float((source_out["logits"] - expanded_out["logits"]).abs().max().item())
    loss_diff = float((source_out["loss"] - expanded_out["loss"]).abs().item())
    lm_diff = float((source_out["lm_loss"] - expanded_out["lm_loss"]).abs().item())
    return {
        "protocol_version": PROTOCOL_VERSION,
        "batch_size": int(batch_size),
        "seq_len": int(seq_len),
        "seed": int(seed),
        "max_abs_logit_diff": logit_diff,
        "abs_loss_diff": loss_diff,
        "abs_lm_loss_diff": lm_diff,
        "function_preserved": bool(logit_diff <= 1e-6 and loss_diff <= 1e-6),
    }


@dataclass(frozen=True)
class GrowthProtocol:
    pretrain_steps: int = 100
    continuation_steps: int = 100
    batch_size: int = 16
    seq_len: int = 128
    learning_rate: float = 3e-4
    min_lr_ratio: float = 0.1
    warmup_steps: int = 10
    weight_decay: float = 0.01
    grad_clip: float = 1.0
    eval_every: int = 25
    eval_batch_size: int = 16
    eval_max_chunks: int | None = None
    seed: int = 42
    device: str = "cpu"

    def __post_init__(self) -> None:
        for name in (
            "pretrain_steps",
            "continuation_steps",
            "batch_size",
            "seq_len",
            "warmup_steps",
            "eval_batch_size",
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.seq_len < 2:
            raise ValueError("seq_len must be >= 2")
        if self.learning_rate <= 0.0:
            raise ValueError("learning_rate must be positive")
        if not 0.0 <= self.min_lr_ratio <= 1.0:
            raise ValueError("min_lr_ratio must be in [0, 1]")
        if self.eval_every < 0:
            raise ValueError("eval_every must be non-negative")
        if self.device == "auto":
            raise ValueError("GrowthProtocol requires an explicit device")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"protocol_version": PROTOCOL_VERSION}


class _OffsetBatcher:
    """Shift a ByteChunkBatcher's step stream by a fixed offset."""

    def __init__(self, inner: ByteChunkBatcher, offset: int) -> None:
        self.inner = inner
        self.offset = int(offset)

    def batch(self, step: int) -> dict[str, torch.Tensor]:
        return self.inner.batch(int(step) + self.offset)


def _save_state_dict_checkpoint(
    path: Path,
    model: torch.nn.Module,
    *,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "protocol_version": PROTOCOL_VERSION,
        "model_state": {key: value.detach().cpu() for key, value in model.state_dict().items()},
        "metadata": json_safe(metadata),
    }
    temp_path = path.with_suffix(path.suffix + ".tmp")
    torch.save(payload, temp_path)
    temp_path.replace(path)
    return {
        "path": str(path),
        "bytes": path.stat().st_size,
        "sha256": sha256_file(path),
    }


def _eval_curve_entry(step: int, evaluation: dict[str, Any]) -> dict[str, Any]:
    return {
        "step": int(step),
        "mean_cross_entropy": evaluation["mean_cross_entropy"],
        "perplexity": evaluation["perplexity"],
        "bits_per_byte": evaluation["bits_per_byte"],
        "next_byte_accuracy": evaluation["next_byte_accuracy"],
        "top5_accuracy": evaluation["top5_accuracy"],
    }


def _train_phase(
    model: SynapseHybridCore,
    batcher: Any,
    protocol: GrowthProtocol,
    *,
    steps: int,
    global_step_offset: int,
    output_dir: Path,
    eval_chunks: torch.Tensor,
    seed: int,
    metadata: dict[str, Any],
    checkpoint_name: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    curve: list[dict[str, Any]] = []

    def eval_fn(local_step: int, current: torch.nn.Module) -> dict[str, Any]:
        evaluation = evaluate_lm(
            current,
            eval_chunks,
            batch_size=protocol.eval_batch_size,
            device=protocol.device,
            max_chunks=protocol.eval_max_chunks,
        )
        entry = _eval_curve_entry(global_step_offset + int(local_step), evaluation)
        curve.append(entry)
        return entry

    spec = TrainSpec(
        steps=int(steps),
        batch_size=protocol.batch_size,
        seq_len=protocol.seq_len,
        learning_rate=protocol.learning_rate,
        min_lr_ratio=protocol.min_lr_ratio,
        warmup_steps=min(protocol.warmup_steps, int(steps)),
        weight_decay=protocol.weight_decay,
        grad_clip=protocol.grad_clip,
        seed=int(seed),
        device=protocol.device,
        eval_every=protocol.eval_every,
        checkpoint_every=0,
        logit_every=max(1, int(steps) // 10 or 1),
    )
    result = train_lm(
        model,
        batcher,
        spec,
        output_dir=output_dir,
        eval_fn=eval_fn if protocol.eval_every > 0 else None,
        metadata=metadata,
        checkpoint_name=checkpoint_name,
    )
    return result, curve


def _phase_summary(result: dict[str, Any]) -> dict[str, Any]:
    return {
        "steps": result["steps"],
        "wall_clock_seconds": result["wall_clock_seconds"],
        "tokens_total": result["tokens_total"],
        "tokens_per_second": result["tokens_per_second"],
        "parameter_count": result["parameter_count"],
        "peak_vram_bytes": result["peak_vram_bytes"],
        "process_rss_bytes": result["process_rss_bytes"],
        "checkpoint": result["checkpoint"],
        "compute_proxy": result["compute_proxy"],
        "device": result["device"],
        "device_name": result["device_name"],
    }


def _total_compute(phase_results: list[dict[str, Any]]) -> dict[str, Any]:
    tokens = sum(int(result["tokens_total"]) for result in phase_results)
    wall = sum(float(result["wall_clock_seconds"]) for result in phase_results)
    flops = sum(
        int(result["compute_proxy"]["approx_training_flops_6P_per_token"])
        for result in phase_results
    )
    return {
        "steps": sum(int(result["steps"]) for result in phase_results),
        "supervised_tokens": tokens,
        "wall_clock_seconds": round(wall, 6),
        "tokens_per_second": round(tokens / max(1e-9, wall), 3),
        "approx_training_flops_6P_per_token": flops,
        "peak_vram_bytes": max(
            (int(result["peak_vram_bytes"] or 0) for result in phase_results),
            default=0,
        ),
        "note": (
            "6*P*supervised_tokens proxy is a dense-equivalent FLOPs proxy; "
            "the own MoE computes every expert in its forward pass."
        ),
    }


def _curve_ce_at_or_below(
    curve: list[dict[str, Any]],
    *,
    threshold_ce: float,
    global_step_offset: int,
    step_tokens: int,
) -> dict[str, Any] | None:
    for entry in sorted(curve, key=lambda item: item["step"]):
        if float(entry["mean_cross_entropy"]) <= threshold_ce:
            local_steps = int(entry["step"]) - int(global_step_offset)
            return {
                "step": int(entry["step"]),
                "local_steps": max(0, local_steps),
                "tokens": max(0, local_steps) * int(step_tokens),
                "mean_cross_entropy": entry["mean_cross_entropy"],
            }
    return None


def run_growth_experiment(
    protocol: GrowthProtocol,
    train_chunks: torch.Tensor,
    eval_chunks: torch.Tensor,
    *,
    output_dir: str | Path,
    test_chunks: torch.Tensor | None = None,
    metadata: dict[str, Any] | None = None,
    source_config: CoreConfig = CONFIG_107K,
    target_config: CoreConfig = CONFIG_1M,
) -> dict[str, Any]:
    """Run the controlled source -> target growth comparison on fixed text chunks."""
    if not _configs_compatible_for_width_growth(source_config, target_config):
        raise ValueError("target_config must differ from source_config only by wider experts")
    if train_chunks.ndim != 2 or eval_chunks.ndim != 2:
        raise ValueError("train_chunks and eval_chunks must be [num_chunks, seq_len]")
    if int(train_chunks.shape[1]) != protocol.seq_len:
        raise ValueError("train_chunks seq_len does not match protocol.seq_len")
    if int(eval_chunks.shape[1]) != protocol.seq_len:
        raise ValueError("eval_chunks seq_len does not match protocol.seq_len")
    if test_chunks is not None and int(test_chunks.shape[1]) != protocol.seq_len:
        raise ValueError("test_chunks seq_len does not match protocol.seq_len")
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    device = protocol.device
    step_tokens = protocol.batch_size * protocol.seq_len

    # Phase 1: source pretraining and target scratch phase 1 on the same stream.
    torch.manual_seed(protocol.seed)
    model_107k = SynapseHybridCore(source_config).to(device)
    batcher_phase1 = ByteChunkBatcher(
        train_chunks, batch_size=protocol.batch_size, seed=protocol.seed, device=device
    )
    result_107k_phase1, curve_107k_phase1 = _train_phase(
        model_107k,
        batcher_phase1,
        protocol,
        steps=protocol.pretrain_steps,
        global_step_offset=0,
        output_dir=root / "phase1_107k",
        eval_chunks=eval_chunks,
        seed=protocol.seed,
        metadata={"phase": "P5", "arm": "source_pretrain", "model_config": source_config.to_dict()},
        checkpoint_name="phase1.pt",
    )
    eval_107k_phase1 = evaluate_lm(
        model_107k,
        eval_chunks,
        batch_size=protocol.eval_batch_size,
        device=device,
        max_chunks=protocol.eval_max_chunks,
    )
    torch.manual_seed(protocol.seed)
    model_scratch = SynapseHybridCore(target_config).to(device)
    result_1m_phase1, curve_1m_phase1 = _train_phase(
        model_scratch,
        batcher_phase1,
        protocol,
        steps=protocol.pretrain_steps,
        global_step_offset=0,
        output_dir=root / "phase1_1m_scratch",
        eval_chunks=eval_chunks,
        seed=protocol.seed,
        metadata={
            "phase": "P5",
            "arm": "target_scratch_phase1",
            "model_config": target_config.to_dict(),
        },
        checkpoint_name="phase1.pt",
    )
    eval_1m_scratch_phase1 = evaluate_lm(
        model_scratch,
        eval_chunks,
        batch_size=protocol.eval_batch_size,
        device=device,
        max_chunks=protocol.eval_max_chunks,
    )

    # Expansion: source -> target by expert-width growth + compatible weight transfer.
    model_expanded, transfer_audit = expand_expert_width(model_107k, target_config)
    model_expanded = model_expanded.to(device)
    preservation = verify_function_preservation(
        model_107k,
        model_expanded,
        batch_size=2,
        seq_len=min(32, protocol.seq_len),
        seed=protocol.seed,
        device=device,
    )
    eval_expanded_immediate = evaluate_lm(
        model_expanded,
        eval_chunks,
        batch_size=protocol.eval_batch_size,
        device=device,
        max_chunks=protocol.eval_max_chunks,
    )
    expanded_initial_checkpoint = _save_state_dict_checkpoint(
        root / "expanded_1m_initial.pt",
        model_expanded,
        metadata={
            "phase": "P5",
            "arm": "expand_transfer_initial",
            "source_checkpoint": result_107k_phase1["checkpoint"],
            "transfer_audit": transfer_audit,
            "function_preservation": preservation,
        },
    )

    # Phase 2: continue expanded, scratch and 107K with identical stream/schedule.
    phase2_batcher = _OffsetBatcher(
        ByteChunkBatcher(
            train_chunks,
            batch_size=protocol.batch_size,
            seed=protocol.seed,
            device=device,
        ),
        offset=protocol.pretrain_steps,
    )
    phase2_meta = {
        "phase": "P5",
        "phase2_global_step_offset": protocol.pretrain_steps,
        "continuation_steps": protocol.continuation_steps,
        "stream_offset": protocol.pretrain_steps,
    }
    result_expanded_phase2, curve_expanded_phase2 = _train_phase(
        model_expanded,
        phase2_batcher,
        protocol,
        steps=protocol.continuation_steps,
        global_step_offset=protocol.pretrain_steps,
        output_dir=root / "phase2_expand_transfer",
        eval_chunks=eval_chunks,
        seed=protocol.seed + 1,
        metadata={
            **phase2_meta,
            "arm": "expand_transfer",
            "model_config": target_config.to_dict(),
            "transfer_audit": transfer_audit,
        },
        checkpoint_name="phase2.pt",
    )
    eval_expanded_final = evaluate_lm(
        model_expanded,
        eval_chunks,
        batch_size=protocol.eval_batch_size,
        device=device,
        max_chunks=protocol.eval_max_chunks,
    )
    result_scratch_phase2, curve_scratch_phase2 = _train_phase(
        model_scratch,
        phase2_batcher,
        protocol,
        steps=protocol.continuation_steps,
        global_step_offset=protocol.pretrain_steps,
        output_dir=root / "phase2_1m_scratch",
        eval_chunks=eval_chunks,
        seed=protocol.seed + 1,
        metadata={
            **phase2_meta,
            "arm": "1m_scratch",
            "model_config": target_config.to_dict(),
        },
        checkpoint_name="phase2.pt",
    )
    eval_scratch_final = evaluate_lm(
        model_scratch,
        eval_chunks,
        batch_size=protocol.eval_batch_size,
        device=device,
        max_chunks=protocol.eval_max_chunks,
    )
    model_107k_continued = copy.deepcopy(model_107k)
    result_107k_phase2, curve_107k_phase2 = _train_phase(
        model_107k_continued,
        phase2_batcher,
        protocol,
        steps=protocol.continuation_steps,
        global_step_offset=protocol.pretrain_steps,
        output_dir=root / "phase2_107k_continued",
        eval_chunks=eval_chunks,
        seed=protocol.seed + 1,
        metadata={
            **phase2_meta,
            "arm": "107k_continued",
            "model_config": source_config.to_dict(),
        },
        checkpoint_name="phase2.pt",
    )
    eval_107k_final = evaluate_lm(
        model_107k_continued,
        eval_chunks,
        batch_size=protocol.eval_batch_size,
        device=device,
        max_chunks=protocol.eval_max_chunks,
    )

    test_metrics: dict[str, Any] = {}
    if test_chunks is not None:
        for name, model in (
            ("expand_transfer", model_expanded),
            ("1m_scratch", model_scratch),
            ("107k_continued", model_107k_continued),
        ):
            test_metrics[name] = evaluate_lm(
                model,
                test_chunks,
                batch_size=protocol.eval_batch_size,
                device=device,
                max_chunks=protocol.eval_max_chunks,
            )

    phase_results = {
        "expand_transfer": [result_107k_phase1, result_expanded_phase2],
        "1m_scratch": [result_1m_phase1, result_scratch_phase2],
        "107k_continued": [result_107k_phase1, result_107k_phase2],
    }
    final_evals = {
        "expand_transfer": eval_expanded_final,
        "1m_scratch": eval_scratch_final,
        "107k_continued": eval_107k_final,
    }
    curves = {
        "expand_transfer_phase2": curve_expanded_phase2,
        "1m_scratch_phase2": curve_scratch_phase2,
        "107k_continued_phase2": curve_107k_phase2,
    }
    scratch_final_ce = float(eval_scratch_final["mean_cross_entropy"])
    target_ce = scratch_final_ce
    convergence = {
        "target_ce": target_ce,
        "target_definition": "final held-out CE of the 1M-from-scratch arm in phase 2",
        "arms": {
            name: _curve_ce_at_or_below(
                curves[key],
                threshold_ce=target_ce,
                global_step_offset=protocol.pretrain_steps,
                step_tokens=step_tokens,
            )
            for name, key in (
                ("expand_transfer", "expand_transfer_phase2"),
                ("1m_scratch", "1m_scratch_phase2"),
                ("107k_continued", "107k_continued_phase2"),
            )
        },
    }
    arms_output: dict[str, Any] = {}
    for name in ("expand_transfer", "1m_scratch", "107k_continued"):
        results = phase_results[name]
        arms_output[name] = {
            "parameter_count": results[-1]["parameter_count"],
            "phase1": _phase_summary(results[0]),
            "phase2": _phase_summary(results[-1]),
            "total_compute": _total_compute(results),
            "final_eval": final_evals[name],
            "phase2_curve": curves[f"{name}_phase2"],
            "phase1_curve": (curve_107k_phase1 if name == "expand_transfer" else curve_1m_phase1),
            "history_tail": results[-1]["history"][-5:],
        }
    return {
        "protocol_version": PROTOCOL_VERSION,
        "phase": "P5",
        "status": "completed",
        "protocol": protocol.to_dict(),
        "models": {
            "source": {
                "config": source_config.to_dict(),
                "parameter_count": count_parameters(model_107k),
            },
            "target": {
                "config": target_config.to_dict(),
                "parameter_count": count_parameters(model_expanded),
            },
        },
        "data": {
            "train_chunks": int(train_chunks.shape[0]),
            "eval_chunks": int(eval_chunks.shape[0]),
            "test_chunks": int(test_chunks.shape[0]) if test_chunks is not None else None,
            "seq_len": protocol.seq_len,
            "batch_size": protocol.batch_size,
            "tokens_per_step": step_tokens,
            "metadata": json_safe(metadata or {}),
        },
        "phase1": {
            "107k": {
                **_phase_summary(result_107k_phase1),
                "final_eval": eval_107k_phase1,
                "curve": curve_107k_phase1,
            },
            "1m_scratch": {
                **_phase_summary(result_1m_phase1),
                "final_eval": eval_1m_scratch_phase1,
                "curve": curve_1m_phase1,
            },
        },
        "expansion": {
            "transfer_audit": transfer_audit,
            "function_preservation": preservation,
            "immediate_eval": eval_expanded_immediate,
            "source_checkpoint": result_107k_phase1["checkpoint"],
            "expanded_initial_checkpoint": expanded_initial_checkpoint,
        },
        "arms": arms_output,
        "convergence": convergence,
        "test_metrics": test_metrics,
        "comparisons": {
            "final_eval_ce": {
                name: final_evals[name]["mean_cross_entropy"] for name in final_evals
            },
            "final_eval_accuracy": {
                name: final_evals[name]["next_byte_accuracy"] for name in final_evals
            },
            "total_wall_clock_seconds": {
                name: arms_output[name]["total_compute"]["wall_clock_seconds"]
                for name in arms_output
            },
            "total_flops_proxy": {
                name: arms_output[name]["total_compute"]["approx_training_flops_6P_per_token"]
                for name in arms_output
            },
            "expand_vs_scratch_final_ce_diff": round(
                float(eval_expanded_final["mean_cross_entropy"]) - scratch_final_ce, 8
            ),
            "expansion_immediate_ce_equals_107k_phase1_ce": bool(
                abs(
                    float(eval_expanded_immediate["mean_cross_entropy"])
                    - float(eval_107k_phase1["mean_cross_entropy"])
                )
                <= 1e-6
            ),
            "phase1_107k_vs_1m_scratch_ce_diff": round(
                float(eval_107k_phase1["mean_cross_entropy"])
                - float(eval_1m_scratch_phase1["mean_cross_entropy"]),
                8,
            ),
        },
        "note": (
            "Isolated in-memory candidates with deterministic stream/schedule; "
            "no trusted runtime/base model or active adapter was modified. "
            "Expanded and 1M scratch arms share equal data tokens (S+T steps); "
            "total compute differs because the 107K phase is cheaper."
        ),
    }


__all__ = [
    "CONFIG_107K",
    "CONFIG_1M",
    "GrowthProtocol",
    "PROTOCOL_VERSION",
    "count_parameters",
    "expand_expert_width",
    "run_growth_experiment",
    "transfer_weights_into",
    "verify_function_preservation",
]

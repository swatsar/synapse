"""Controlled growth lifecycle for the experimental own neural core.

Growth consumes only verified (and rejected-for-value) interactions from the
canonical ``ExperienceStore``, trains a candidate from scratch or continues
from the latest candidate, evaluates on a deterministic held-out split and
stores an immutable version with manifest/hash. It never overwrites previous
versions, never activates/serves a model, never promotes an adapter and never
changes the existing promotion gate. Real growth requires explicit owner
approval (the gated ``neural_core/train`` action binds it to InvocationService
approval).
"""

from __future__ import annotations

import hashlib
import json
import random
import shutil
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import torch

from synapse.experience import ExperienceStore
from synapse.neural_core.compression import (
    FORMAT_FLOAT32,
    FORMAT_INT8,
    dequantize_state_dict,
    fp32_tensor_bytes,
    quantize_state_dict,
)
from synapse.neural_core.config import CoreConfig
from synapse.neural_core.data import CoreExample, build_corpus, split_corpus
from synapse.neural_core.model import SynapseHybridCore
from synapse.neural_core.hardware import hardware_report
from synapse.neural_core.objectives import (
    SparseAutoencoder,
    bradley_terry_preference_loss,
    group_relative_advantages,
    multi_token_prediction_loss,
    preference_accuracy,
    principle_gate,
    sae_interpretability_report,
    scaling_law_report,
)
from synapse.neural_core.registry import CoreRegistry
from synapse.neural_core.tokenizer import PAD_ID, ByteTokenizer
from synapse.neural_core.weights import compute_weight_delta

PROTOCOL_VERSION = "1.0"


class CoreGrowthBlocked(RuntimeError):
    """Raised when a core growth request is not authorized/possible."""


@dataclass(frozen=True)
class CoreTrainConfig:
    steps: int = 10
    batch_size: int = 2
    learning_rate: float = 3e-4
    seed: int = 42
    validation_fraction: float = 0.25
    max_examples: int = 512
    max_value_examples: int = 128
    min_training_examples: int = 2
    min_validation_examples: int = 1
    grad_clip: float = 1.0
    checkpoint_quantization: str = "int8"
    optimizer: str = "adamw"
    preference_loss_weight: float = 0.0
    mtp_loss_weight: float = 0.0
    sae_diagnostic: bool = False
    sae_hidden: int = 64
    sae_l1_weight: float = 0.01
    sae_steps: int = 0
    principle_gate_enabled: bool = True
    gradient_accumulation_steps: int = 1
    gradient_checkpointing: bool = False
    stability_checks: bool = True

    def __post_init__(self) -> None:
        for name in (
            "steps",
            "batch_size",
            "max_examples",
            "max_value_examples",
            "min_training_examples",
            "min_validation_examples",
        ):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if self.steps > 500:
            raise ValueError("steps cannot exceed 500")
        if self.batch_size > 64:
            raise ValueError("batch_size cannot exceed 64")
        if self.max_examples > 5000:
            raise ValueError("max_examples cannot exceed 5000")
        if self.max_value_examples > 1000:
            raise ValueError("max_value_examples cannot exceed 1000")
        if (
            not isinstance(self.learning_rate, (int, float))
            or isinstance(self.learning_rate, bool)
            or not 0.0 < float(self.learning_rate) <= 1.0
        ):
            raise ValueError("learning_rate must be in (0, 1]")
        if not isinstance(self.seed, int) or isinstance(self.seed, bool):
            raise ValueError("seed must be an integer")
        if (
            not isinstance(self.validation_fraction, (int, float))
            or isinstance(self.validation_fraction, bool)
            or not 0.05 <= float(self.validation_fraction) <= 0.5
        ):
            raise ValueError("validation_fraction must be between 0.05 and 0.5")
        if (
            not isinstance(self.grad_clip, (int, float))
            or isinstance(self.grad_clip, bool)
            or float(self.grad_clip) <= 0.0
        ):
            raise ValueError("grad_clip must be positive")
        if self.checkpoint_quantization not in {"int8", "none"}:
            raise ValueError("checkpoint_quantization must be 'int8' or 'none'")
        if self.optimizer not in {"adamw", "muonclip"}:
            raise ValueError("optimizer must be 'adamw' or 'muonclip'")
        for name in ("preference_loss_weight", "mtp_loss_weight", "sae_l1_weight"):
            weight = getattr(self, name)
            if (
                not isinstance(weight, (int, float))
                or isinstance(weight, bool)
                or not 0.0 <= float(weight) <= 1.0
            ):
                raise ValueError(f"{name} must be in [0, 1]")
        for name in ("sae_diagnostic", "principle_gate_enabled"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a boolean")
        if not isinstance(self.sae_hidden, int) or isinstance(self.sae_hidden, bool):
            raise ValueError("sae_hidden must be a positive integer")
        if not 1 <= self.sae_hidden <= 512:
            raise ValueError("sae_hidden must be between 1 and 512")
        if not isinstance(self.sae_steps, int) or isinstance(self.sae_steps, bool):
            raise ValueError("sae_steps must be a non-negative integer")
        if not 0 <= self.sae_steps <= 20:
            raise ValueError("sae_steps must be between 0 and 20")
        if not isinstance(self.gradient_accumulation_steps, int) or isinstance(
            self.gradient_accumulation_steps, bool
        ):
            raise ValueError("gradient_accumulation_steps must be a positive integer")
        if not 1 <= self.gradient_accumulation_steps <= 64:
            raise ValueError("gradient_accumulation_steps must be between 1 and 64")
        for name in ("gradient_checkpointing", "stability_checks"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a boolean")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {"protocol_version": PROTOCOL_VERSION}


def _encode_examples(
    examples: list[CoreExample],
    tokenizer: ByteTokenizer,
    max_seq_len: int,
) -> list[dict[str, Any]]:
    encoded: list[dict[str, Any]] = []
    for example in examples:
        ids = tokenizer.encode(
            example.text,
            add_bos=True,
            add_eos=True,
            max_length=max_seq_len,
        )
        if len(ids) < 2:
            continue
        encoded.append(
            {
                "ids": ids,
                "lm_target": bool(example.lm_target),
                "value_target": example.value_target,
                "key": example.example_key,
            }
        )
    return encoded


def _collate(items: list[dict[str, Any]]) -> dict[str, torch.Tensor]:
    batch = len(items)
    width = max(len(item["ids"]) for item in items)
    input_ids = torch.full((batch, width), PAD_ID, dtype=torch.long)
    attention_mask = torch.zeros((batch, width), dtype=torch.bool)
    labels = torch.full((batch, width), -100, dtype=torch.long)
    lm_weights: list[float] = []
    value_targets: list[float] = []
    for index, item in enumerate(items):
        sequence = item["ids"]
        length = len(sequence)
        tensor_ids = torch.tensor(sequence, dtype=torch.long)
        input_ids[index, :length] = tensor_ids
        attention_mask[index, :length] = True
        labels[index, :length] = tensor_ids
        lm_weights.append(1.0 if item["lm_target"] else 0.0)
        target = item["value_target"]
        value_targets.append(float("nan") if target is None else float(target))
    return {
        "input_ids": input_ids,
        "attention_mask": attention_mask,
        "labels": labels,
        "lm_weight": torch.tensor(lm_weights, dtype=torch.float32),
        "value_targets": torch.tensor(value_targets, dtype=torch.float32),
        "is_verified": torch.tensor(lm_weights, dtype=torch.bool),
        "is_rejected": torch.tensor(
            [target is not None and float(target) == 0.0 for target in value_targets],
            dtype=torch.bool,
        ),
    }


def _batch_lm_weight_sum(batch: dict[str, Any]) -> float:
    """Token weight sum used to normalize the LM objective on this micro-batch."""
    labels = batch["labels"]
    if labels.shape[1] < 2:
        return 0.0
    valid = (labels[:, 1:] != -100) & batch["attention_mask"][:, :-1]
    weights = batch["lm_weight"].to(dtype=torch.float32).reshape(-1, 1)
    return float((valid.to(dtype=torch.float32) * weights).sum().item())


def _evaluate(
    model: SynapseHybridCore,
    items: list[dict[str, Any]],
    batch_size: int,
) -> dict[str, float | None]:
    if not items:
        return {
            "loss": None,
            "lm_loss": None,
            "value_loss": None,
            "world_loss": None,
            "moe_aux_loss": None,
            "moe_z_loss": None,
        }
    model.eval()
    totals = {
        key: 0.0
        for key in ("loss", "lm_loss", "value_loss", "world_loss", "moe_aux_loss", "moe_z_loss")
    }
    count = 0.0
    with torch.no_grad():
        for start in range(0, len(items), max(1, batch_size)):
            batch_items = items[start : start + max(1, batch_size)]
            batch = _collate(batch_items)
            output = model(
                input_ids=batch["input_ids"],
                attention_mask=batch["attention_mask"],
                labels=batch["labels"],
                lm_weight=batch["lm_weight"],
                value_targets=batch["value_targets"],
            )
            batch_weight = max(1.0, _batch_lm_weight_sum(batch))
            count += batch_weight
            for key in totals:
                totals[key] += float(output[key].detach().cpu().item()) * batch_weight
    return {key: round(value / max(1.0, count), 6) for key, value in totals.items()}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_candidate(
    registry: CoreRegistry,
    version_id: str | None = None,
) -> tuple[SynapseHybridCore, CoreConfig, dict[str, Any]]:
    latest = registry.latest_version() if version_id is None else None
    target_version = str(latest.get("version_id") or "") if latest is not None else version_id
    if not target_version:
        raise CoreGrowthBlocked("core_candidate_not_found")
    manifest = registry.get_manifest(target_version)
    if manifest is None:
        raise CoreGrowthBlocked("core_candidate_not_found")
    checkpoint = registry.checkpoint_path(target_version)
    if not checkpoint.is_file():
        raise CoreGrowthBlocked("core_checkpoint_missing")
    expected_sha256 = manifest.get("checkpoint_sha256")
    if expected_sha256 and _sha256_file(checkpoint) != expected_sha256:
        raise CoreGrowthBlocked("core_checkpoint_hash_mismatch")
    payload = torch.load(
        checkpoint,
        map_location="cpu",
        weights_only=True,
    )
    if not isinstance(payload, dict) or (
        "model_state" not in payload and "quantized_model_state" not in payload
    ):
        raise CoreGrowthBlocked("core_checkpoint_invalid")
    config = CoreConfig.from_dict(dict(payload.get("model_config") or {}))
    model = SynapseHybridCore(config)
    try:
        if "quantized_model_state" in payload:
            state = dequantize_state_dict(payload["quantized_model_state"])
        else:
            state = payload["model_state"]
        model.load_state_dict(state)
    except (ValueError, KeyError, RuntimeError) as exc:
        raise CoreGrowthBlocked(f"core_checkpoint_invalid: {exc}") from exc
    model.eval()
    return model, config, manifest


def _build_optimizer(
    model: SynapseHybridCore,
    train_cfg: CoreTrainConfig,
    *,
    qk_clip_tau: float = 0.0,
) -> Any:
    if train_cfg.optimizer == "muonclip":
        from synapse.neural_core.optim import HybridMuonOptimizer

        # qk_clip_tau is an attention-logit bound applied in model forward;
        # passing it to the optimizer would clamp matrix updates instead.
        optimizer = HybridMuonOptimizer(
            model.parameters(),
            lr=float(train_cfg.learning_rate),
            ns_steps=5,
            qk_clip=None,
        )
        optimizer.max_update_norm = float(train_cfg.grad_clip)
        return optimizer
    return torch.optim.AdamW(model.parameters(), lr=float(train_cfg.learning_rate))


def _stability_skeleton(train_cfg: CoreTrainConfig) -> dict[str, Any]:
    return {
        "loss_finite": True,
        "non_finite_gradient_events": 0,
        "grad_norm_max": 0.0,
        "steps_completed": 0,
        "gradient_accumulation_steps": train_cfg.gradient_accumulation_steps,
        "gradient_checkpointing": train_cfg.gradient_checkpointing,
        "mixed_precision": "none",
        "offloading": "none",
        "blocked": True,
        "note": (
            "finite checks on loss/gradients and clipped total norm are real; "
            "mixed precision and offloading are not implemented in this slice"
        ),
    }


def _blocked_result(
    blockers: list[str],
    corpus_summary: dict[str, Any],
    stability_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": "blocked",
        "blockers": blockers,
        "trained": False,
        "activated": False,
        "promoted": False,
        "changes_base_weights": False,
        "corpus": corpus_summary,
        "protocol_version": PROTOCOL_VERSION,
    }
    if stability_report is not None:
        report = dict(stability_report)
        report["blocked"] = True
        report["blockers"] = list(blockers)
        result["training_engine"] = {
            "gradient_accumulation_steps": report.get("gradient_accumulation_steps"),
            "gradient_checkpointing": report.get("gradient_checkpointing"),
            "stability_checks": True,
            "stability": report,
            "mixed_precision": "none",
            "offloading": "none",
            "blocked": True,
        }
    return result


def train_core(
    workspace_root: str | Path,
    experience_store: ExperienceStore,
    *,
    owner_approved: bool = False,
    model_config: CoreConfig | None = None,
    train_config: CoreTrainConfig | None = None,
    registry: CoreRegistry | None = None,
    resume: bool = True,
    resume_required: bool = False,
) -> dict[str, Any]:
    """Train one isolated candidate core version; never activates/promotes it."""
    if not owner_approved:
        raise CoreGrowthBlocked("owner_approval_required")
    if resume_required and not resume:
        raise ValueError("resume_required=True requires resume=True")
    train_cfg = train_config or CoreTrainConfig()
    blocked_stability = _stability_skeleton(train_cfg)
    core_registry = registry or CoreRegistry(workspace_root)
    corpus = build_corpus(
        experience_store,
        max_examples=train_cfg.max_examples,
        max_value_examples=train_cfg.max_value_examples,
    )
    corpus_summary = corpus.to_dict()
    train_examples, validation_examples = split_corpus(
        corpus,
        validation_fraction=train_cfg.validation_fraction,
    )
    train_lm = sum(1 for example in train_examples if example.lm_target)
    validation_lm = sum(1 for example in validation_examples if example.lm_target)
    blockers: list[str] = []
    if train_lm < train_cfg.min_training_examples:
        blockers.append("not_enough_verified_training_examples")
    if validation_lm < train_cfg.min_validation_examples:
        blockers.append("not_enough_verified_validation_examples")
    if blockers:
        return _blocked_result(blockers, corpus_summary, blocked_stability)

    base_version: str | None = None
    requested_config = model_config
    latest_entry = core_registry.latest_version() if resume else None
    if resume_required and latest_entry is None:
        return _blocked_result(["core_candidate_not_found"], corpus_summary, blocked_stability)
    latest_manifest = (
        core_registry.get_manifest(str(latest_entry.get("version_id") or ""))
        if latest_entry is not None
        else None
    )
    if resume_required and latest_manifest is None:
        return _blocked_result(
            ["core_candidate_manifest_missing"], corpus_summary, blocked_stability
        )
    latest_version: str | None = None
    loaded_model: SynapseHybridCore | None = None
    if latest_manifest is not None:
        latest_version = str(latest_manifest.get("version_id") or "")
        latest_config = CoreConfig.from_dict(dict(latest_manifest.get("architecture") or {}))
        if requested_config is not None and requested_config != latest_config:
            return _blocked_result(
                ["checkpoint_architecture_mismatch"], corpus_summary, blocked_stability
            )
        try:
            loaded_model, latest_config, _ = load_candidate(core_registry, latest_version)
        except CoreGrowthBlocked:
            if resume_required:
                return _blocked_result(
                    ["core_candidate_unloadable"],
                    corpus_summary,
                    blocked_stability,
                )
            loaded_model = None
        else:
            requested_config = latest_config
            base_version = latest_version
    config = requested_config or CoreConfig()
    model = loaded_model or SynapseHybridCore(config)
    model.train()
    initial_weights = {
        name: parameter.detach().cpu().clone() for name, parameter in model.named_parameters()
    }

    tokenizer = ByteTokenizer()
    train_items = _encode_examples(train_examples, tokenizer, config.max_seq_len)
    validation_items = _encode_examples(validation_examples, tokenizer, config.max_seq_len)
    if not train_items or not validation_items:
        return _blocked_result(
            ["corpus_empty_after_tokenization"], corpus_summary, blocked_stability
        )

    torch.manual_seed(train_cfg.seed)
    rng = random.Random(train_cfg.seed)
    validation_before = _evaluate(model, validation_items, train_cfg.batch_size)
    optimizer = _build_optimizer(model, train_cfg, qk_clip_tau=config.qk_clip_tau)
    sae_enabled = train_cfg.sae_diagnostic and train_cfg.sae_steps > 0
    sae = SparseAutoencoder(config.dim, train_cfg.sae_hidden) if sae_enabled else None
    sae_optimizer = torch.optim.AdamW(sae.parameters(), lr=1e-3) if sae is not None else None
    sae_metrics: dict[str, Any] | None = None
    preference_totals: list[float] = []
    preference_accuracy_totals: list[float] = []
    mtp_totals: list[float] = []
    pair_total = 0
    last_advantages: list[float] = []
    diagnostics = {
        "attn_max_logit_max": 0.0,
        "grpo_advantage_abs_mean": 0.0,
    }
    batches = [
        train_items[index : index + train_cfg.batch_size]
        for index in range(0, len(train_items), train_cfg.batch_size)
    ]
    rng.shuffle(batches)
    batch_index = 0
    verified_items = [item for item in train_items if item["lm_target"]]
    rejected_items = [
        item
        for item in train_items
        if item["value_target"] is not None and float(item["value_target"]) == 0.0
    ]
    pair_count = min(len(verified_items), len(rejected_items), 8)
    preference_items = (
        verified_items[:pair_count] + rejected_items[:pair_count] if pair_count else []
    )
    history: list[dict[str, float | int]] = []
    model.train()
    accumulation = train_cfg.gradient_accumulation_steps
    if train_cfg.gradient_checkpointing:
        model.enable_gradient_checkpointing()
    stability_report: dict[str, Any] = {
        "loss_finite": True,
        "non_finite_gradient_events": 0,
        "grad_norm_max": 0.0,
        "steps_completed": 0,
        "gradient_accumulation_steps": accumulation,
        "gradient_checkpointing": train_cfg.gradient_checkpointing,
        "mixed_precision": "none",
        "offloading": "none",
        "blocked": False,
        "note": (
            "finite checks on loss/gradients and clipped total norm are real; "
            "mixed precision and offloading are not implemented in this slice"
        ),
    }
    cumulative_lm_tokens = 0

    def next_batch() -> dict[str, Any]:
        nonlocal batch_index
        if batch_index >= len(batches):
            rng.shuffle(batches)
            batch_index = 0
        items = batches[batch_index]
        batch_index += 1
        return _collate(items)

    for step in range(1, train_cfg.steps + 1):
        optimizer.zero_grad(set_to_none=True)
        micro_losses: list[float] = []
        micro_lm: list[float] = []
        micro_value: list[float] = []
        micro_world: list[float] = []
        micro_moe: list[float] = []
        micro_preference: list[float] = []
        micro_mtp: list[float] = []
        micro_advantages: list[float] = []
        micro_attn_max: list[float] = []
        micro_attn_pre_clip: list[float] = []
        micro_lm_tokens: list[int] = []
        last_output: dict[str, Any] | None = None
        step_batches = [next_batch() for _ in range(accumulation)]
        step_weights = [_batch_lm_weight_sum(batch) for batch in step_batches]
        total_step_weight = sum(step_weights)
        for micro_index, batch in enumerate(step_batches):
            output = model(
                input_ids=batch["input_ids"],
                attention_mask=batch["attention_mask"],
                labels=batch["labels"],
                lm_weight=batch["lm_weight"],
                value_targets=batch["value_targets"],
                return_diagnostics=sae_enabled,
            )
            model_component = output["loss"]
            extra_component = model_component.new_zeros(())
            if train_cfg.preference_loss_weight > 0 and preference_items:
                preference_batch = _collate(preference_items)
                preference_output = model(
                    input_ids=preference_batch["input_ids"],
                    attention_mask=preference_batch["attention_mask"],
                )
                positive = preference_output["values"][preference_batch["is_verified"]]
                negative = preference_output["values"][preference_batch["is_rejected"]]
                preference = bradley_terry_preference_loss(positive, negative)
                extra_component = extra_component + (
                    float(train_cfg.preference_loss_weight) * preference
                )
                preference_value = float(preference.detach().cpu().item())
                preference_totals.append(preference_value)
                preference_accuracy_totals.append(
                    preference_accuracy(positive.detach(), negative.detach())
                )
                micro_preference.append(preference_value)
                pair_total += pair_count
            if train_cfg.mtp_loss_weight > 0 and output["mtp_logits"]:
                parts = [
                    multi_token_prediction_loss(head, batch["labels"], offsets=(index + 1,))
                    for index, head in enumerate(output["mtp_logits"])
                ]
                mtp = torch.stack(parts).mean()
                extra_component = extra_component + float(train_cfg.mtp_loss_weight) * mtp
                mtp_value = float(mtp.detach().cpu().item())
                mtp_totals.append(mtp_value)
                micro_mtp.append(mtp_value)
            loss = model_component + extra_component
            if not bool(torch.isfinite(loss).item()):
                stability_report["loss_finite"] = False
                stability_report["blocked"] = True
                stability_report["blocked_reason"] = "non_finite_training_loss"
                stability_report["steps_completed"] = step - 1
                return _blocked_result(
                    ["non_finite_training_loss"],
                    corpus_summary,
                    stability_report,
                )
            if total_step_weight > 0.0:
                share = step_weights[micro_index] / total_step_weight
            else:
                share = 1.0 / accumulation
            # Token-weighted accumulation: sum over micro-batches of mean_loss *
            # (micro token weight / total step token weight), matching one
            # combined-batch token mean; extra objectives are step-averaged.
            backward_loss = model_component * share + extra_component / accumulation
            backward_loss.backward()
            micro_losses.append(float(loss.detach().cpu().item()))
            micro_lm.append(float(output["lm_loss"].detach().cpu().item()))
            micro_value.append(float(output["value_loss"].detach().cpu().item()))
            micro_world.append(float(output["world_loss"].detach().cpu().item()))
            micro_moe.append(float(output["moe_aux_loss"].detach().cpu().item()))
            micro_lm_tokens.append(int(output.get("supervised_lm_tokens") or 0))
            last_advantages = group_relative_advantages(output["values"].detach())
            advantage_abs_mean = (
                sum(abs(item) for item in last_advantages) / len(last_advantages)
                if last_advantages
                else 0.0
            )
            micro_advantages.append(advantage_abs_mean)
            micro_attn_max.append(float(output.get("attn_max_logit") or 0.0))
            micro_attn_pre_clip.append(float(output.get("attn_max_logit_pre_clip") or 0.0))
            last_output = output
        if train_cfg.stability_checks:
            non_finite_grads = sum(
                1
                for parameter in model.parameters()
                if parameter.grad is not None
                and not bool(torch.isfinite(parameter.grad).all().item())
            )
            if non_finite_grads:
                stability_report["non_finite_gradient_events"] += 1
                stability_report["blocked"] = True
                stability_report["blocked_reason"] = "non_finite_gradient"
                stability_report["steps_completed"] = step - 1
                return _blocked_result(
                    ["non_finite_gradient"],
                    corpus_summary,
                    stability_report,
                )
            norm = torch.nn.utils.clip_grad_norm_(model.parameters(), train_cfg.grad_clip)
            if not bool(torch.isfinite(norm).item()):
                stability_report["non_finite_gradient_events"] += 1
                stability_report["blocked"] = True
                stability_report["blocked_reason"] = "non_finite_gradient"
                stability_report["steps_completed"] = step - 1
                return _blocked_result(
                    ["non_finite_gradient"],
                    corpus_summary,
                    stability_report,
                )
            stability_report["grad_norm_max"] = max(
                stability_report["grad_norm_max"], float(norm.item())
            )
        else:
            torch.nn.utils.clip_grad_norm_(model.parameters(), train_cfg.grad_clip)
        optimizer.step()
        stability_report["steps_completed"] += 1
        step_lm_tokens = sum(micro_lm_tokens)
        cumulative_lm_tokens += step_lm_tokens
        diagnostics["grpo_advantage_abs_mean"] = max(
            diagnostics["grpo_advantage_abs_mean"], max(micro_advantages)
        )
        diagnostics["attn_max_logit_max"] = max(
            diagnostics["attn_max_logit_max"], max(micro_attn_max)
        )
        if micro_attn_pre_clip:
            diagnostics["attn_max_logit_pre_clip_max"] = max(
                diagnostics.get("attn_max_logit_pre_clip_max", 0.0),
                max(micro_attn_pre_clip),
            )
        if sae is not None and last_output is not None and "hidden_states" in last_output:
            hidden = last_output["hidden_states"].reshape(-1, config.dim)
            for _ in range(train_cfg.sae_steps):
                assert sae_optimizer is not None
                sae_optimizer.zero_grad(set_to_none=True)
                sae_loss = sae.loss(hidden, l1_weight=train_cfg.sae_l1_weight)
                sae_loss.backward()
                sae_optimizer.step()
            with torch.no_grad():
                _, latent = sae(hidden)
            sae_metrics = sae_interpretability_report(latent)
        history.append(
            {
                "step": step,
                "loss": round(sum(micro_losses) / len(micro_losses), 6),
                "lm_loss": round(sum(micro_lm) / len(micro_lm), 6),
                "value_loss": round(sum(micro_value) / len(micro_value), 6),
                "world_loss": round(sum(micro_world) / len(micro_world), 6),
                "moe_aux_loss": round(sum(micro_moe) / len(micro_moe), 6),
                "preference_loss": (
                    round(sum(micro_preference) / len(micro_preference), 6)
                    if micro_preference
                    else None
                ),
                "mtp_loss": (round(sum(micro_mtp) / len(micro_mtp), 6) if micro_mtp else None),
                "grpo_advantage_abs_mean": round(sum(micro_advantages) / len(micro_advantages), 6),
                "attn_max_logit": round(max(micro_attn_max), 6),
                "attn_max_logit_pre_clip": round(max(micro_attn_pre_clip), 6),
                "lm_tokens": step_lm_tokens,
                "micro_batches": accumulation,
                "cumulative_lm_tokens": cumulative_lm_tokens,
            }
        )
    validation_after = _evaluate(model, validation_items, train_cfg.batch_size)
    final_weights = {
        name: parameter.detach().cpu().clone() for name, parameter in model.named_parameters()
    }
    weight_update = compute_weight_delta(initial_weights, final_weights)
    base_checkpoint_sha256 = (
        latest_manifest.get("checkpoint_sha256")
        if base_version and latest_manifest is not None
        else None
    )

    version_id = f"core_{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}" f"_{uuid.uuid4().hex[:6]}"
    created_at = datetime.now(UTC).isoformat()
    parameter_count = int(model.parameter_count())
    before_loss = validation_before.get("loss")
    after_loss = validation_after.get("loss")
    improved = bool(
        before_loss is not None
        and after_loss is not None
        and float(after_loss) < float(before_loss)
    )

    def _mean(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 6) if values else None

    scaling = scaling_law_report(
        [parameter_count] * len(history),
        [max(1, int(item["cumulative_lm_tokens"])) for item in history],
        [float(item["loss"]) for item in history],
    )
    scaling["tokens_definition"] = (
        "actual supervised LM token positions (labels != -100, attention_mask, lm_weight > 0) "
        "summed across gradient_accumulation_steps micro-batches; padding/rejected excluded"
    )
    if train_cfg.principle_gate_enabled:
        gate = principle_gate([example.text for example in train_examples])
        principle_summary: dict[str, Any] = {
            "total": gate["total"],
            "accepted_count": len(gate["accepted"]),
            "rejected_count": len(gate["rejected"]),
            "reasons": gate["reasons"],
        }
    else:
        principle_summary = {"enabled": False}
    objectives = {
        "lm_cross_entropy": {"weight": 1.0, "source": "verified ExperienceStore"},
        "value_mse": {"weight": config.value_loss_weight},
        "world_mse": {"weight": config.world_loss_weight},
        "moe_aux": {
            "weight": config.moe_aux_weight,
            "router_z_loss_weight": config.moe_z_loss_weight,
            "router_z_loss_independent": True,
            "lm_weight_masked": True,
            "includes_router_z_loss": config.moe_z_loss_weight > 0.0,
        },
        "bradley_terry": {
            "weight": float(train_cfg.preference_loss_weight),
            "pairs_seen": pair_total,
            "loss_mean": _mean(preference_totals),
            "accuracy_mean": _mean(preference_accuracy_totals),
        },
        "multi_token_prediction": {
            "weight": float(train_cfg.mtp_loss_weight),
            "steps": config.mtp_steps,
            "loss_mean": _mean(mtp_totals),
        },
        "sae_diagnostic": {
            "enabled": sae_enabled,
            "hidden": train_cfg.sae_hidden if sae_enabled else None,
            "l1_weight": train_cfg.sae_l1_weight if sae_enabled else None,
            "steps": train_cfg.sae_steps if sae_enabled else 0,
            "in_core_loss": False,
        },
        "total_loss_formula": (
            "model_loss + preference_weight*bradley_terry + mtp_weight*mtp_loss"
        ),
    }
    diagnostics_payload = {
        "grpo_group_advantage": {
            "last_advantages": last_advantages,
            "advantage_abs_mean": diagnostics["grpo_advantage_abs_mean"],
            "group_size": len(last_advantages),
            "diagnostic_only": True,
        },
        "attn_max_logit_max": diagnostics["attn_max_logit_max"],
        "attn_max_logit_pre_clip_max": diagnostics.get("attn_max_logit_pre_clip_max", 0.0),
        "principle_gate": principle_summary,
        "qk_clip_tau": config.qk_clip_tau,
        "qk_clip_mode": ("attention_logit_scale" if config.qk_clip_tau > 0.0 else "disabled"),
    }
    preference_metrics = {
        "pairs": pair_total,
        "loss_mean": _mean(preference_totals),
        "accuracy_mean": _mean(preference_accuracy_totals),
    }
    manifest: dict[str, Any] = {
        "version_id": version_id,
        "protocol_version": PROTOCOL_VERSION,
        "created_at": created_at,
        "base_version": base_version,
        "architecture": config.to_dict(),
        "train_config": train_cfg.to_dict(),
        "parameter_count": parameter_count,
        "steps": train_cfg.steps,
        "step_history": history,
        "validation_before": validation_before,
        "validation_after": validation_after,
        "validation_loss_improved": improved,
        "corpus": {
            **corpus_summary,
            "train_examples": len(train_examples),
            "train_lm_examples": train_lm,
            "validation_examples": len(validation_examples),
            "validation_lm_examples": validation_lm,
            "train_keys_sha256": hashlib.sha256(
                ",".join(sorted(example.example_key for example in train_examples)).encode("utf-8")
            ).hexdigest(),
            "validation_keys_sha256": hashlib.sha256(
                ",".join(sorted(example.example_key for example in validation_examples)).encode(
                    "utf-8"
                )
            ).hexdigest(),
        },
        "status": "candidate",
        "activated": False,
        "promoted": False,
        "changes_base_weights": False,
        "owner_approved": True,
        "base_checkpoint_sha256": base_checkpoint_sha256,
        "weight_update": weight_update,
        "optimizer": {
            "name": train_cfg.optimizer,
            "learning_rate": float(train_cfg.learning_rate),
            "grad_clip": float(train_cfg.grad_clip),
            "newton_schulz_steps": 5 if train_cfg.optimizer == "muonclip" else None,
            "qk_clip_max_logit": (config.qk_clip_tau if config.qk_clip_tau > 0.0 else None),
            "qk_clip_target": "attention_logits",
            "qk_clip_applied_to_matrix_updates": False,
        },
        "objectives": objectives,
        "diagnostics": diagnostics_payload,
        "training_engine": {
            "gradient_accumulation_steps": accumulation,
            "gradient_checkpointing": train_cfg.gradient_checkpointing,
            "stability_checks": train_cfg.stability_checks,
            "stability": stability_report,
            "mixed_precision": "none",
            "offloading": "none",
            "tokens": {
                "optimizer_steps": len(history),
                "micro_batches": len(history) * accumulation,
                "supervised_lm_tokens_total": cumulative_lm_tokens,
                "supervised_lm_tokens_per_step": [int(item["lm_tokens"]) for item in history],
                "loss_normalization": "token-weighted mean across gradient accumulation",
                "excludes_padding_and_lm_weight_zero": True,
            },
            "note": (
                "bounded Training Engine slice: real gradient accumulation, "
                "torch gradient checkpointing and finite-loss/gradient checks; "
                "mixed precision, offloading and distributed training are not implemented"
            ),
        },
        "hardware": hardware_report(),
        "scaling_law_report": scaling,
        "preference_metrics": preference_metrics,
        "sae_metrics": sae_metrics or {"enabled": False},
        "own_weight_access": {
            "read": "detached own_weight_snapshot/own_weight_summary",
            "write": "controlled optimizer update of this candidate only",
            "in_place_edit_of_parent_or_active_weights": False,
        },
        "note": (
            "experimental own hybrid core candidate; not activated/served and "
            "not promoted; existing promotion gate unchanged"
        ),
    }
    core_registry.versions_dir.mkdir(parents=True, exist_ok=True)
    final_dir = core_registry.versions_dir / version_id
    temp_dir = core_registry.versions_dir / f".tmp_{version_id}"
    temp_dir.mkdir(parents=True, exist_ok=False)
    try:
        checkpoint_path = temp_dir / "checkpoint.pt"
        raw_state = model.state_dict()
        quantized = train_cfg.checkpoint_quantization == "int8"
        checkpoint_payload: dict[str, Any] = {
            "protocol_version": PROTOCOL_VERSION,
            "version_id": version_id,
            "model_config": config.to_dict(),
            "checkpoint_format": FORMAT_INT8 if quantized else FORMAT_FLOAT32,
        }
        if quantized:
            checkpoint_payload["quantized_model_state"] = quantize_state_dict(raw_state)
        else:
            checkpoint_payload["model_state"] = raw_state
        torch.save(checkpoint_payload, checkpoint_path)
        manifest["checkpoint_file"] = "checkpoint.pt"
        manifest["checkpoint_format"] = checkpoint_payload["checkpoint_format"]
        manifest["checkpoint_sha256"] = _sha256_file(checkpoint_path)
        checkpoint_bytes = checkpoint_path.stat().st_size
        fp32_bytes = fp32_tensor_bytes(raw_state)
        manifest["checkpoint_bytes"] = checkpoint_bytes
        manifest["checkpoint_fp32_tensor_bytes"] = fp32_bytes
        manifest["checkpoint_compression_ratio"] = (
            round(fp32_bytes / max(1, checkpoint_bytes), 2) if quantized else 1.0
        )
        (temp_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        temp_dir.rename(final_dir)
        try:
            core_registry.record_version(manifest)
        except Exception:
            shutil.rmtree(final_dir, ignore_errors=True)
            raise
    except Exception:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise

    return {
        "status": "completed",
        "trained": True,
        "candidate": True,
        "version_id": version_id,
        "base_version": base_version,
        "base_checkpoint_sha256": base_checkpoint_sha256,
        "parameter_count": parameter_count,
        "steps": train_cfg.steps,
        "validation_before": validation_before,
        "validation_after": validation_after,
        "validation_loss_improved": improved,
        "weight_update": weight_update,
        "optimizer": manifest["optimizer"],
        "objectives": objectives,
        "diagnostics": diagnostics_payload,
        "training_engine": manifest["training_engine"],
        "hardware": hardware_report(),
        "scaling_law_report": scaling,
        "preference_metrics": preference_metrics,
        "sae_metrics": sae_metrics or {"enabled": False},
        "activation": False,
        "activated": False,
        "promoted": False,
        "changes_base_weights": False,
        "changes_active_weights": False,
        "manifest": manifest,
        "protocol_version": PROTOCOL_VERSION,
    }


__all__ = [
    "CoreGrowthBlocked",
    "CoreTrainConfig",
    "PROTOCOL_VERSION",
    "load_candidate",
    "train_core",
]

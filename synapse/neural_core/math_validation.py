"""Phase 11 P0 independent mathematical validation helpers.

This module is diagnostics-only: it contains independent reference formulas,
float64/multi-epsilon finite-difference gradient checks, a combined-batch
gradient-accumulation equivalence check, and an explicit classification of the
``qk_clip_tau`` implementation relative to Kimi K2's MuonClip QK-Clip.

Nothing here trains candidates, touches base weights, writes files or activates
anything.  Only stdlib + torch are used.  The reference forward is written from
the state dict with explicit loops/linear algebra instead of calling model
submodules, so parity is evidence independent of the implementation path.
"""

from __future__ import annotations

import copy
import math
from typing import Any

import torch
import torch.nn.functional as F

from synapse.neural_core.config import CoreConfig
from synapse.neural_core.model import SynapseHybridCore

PROTOCOL_VERSION = "1.0"


def _linear(
    x: torch.Tensor, weight: torch.Tensor, bias: torch.Tensor | None = None
) -> torch.Tensor:
    out = x @ weight.transpose(-1, -2)
    if bias is not None:
        out = out + bias
    return out


def _layer_norm(
    x: torch.Tensor,
    weight: torch.Tensor,
    bias: torch.Tensor,
    *,
    eps: float = 1e-5,
) -> torch.Tensor:
    mean = x.mean(dim=-1, keepdim=True)
    var = x.var(dim=-1, unbiased=False, keepdim=True)
    return (x - mean) / torch.sqrt(var + eps) * weight + bias


def _silu(x: torch.Tensor) -> torch.Tensor:
    return x * torch.sigmoid(x)


def reference_forward(
    state: dict[str, torch.Tensor],
    config: CoreConfig,
    input_ids: torch.Tensor,
    *,
    attention_mask: torch.Tensor | None = None,
    labels: torch.Tensor | None = None,
    lm_weight: torch.Tensor | None = None,
    value_targets: torch.Tensor | None = None,
) -> dict[str, Any]:
    """Independent explicit forward pass over a state dict.

    Supports the default block topology plus the optional flags that affect
    math checked in the Phase 11 validation suite: ``rope`` is rejected (covered
    by separate tests), while tied embeddings, shared expert, ``top_k``, qk clip,
    value/world/lm auxiliary losses and masks are implemented explicitly.
    Dropout is expected to be 0 and the reference is for eval/forward parity.
    """
    if config.rope:
        raise ValueError("reference_forward does not implement RoPE")
    if config.kv_heads or config.kv_latent_dim:
        raise ValueError("reference_forward supports the standard qkv projection only")
    if config.dropout != 0.0:
        raise ValueError("reference_forward requires dropout=0 for exact parity")
    if "token_embedding.weight" not in state or "lm_head.weight" not in state:
        raise ValueError("state must contain token_embedding and lm_head weights")
    if not torch.equal(
        state["token_embedding.weight"].to(torch.float32),
        state["lm_head.weight"].to(torch.float32),
    ):
        raise ValueError("tied embedding weights differ in state")

    dtype = state["token_embedding.weight"].dtype
    device = input_ids.device
    batch, steps = input_ids.shape
    if attention_mask is None:
        attention_mask = torch.ones((batch, steps), dtype=torch.bool, device=device)
    else:
        attention_mask = attention_mask.bool()
    if lm_weight is None:
        aux_token_weights = attention_mask.to(dtype)
    else:
        aux_token_weights = attention_mask.to(dtype) * lm_weight.to(
            dtype=dtype, device=device
        ).reshape(batch, 1)

    ids = input_ids.clamp(0, config.vocab_size - 1)
    positions = torch.arange(steps, device=device).unsqueeze(0)
    hidden = (
        state["token_embedding.weight"][ids] * 1.0
        + state["position_embedding.weight"][positions] * 1.0
    ) * attention_mask.unsqueeze(-1).to(dtype)

    aux_values: list[torch.Tensor] = []
    z_values: list[torch.Tensor] = []
    causal = torch.tril(torch.ones(steps, steps, dtype=torch.bool, device=device))
    for layer in range(config.layers):
        prefix = f"blocks.{layer}"
        norm_ssm_w = state[f"{prefix}.norm_ssm.weight"]
        norm_ssm_b = state[f"{prefix}.norm_ssm.bias"]
        gate_proj = _linear(
            _layer_norm(hidden, norm_ssm_w, norm_ssm_b),
            state[f"{prefix}.ssm.gate_proj.weight"],
            state[f"{prefix}.ssm.gate_proj.bias"],
        )
        cand_proj = _linear(
            _layer_norm(hidden, norm_ssm_w, norm_ssm_b),
            state[f"{prefix}.ssm.candidate_proj.weight"],
            state[f"{prefix}.ssm.candidate_proj.bias"],
        )
        gate = torch.sigmoid(gate_proj)
        candidate = torch.tanh(cand_proj)
        ssm_state = hidden.new_zeros(batch, config.dim)
        ssm_steps: list[torch.Tensor] = []
        for step in range(steps):
            update = gate[:, step] * ssm_state + (1.0 - gate[:, step]) * candidate[:, step]
            valid = attention_mask[:, step].to(dtype).unsqueeze(-1)
            update = torch.where(valid > 0, update, ssm_state)
            ssm_state = update
            ssm_steps.append(update * valid)
        ssm_seq = torch.stack(ssm_steps, dim=1)
        ssm_out = _linear(
            ssm_seq,
            state[f"{prefix}.ssm.out_proj.weight"],
            state[f"{prefix}.ssm.out_proj.bias"],
        )
        hidden = hidden + ssm_out

        norm_attn_w = state[f"{prefix}.norm_attn.weight"]
        norm_attn_b = state[f"{prefix}.norm_attn.bias"]
        norm_attn = _layer_norm(hidden, norm_attn_w, norm_attn_b)
        projected = _linear(norm_attn, state[f"{prefix}.attn.qkv.weight"]).reshape(
            batch, steps, 3, config.heads, config.dim // config.heads
        )
        projected = projected.permute(2, 0, 3, 1, 4)
        query, key, value = projected[0], projected[1], projected[2]
        head_dim = config.dim // config.heads
        scores = query @ key.transpose(-2, -1) / math.sqrt(head_dim)
        scores = scores.masked_fill(~causal, float("-inf"))
        scores = scores.masked_fill(~attention_mask[:, None, None, :], float("-inf"))
        tau = float(config.qk_clip_tau)
        if tau > 0.0:
            finite = scores[torch.isfinite(scores)]
            if finite.numel():
                max_abs = finite.abs().max().clamp_min(1e-30)
                scale = torch.clamp(torch.tensor(tau, dtype=scores.dtype) / max_abs, max=1.0)
                scale = torch.clamp(scale, min=1e-6, max=1.0)
                scores = scores * scale
        weights = torch.softmax(scores, dim=-1)
        weights = torch.nan_to_num(weights, nan=0.0)
        attn_out = (weights @ value).transpose(1, 2).reshape(batch, steps, config.dim)
        attn_out = _linear(
            attn_out,
            state[f"{prefix}.attn.proj.weight"],
            state[f"{prefix}.attn.proj.bias"],
        )
        hidden = hidden + attn_out

        norm_moe_w = state[f"{prefix}.norm_moe.weight"]
        norm_moe_b = state[f"{prefix}.norm_moe.bias"]
        norm_moe = _layer_norm(hidden, norm_moe_w, norm_moe_b)
        flat = norm_moe.reshape(batch * steps, config.dim)
        router_logits = _linear(flat, state[f"{prefix}.moe.router.weight"])
        probs = torch.softmax(router_logits, dim=-1)
        top_probs, top_idx = torch.topk(probs, config.top_k, dim=-1)
        if config.top_k > 1:
            top_probs = top_probs / top_probs.sum(dim=-1, keepdim=True).clamp_min(1e-9)
        expert_outputs: list[torch.Tensor] = []
        for expert in range(config.experts):
            ep = f"{prefix}.moe.experts.{expert}"
            h = _linear(
                flat,
                state[f"{ep}.0.weight"],
                state[f"{ep}.0.bias"],
            )
            h = _silu(h)
            out = _linear(h, state[f"{ep}.3.weight"], state[f"{ep}.3.bias"])
            expert_outputs.append(out)
        stacked = torch.stack(expert_outputs, dim=1)
        selected = torch.gather(stacked, 1, top_idx.unsqueeze(-1).expand(-1, -1, config.dim))
        if config.top_k == 1:
            routed = selected[:, 0, :]
        else:
            routed = (selected * top_probs.unsqueeze(-1)).sum(dim=1)
        valid_flat = attention_mask.reshape(-1) & (aux_token_weights.reshape(-1) > 0)
        flat_weights = aux_token_weights.reshape(-1)
        if bool(valid_flat.any()):
            active_weights = flat_weights[valid_flat]
            weight_sum = active_weights.sum().clamp_min(1e-12)
            top1 = top_idx[:, 0][valid_flat]
            counts = torch.zeros(config.experts, dtype=dtype, device=device)
            counts.scatter_add_(0, top1, active_weights)
            fractions = counts / weight_sum
            mean_probs = (probs[valid_flat] * active_weights.unsqueeze(-1)).sum(dim=0) / weight_sum
            load_balance = config.experts * torch.sum(mean_probs * fractions)
            z_vals = torch.logsumexp(router_logits, dim=-1).square()[valid_flat]
            z_loss = (z_vals * active_weights).sum() / weight_sum
        else:
            load_balance = probs.sum() * 0.0
            z_loss = router_logits.sum() * 0.0
        aux_values.append(load_balance)
        z_values.append(z_loss)
        if config.moe_shared_expert:
            sp = f"{prefix}.moe.shared_expert"
            h = _linear(flat, state[f"{sp}.0.weight"], state[f"{sp}.0.bias"])
            h = _silu(h)
            routed = routed + _linear(h, state[f"{sp}.3.weight"], state[f"{sp}.3.bias"])
        hidden = hidden + routed.reshape(batch, steps, config.dim)

    aux_loss = torch.stack(aux_values).mean()
    z_loss = torch.stack(z_values).mean()
    normalized = _layer_norm(hidden, state["final_norm.weight"], state["final_norm.bias"])
    logits = _linear(normalized, state["lm_head.weight"])
    last_indices = (
        torch.arange(steps, device=device)
        .unsqueeze(0)
        .expand(batch, steps)
        .masked_fill(~attention_mask, -1)
        .max(dim=1)
        .values.clamp_min(0)
    )
    gathered = normalized[torch.arange(batch, device=device), last_indices]
    value_hidden = _linear(gathered, state["value_head.0.weight"], state["value_head.0.bias"])
    value_hidden = _silu(value_hidden)
    values = _linear(
        value_hidden, state["value_head.2.weight"], state["value_head.2.bias"]
    ).squeeze(-1)

    lm_loss = logits.new_zeros(())
    world_loss = logits.new_zeros(())
    value_loss = logits.new_zeros(())
    lm_weight_sum = logits.new_zeros(())
    supervised_lm_tokens = 0
    if labels is not None:
        shift_logits = logits[:, :-1, :].contiguous()
        shift_labels = labels[:, 1:].contiguous()
        token_loss = F.cross_entropy(
            shift_logits.reshape(-1, config.vocab_size),
            shift_labels.reshape(-1),
            ignore_index=-100,
            reduction="none",
        ).reshape(batch, steps - 1)
        valid = (shift_labels != -100) & attention_mask[:, :-1]
        if lm_weight is None:
            weights = torch.ones_like(token_loss)
        else:
            weights = (
                lm_weight.to(dtype=token_loss.dtype, device=device)
                .reshape(batch, 1)
                .expand(batch, steps - 1)
            )
        weight_mask = valid.to(token_loss.dtype) * weights
        lm_weight_sum = weight_mask.sum()
        supervised_lm_tokens = int((valid & (weights > 0)).sum().item())
        lm_loss = (token_loss * weight_mask).sum() / weight_mask.sum().clamp_min(1.0)
        if steps > 1:
            predicted_world = _linear(
                normalized[:, :-1, :],
                state["world_state_head.weight"],
                state["world_state_head.bias"],
            )
            target_world = state["token_embedding.weight"][ids[:, 1:]].detach()
            world_error = ((predicted_world - target_world) ** 2).mean(dim=-1)
            world_loss = (world_error * weight_mask).sum() / weight_mask.sum().clamp_min(1.0)
    if value_targets is not None:
        targets = value_targets.to(dtype=values.dtype, device=device)
        mask = torch.isfinite(targets)
        if bool(mask.any()):
            value_loss = F.mse_loss(values[mask], targets[mask])
    total_loss = (
        lm_loss
        + config.moe_aux_weight * aux_loss
        + config.moe_z_loss_weight * z_loss
        + config.value_loss_weight * value_loss
        + config.world_loss_weight * world_loss
    )
    result: dict[str, Any] = {
        "loss": total_loss,
        "lm_loss": lm_loss,
        "value_loss": value_loss,
        "world_loss": world_loss,
        "moe_aux_loss": aux_loss,
        "moe_z_loss": z_loss,
        "logits": logits,
        "values": values,
        "lm_weight_sum": lm_weight_sum,
        "supervised_lm_tokens": supervised_lm_tokens,
    }
    if config.mtp_steps:
        mtp: list[torch.Tensor] = []
        for index in range(config.mtp_steps):
            mtp.append(_linear(normalized, state[f"mtp_heads.{index}.weight"]))
        result["mtp_logits"] = tuple(mtp)
    return result


def _flat_batch(batch: dict[str, torch.Tensor], dtype: torch.dtype) -> dict[str, torch.Tensor]:
    input_ids = batch["input_ids"].to(torch.long)
    rows, steps = input_ids.shape
    default_mask = torch.ones((rows, steps), dtype=torch.bool, device=input_ids.device)
    default_labels = torch.full_like(input_ids, -100)
    default_weights = torch.ones((rows,), dtype=dtype, device=input_ids.device)
    default_values = torch.full((rows,), float("nan"), dtype=dtype, device=input_ids.device)
    return {
        "input_ids": input_ids,
        "attention_mask": batch.get("attention_mask", default_mask).to(torch.bool),
        "labels": batch.get("labels", default_labels).to(torch.long),
        "lm_weight": batch.get("lm_weight", default_weights).to(dtype),
        "value_targets": batch.get("value_targets", default_values).to(dtype),
    }


def reference_parity(
    model: SynapseHybridCore,
    batch: dict[str, torch.Tensor],
) -> dict[str, Any]:
    """Compare model forward outputs with ``reference_forward`` in float64."""
    model = copy.deepcopy(model).double().eval()
    config = model.config
    state = {key: value.detach().double() for key, value in model.state_dict().items()}
    double_batch = _flat_batch(batch, torch.float64)
    with torch.no_grad():
        actual = model(
            input_ids=double_batch["input_ids"],
            attention_mask=double_batch["attention_mask"],
            labels=double_batch["labels"],
            lm_weight=double_batch["lm_weight"],
            value_targets=double_batch["value_targets"],
        )
        expected = reference_forward(state, config, **double_batch)
    keys = (
        "logits",
        "values",
        "loss",
        "lm_loss",
        "value_loss",
        "world_loss",
        "moe_aux_loss",
        "moe_z_loss",
    )
    max_diffs: dict[str, float] = {}
    for key in keys:
        left = actual[key].detach().double()
        right = expected[key].detach().double()
        max_diffs[key] = float((left - right).abs().max().item())
    mtp_diffs: list[float] = []
    if config.mtp_steps:
        for index, (left_head, right_head) in enumerate(
            zip(actual["mtp_logits"], expected["mtp_logits"], strict=True)
        ):
            diff = float(
                (left_head.detach().double() - right_head.detach().double()).abs().max().item()
            )
            mtp_diffs.append(diff)
            max_diffs[f"mtp_logits.{index}"] = diff
    max_overall = max(max_diffs.values())
    return {
        "protocol_version": PROTOCOL_VERSION,
        "dtype": "float64",
        "max_abs_diff": max_diffs,
        "mtp_logits_compared": len(mtp_diffs),
        "max_overall": max_overall,
        "parity_ok": max_overall <= 1e-10,
        "tolerance": 1e-10,
    }


def fp64_gradient_check(
    model: SynapseHybridCore,
    batch: dict[str, torch.Tensor],
    *,
    eps_values: tuple[float, ...] = (1e-3, 1e-4, 1e-5, 1e-6),
    gradient: str = "lm_loss",
    exclude_parameters: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Multi-epsilon float64 central-difference check on several parameter groups.

    ``exclude_parameters`` skips parameters whose finite-difference derivative
    is ill-defined because the loss treats them as stop-gradient targets in
    only one term of the forward (e.g. ``total_loss`` uses detached
    ``token_embedding`` targets for ``world_loss``, so perturbing the tied
    embedding changes the target value too, while autograd correctly treats
    that target as constant).  Check such parameters with ``lm_loss`` instead.
    """
    work = copy.deepcopy(model).double().eval()
    double_batch = _flat_batch(batch, torch.float64)
    work.zero_grad(set_to_none=True)
    output = work(
        input_ids=double_batch["input_ids"],
        attention_mask=double_batch["attention_mask"],
        labels=double_batch["labels"],
        lm_weight=double_batch["lm_weight"],
        value_targets=double_batch["value_targets"],
    )
    output[gradient].backward()
    candidates = [
        ("token_embedding.weight", work.token_embedding.weight),
        ("final_norm.weight", work.final_norm.weight),
        ("blocks.0.attn.qkv.weight", work.blocks[0].attn.qkv.weight),
        ("blocks.0.moe.router.weight", work.blocks[0].moe.router.weight),
        ("world_state_head.weight", work.world_state_head.weight),
    ]
    selected: list[tuple[str, torch.nn.Parameter, tuple[int, ...]]] = []
    excluded = set(exclude_parameters)
    for name, parameter in candidates:
        if name in excluded or parameter.grad is None:
            continue
        flat_index = int(torch.argmax(parameter.grad.detach().abs().flatten()).item())
        index = tuple(
            int(i) for i in torch.unravel_index(torch.tensor(flat_index), tuple(parameter.shape))
        )
        selected.append((name, parameter, index))

    def loss_value() -> float:
        with torch.no_grad():
            return float(
                work(
                    input_ids=double_batch["input_ids"],
                    attention_mask=double_batch["attention_mask"],
                    labels=double_batch["labels"],
                    lm_weight=double_batch["lm_weight"],
                    value_targets=double_batch["value_targets"],
                )[gradient].item()
            )

    report: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "dtype": "float64",
        "loss": gradient,
        "eps_values": list(eps_values),
        "parameters": [],
        "max_relative_error": 0.0,
        "max_best_relative_error": 0.0,
        "all_ok": True,
        "ok_tolerance": 1e-6,
        "excluded_parameters": sorted(excluded),
    }
    for name, parameter, index in selected:
        analytic = float(parameter.grad.detach()[index].item())
        original = float(parameter.detach()[index].item())
        rows: list[dict[str, float]] = []
        for eps in eps_values:
            with torch.no_grad():
                parameter[index] = original + eps
                plus = loss_value()
                parameter[index] = original - eps
                minus = loss_value()
                parameter[index] = original
            numerical = (plus - minus) / (2.0 * eps)
            abs_error = abs(analytic - numerical)
            relative_error = abs_error / max(abs(analytic), abs(numerical), 1e-12)
            rows.append(
                {
                    "eps": eps,
                    "analytic": analytic,
                    "numerical": numerical,
                    "abs_error": abs_error,
                    "relative_error": relative_error,
                }
            )
            report["max_relative_error"] = max(report["max_relative_error"], relative_error)
        best = min(rows, key=lambda row: row["relative_error"])
        report["max_best_relative_error"] = max(
            report["max_best_relative_error"], best["relative_error"]
        )
        if best["relative_error"] > report["ok_tolerance"]:
            report["all_ok"] = False
        report["parameters"].append(
            {
                "name": name,
                "index": list(index),
                "best_eps": best["eps"],
                "best_relative_error": best["relative_error"],
                "eps_checks": rows,
            }
        )
    report["max_relative_error"] = round(report["max_relative_error"], 12)
    report["max_best_relative_error"] = round(report["max_best_relative_error"], 12)
    return report


def fp32_single_element_check(
    model: SynapseHybridCore,
    batch: dict[str, torch.Tensor],
    *,
    eps: float = 1e-3,
) -> dict[str, Any]:
    """Reproduce the historical Phase 10 float32 single-element check.

    Used to demonstrate that its ``~1e-2`` relative error came from float32
    finite-difference cancellation, not a wrong analytic gradient.
    """
    work = copy.deepcopy(model).float().eval()
    work.zero_grad(set_to_none=True)
    output = work(
        input_ids=batch["input_ids"],
        attention_mask=batch["attention_mask"],
        labels=batch["labels"],
        lm_weight=batch["lm_weight"].float(),
        value_targets=batch["value_targets"].float(),
    )
    output["lm_loss"].backward()
    parameter = work.final_norm.weight
    assert parameter.grad is not None
    flat_index = int(torch.argmax(parameter.grad.detach().abs().flatten()).item())
    index = (flat_index,)
    analytic = float(parameter.grad.detach().flatten()[flat_index].item())
    original = float(parameter.detach()[index].item())

    def loss_value() -> float:
        with torch.no_grad():
            return float(
                work(
                    input_ids=batch["input_ids"],
                    attention_mask=batch["attention_mask"],
                    labels=batch["labels"],
                    lm_weight=batch["lm_weight"].float(),
                    value_targets=batch["value_targets"].float(),
                )["lm_loss"].item()
            )

    with torch.no_grad():
        parameter[index] = original + eps
        plus = loss_value()
        parameter[index] = original - eps
        minus = loss_value()
        parameter[index] = original
    numerical = (plus - minus) / (2.0 * eps)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "dtype": "float32",
        "eps": eps,
        "analytic": analytic,
        "numerical": numerical,
        "abs_error": abs(analytic - numerical),
        "relative_error": abs(analytic - numerical) / max(abs(analytic), abs(numerical), 1e-12),
    }


def accumulation_equivalence(
    config: CoreConfig,
    micro_batches: list[tuple[torch.Tensor, torch.Tensor, torch.Tensor]],
    *,
    accumulation_steps: int,
    seed: int = 17,
    optimizer_steps: int = 1,
    lr: float = 1e-3,
) -> dict[str, Any]:
    """Compare token-weighted micro-batch accumulation with one combined batch.

    ``micro_batches`` holds ``(input_ids, labels, lm_weight)`` without padding;
    this function right-pads all items to one combined batch.  Both runs start
    from the same initial weights and apply the same AdamW step(s), so the
    comparison covers gradients and parameter updates, not only loss scalars.
    """
    if accumulation_steps < 1:
        raise ValueError("accumulation_steps must be positive")
    if not micro_batches:
        raise ValueError("micro_batches must not be empty")
    if len(micro_batches) % accumulation_steps != 0:
        raise ValueError("micro_batches must be divisible by accumulation_steps")
    max_steps = max(int(ids.shape[1]) for ids, _, _ in micro_batches)
    sizes = [int(ids.shape[0]) for ids, _, _ in micro_batches]
    if any(size < 1 for size in sizes):
        raise ValueError("each micro batch must have at least one sequence")
    total_batch = sum(sizes)

    def pad(
        ids: torch.Tensor, labels: torch.Tensor, weight: torch.Tensor
    ) -> dict[str, torch.Tensor]:
        if ids.ndim != 2 or labels.shape != ids.shape:
            raise ValueError("micro batch input_ids/labels must be matching 2D tensors")
        rows, steps = ids.shape
        if int(weight.shape[0]) != rows:
            raise ValueError("micro batch lm_weight must have one value per sequence")
        input_ids = torch.full((rows, max_steps), 256, dtype=torch.long)
        label_ids = torch.full((rows, max_steps), -100, dtype=torch.long)
        mask = torch.zeros((rows, max_steps), dtype=torch.bool)
        input_ids[:, :steps] = ids
        label_ids[:, :steps] = labels
        mask[:, :steps] = True
        return {
            "input_ids": input_ids,
            "labels": label_ids,
            "attention_mask": mask,
            "lm_weight": weight.to(torch.float32),
        }

    padded = [pad(*item) for item in micro_batches]
    combined = {
        key: torch.cat([item[key] for item in padded], dim=0)
        for key in ("input_ids", "labels", "attention_mask", "lm_weight")
    }
    device = "cpu"
    if config.dropout != 0.0:
        raise ValueError("accumulation equivalence requires dropout=0")
    torch.manual_seed(seed)
    reference_model = SynapseHybridCore(config).to(device)
    torch.manual_seed(seed)
    accumulated_model = SynapseHybridCore(config).to(device)
    reference_model.eval()
    accumulated_model.eval()
    reference_optimizer = torch.optim.AdamW(reference_model.parameters(), lr=lr)
    accumulated_optimizer = torch.optim.AdamW(accumulated_model.parameters(), lr=lr)

    def run_reference() -> None:
        reference_optimizer.zero_grad(set_to_none=True)
        out = reference_model(
            input_ids=combined["input_ids"].to(device),
            attention_mask=combined["attention_mask"].to(device),
            labels=combined["labels"].to(device),
            lm_weight=combined["lm_weight"].to(device),
        )
        out["lm_loss"].backward()
        reference_optimizer.step()

    def run_accumulated() -> None:
        accumulated_optimizer.zero_grad(set_to_none=True)
        weights = []
        for micro in range(accumulation_steps):
            sl = slice(
                micro * total_batch // accumulation_steps,
                (micro + 1) * total_batch // accumulation_steps,
            )
            part = {key: value[sl] for key, value in combined.items()}
            valid = (part["labels"][:, 1:] != -100) & part["attention_mask"][:, :-1]
            weights.append(
                float((valid.float() * part["lm_weight"].reshape(-1, 1).float()).sum().item())
            )
        total = sum(weights)
        for micro in range(accumulation_steps):
            sl = slice(
                micro * total_batch // accumulation_steps,
                (micro + 1) * total_batch // accumulation_steps,
            )
            part = {key: value[sl] for key, value in combined.items()}
            out = accumulated_model(
                input_ids=part["input_ids"].to(device),
                attention_mask=part["attention_mask"].to(device),
                labels=part["labels"].to(device),
                lm_weight=part["lm_weight"].to(device),
            )
            share = weights[micro] / total if total > 0 else 1.0 / accumulation_steps
            (out["lm_loss"] * share).backward()
        accumulated_optimizer.step()

    gradient_max_diff = 0.0
    for _ in range(optimizer_steps):
        run_reference()
        run_accumulated()
        for (name, p_ref), (_, p_acc) in zip(
            reference_model.named_parameters(),
            accumulated_model.named_parameters(),
            strict=True,
        ):
            assert name
            if p_ref.grad is None and p_acc.grad is None:
                continue
            if p_ref.grad is None or p_acc.grad is None:
                gradient_max_diff = float("inf")
                continue
            gradient_max_diff = max(
                gradient_max_diff,
                float((p_ref.grad - p_acc.grad).abs().max().item()),
            )
    parameter_max_diff = max(
        float((p_ref.detach() - p_acc.detach()).abs().max().item())
        for p_ref, p_acc in zip(
            reference_model.parameters(), accumulated_model.parameters(), strict=True
        )
    )
    return {
        "protocol_version": PROTOCOL_VERSION,
        "accumulation_steps": accumulation_steps,
        "optimizer_steps": optimizer_steps,
        "micro_batches": len(micro_batches),
        "complete_batch_items": len(padded),
        "combined_batch": total_batch,
        "combined_width": max_steps,
        "gradient_max_abs_diff": gradient_max_diff,
        "parameter_max_abs_diff_after_steps": parameter_max_diff,
        "device": device,
        "dtype": "float32",
        "ok": gradient_max_diff <= 1e-5 and parameter_max_diff <= 1e-5,
        "tolerance": 1e-5,
    }


def uniform_accuracy_null(*, vocab_size: int, positions: int, correct: int = 0) -> dict[str, Any]:
    """Exact binomial null for top-1 accuracy of uniform random predictions.

    Used to diagnose the Phase 10 ``next_byte_accuracy = 0.0`` observation:
    with 259 byte classes over 189 next-byte positions the expected number of
    exact matches is only ~0.73, so zero observed matches is unremarkable
    rather than evidence of an indexing bug.
    """
    if not isinstance(vocab_size, int) or isinstance(vocab_size, bool) or vocab_size < 2:
        raise ValueError("vocab_size must be an integer >= 2")
    if not isinstance(positions, int) or isinstance(positions, bool) or positions < 0:
        raise ValueError("positions must be a non-negative integer")
    if not isinstance(correct, int) or isinstance(correct, bool) or not 0 <= correct <= positions:
        raise ValueError("correct must be an integer in [0, positions]")
    p = 1.0 / vocab_size
    mean = positions * p
    p_zero = (1.0 - p) ** positions

    def _pmf(k: int) -> float:
        return math.comb(positions, k) * (p**k) * ((1.0 - p) ** (positions - k))

    p_at_least = sum(_pmf(k) for k in range(correct, positions + 1))
    p_at_most = sum(_pmf(k) for k in range(0, correct + 1))
    return {
        "vocab_size": vocab_size,
        "positions": positions,
        "observed_correct": correct,
        "expected_correct": mean,
        "p_zero_correct": p_zero,
        "p_at_least_observed": min(1.0, p_at_least),
        "p_at_most_observed": min(1.0, p_at_most),
        "zero_is_plausible_under_uniform": p_zero >= 0.05,
    }


QK_CLIP_CLASSIFICATION: dict[str, Any] = {
    "protocol_version": PROTOCOL_VERSION,
    "implementation": "synapse.neural_core.optim.qk_clip_scale + CausalSelfAttention.forward",
    "classification": (
        "forward-only global attention-logit magnitude rescaling; NOT a faithful "
        "implementation of Kimi K2 MuonClip QK-Clip"
    ),
    "reference_algorithm": (
        "Kimi K2 (arXiv:2507.20534) MuonClip QK-Clip: after an optimizer step, use "
        "per-head observed max pre-softmax attention logit S_max_h; if S_max_h > tau, "
        "set eta_h = tau / S_max_h and rescale that head's persistent query weight "
        "by eta_h**alpha and key weight by eta_h**(1-alpha) (alpha ~ 0.5), bounding "
        "future logits of that head in weight space."
    ),
    "actual_semantics": (
        "At every forward pass (train and eval), compute a single global max |logit| "
        "over all heads/batches of one layer, set scale = min(1, tau/max), detach it, "
        "and multiply logits before softmax. No per-head statistics, no alpha split, "
        "no persistent weight update, no optimizer coupling."
    ),
    "differences": [
        "global layer-level max instead of per-head observed maximum",
        "forward logit scaling instead of persistent W_q/W_k rescaling",
        "no alpha in [0,1] split between query and key weights",
        "detached scale gives scaled gradients but leaves weights unbounded",
        "applied during evaluation too (unlike training-time weight correction)",
        "scale is a direct ratio tau/S_max; Kimi's weight rescaling with alpha=0.5 "
        "gives the same logit product eta^2 = tau/S_max only for that head/step",
    ],
    "equivalent_part": (
        "For a single head/step with alpha=0.5, rescaling q and k by sqrt(eta) "
        "multiplies logits by eta = tau/S_max, which equals the forward scale applied "
        "here at that instant; the equivalence is instantaneous and not persistent."
    ),
    "decision": "keep as a clearly labelled simplified stability guard; do not claim MuonClip parity",
}


__all__ = [
    "PROTOCOL_VERSION",
    "QK_CLIP_CLASSIFICATION",
    "accumulation_equivalence",
    "fp32_single_element_check",
    "fp64_gradient_check",
    "reference_forward",
    "reference_parity",
    "uniform_accuracy_null",
]

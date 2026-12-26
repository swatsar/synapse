"""Phase 11 controlled architecture variants (EXPERIMENTAL).

This module implements real, trainable causal byte-level language models with
configurable building blocks so the Phase 11 P3 competition can compare:

* ``dense_transformer``  - causal attention + dense MLP;
* ``transformer_moe``    - causal attention + top-k sparse MoE;
* ``ssm``                - gated recurrent SSM + dense MLP;
* ``transformer_ssm``    - gated recurrent SSM + causal attention + dense MLP;
* ``synapse_hybrid``     - the existing ``SynapseHybridCore`` (SSM + attention
  + MoE), used unchanged.

All arms share the byte vocabulary, embedding/position tables, tied LM head,
value/world-state auxiliary heads, masking convention and loss implementation.
The four new arms reuse the existing ``GatedRecurrentStateSpace``,
``CausalSelfAttention`` and ``SparseMixtureOfExperts`` modules from
``synapse.neural_core.model``, so there are no placeholder/stub layers.  The
configuration table below fixes the five arms with the same width/depth
(``dim=48``, ``layers=2``, ``heads=4``, ``max_seq_len=128``) and
parameter-matched hidden sizes (integer sizes; all within 0.32% of the
107,073-parameter default hybrid core, because MLP/expert hidden sizes move
parameter count in discrete steps; exact counts are returned by
:func:`architecture_parameter_counts`).

Nothing here activates, promotes, or modifies any base/active model.  Models are
ordinary ``torch.nn.Module`` instances whose forward returns the same loss/logit
keys as ``SynapseHybridCore``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import torch
from torch import nn
from torch.nn import functional as F

from synapse.neural_core.config import CoreConfig
from synapse.neural_core.model import (
    CausalSelfAttention,
    GatedRecurrentStateSpace,
    SparseMixtureOfExperts,
    SynapseHybridCore,
)

PROTOCOL_VERSION = "1.0"

# Fixed, pre-registered Phase 11 P3 / P1 architecture table.  Width/depth/context
# are identical across arms; hidden sizes are chosen to parameter-match the
# unchanged 107,073-parameter default hybrid core as closely as integer sizes
# allow (max deviation 336 parameters = 0.314%).
ARCHITECTURE_TABLE: dict[str, dict[str, Any]] = {
    "dense_transformer": {
        "use_ssm": False,
        "use_attention": True,
        "use_moe": False,
        "dense_hidden": 333,
        "experts": 0,
        "expert_hidden": 0,
        "top_k": 1,
    },
    "transformer_moe": {
        "use_ssm": False,
        "use_attention": True,
        "use_moe": True,
        "dense_hidden": 0,
        "experts": 4,
        "expert_hidden": 82,
        "top_k": 1,
    },
    "ssm": {
        "use_ssm": True,
        "use_attention": False,
        "use_moe": False,
        "dense_hidden": 356,
        "experts": 0,
        "expert_hidden": 0,
        "top_k": 1,
    },
    "transformer_ssm": {
        "use_ssm": True,
        "use_attention": True,
        "use_moe": False,
        "dense_hidden": 260,
        "experts": 0,
        "expert_hidden": 0,
        "top_k": 1,
    },
    "synapse_hybrid": {
        "use_ssm": True,
        "use_attention": True,
        "use_moe": True,
        "dense_hidden": 0,
        "experts": 4,
        "expert_hidden": 64,
        "top_k": 1,
    },
}

DEFAULT_DIM = 48
DEFAULT_LAYERS = 2
DEFAULT_HEADS = 4
DEFAULT_MAX_SEQ_LEN = 128


@dataclass(frozen=True)
class ArchitectureSpec:
    name: str
    use_ssm: bool
    use_attention: bool
    use_moe: bool
    dense_hidden: int
    experts: int
    expert_hidden: int
    top_k: int
    dim: int = DEFAULT_DIM
    layers: int = DEFAULT_LAYERS
    heads: int = DEFAULT_HEADS
    max_seq_len: int = DEFAULT_MAX_SEQ_LEN
    dropout: float = 0.0
    moe_aux_weight: float = 0.01
    moe_z_loss_weight: float = 0.0
    value_loss_weight: float = 0.2
    world_loss_weight: float = 0.1

    def core_config(self) -> CoreConfig:
        return CoreConfig(
            dim=self.dim,
            layers=self.layers,
            heads=self.heads,
            max_seq_len=self.max_seq_len,
            experts=max(1, self.experts or 1),
            expert_hidden=max(1, self.expert_hidden or 1),
            top_k=min(max(1, self.top_k), max(1, self.experts or 1)),
            dropout=self.dropout,
            moe_aux_weight=self.moe_aux_weight,
            moe_z_loss_weight=self.moe_z_loss_weight,
            value_loss_weight=self.value_loss_weight,
            world_loss_weight=self.world_loss_weight,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "use_ssm": self.use_ssm,
            "use_attention": self.use_attention,
            "use_moe": self.use_moe,
            "dense_hidden": self.dense_hidden,
            "experts": self.experts,
            "expert_hidden": self.expert_hidden,
            "top_k": self.top_k,
            "dim": self.dim,
            "layers": self.layers,
            "heads": self.heads,
            "max_seq_len": self.max_seq_len,
            "dropout": self.dropout,
            "moe_aux_weight": self.moe_aux_weight,
            "moe_z_loss_weight": self.moe_z_loss_weight,
            "value_loss_weight": self.value_loss_weight,
            "world_loss_weight": self.world_loss_weight,
            "protocol_version": PROTOCOL_VERSION,
        }


def architecture_spec(name: str, **overrides: Any) -> ArchitectureSpec:
    if name not in ARCHITECTURE_TABLE:
        raise ValueError(
            f"unknown architecture {name!r}; expected one of {sorted(ARCHITECTURE_TABLE)}"
        )
    payload = dict(ARCHITECTURE_TABLE[name])
    payload.update(overrides)
    if name == "synapse_hybrid":
        # The hybrid arm is the unchanged existing core; its component flags are
        # mandatory and cannot be silently disabled.
        for key in ("use_ssm", "use_attention", "use_moe"):
            if not payload[key]:
                raise ValueError(f"synapse_hybrid requires {key}=True")
    return ArchitectureSpec(name=name, **payload)


class DenseMLP(nn.Module):
    """Two-layer SiLU MLP used by non-MoE architecture arms."""

    def __init__(self, dim: int, hidden: int, dropout: float = 0.0) -> None:
        super().__init__()
        if hidden < 1:
            raise ValueError("hidden must be positive")
        self.fc1 = nn.Linear(dim, hidden)
        self.activation = nn.SiLU()
        self.dropout = nn.Dropout(dropout)
        self.fc2 = nn.Linear(hidden, dim)

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        return self.fc2(self.dropout(self.activation(self.fc1(x))))


class ArchitectureBlock(nn.Module):
    """Residual block assembling optional SSM, attention and FFN sublayers."""

    def __init__(self, spec: ArchitectureSpec) -> None:
        super().__init__()
        config = spec.core_config()
        self._has_ssm = spec.use_ssm
        self._has_attention = spec.use_attention
        self._has_moe = spec.use_moe
        if not (self._has_ssm or self._has_attention or self._has_moe):
            raise ValueError("each architecture block needs at least one sublayer")
        if self._has_ssm:
            self.norm_ssm = nn.LayerNorm(spec.dim)
            self.ssm = GatedRecurrentStateSpace(spec.dim, dropout=spec.dropout)
        if self._has_attention:
            self.norm_attn = nn.LayerNorm(spec.dim)
            self.attn = CausalSelfAttention(
                spec.dim,
                spec.heads,
                spec.max_seq_len,
                dropout=spec.dropout,
                config=config,
            )
        if self._has_moe:
            if spec.experts < 1 or spec.expert_hidden < 1:
                raise ValueError("MoE block requires experts and expert_hidden >= 1")
            self.norm_moe = nn.LayerNorm(spec.dim)
            self.moe = SparseMixtureOfExperts(
                spec.dim,
                spec.experts,
                spec.expert_hidden,
                top_k=spec.top_k,
                dropout=spec.dropout,
                shared_expert=False,
                z_loss_weight=spec.moe_z_loss_weight,
            )
        else:
            if spec.dense_hidden < 1:
                raise ValueError("non-MoE block requires dense_hidden >= 1")
            self.norm_mlp = nn.LayerNorm(spec.dim)
            self.mlp = DenseMLP(spec.dim, spec.dense_hidden, dropout=spec.dropout)
        self.dropout = nn.Dropout(spec.dropout)

    def forward(
        self,
        x: torch.Tensor,
        attention_mask: torch.Tensor | None = None,
        token_weights: torch.Tensor | None = None,
        return_components: bool = False,
    ) -> tuple[Any, ...]:
        if self._has_ssm:
            x = x + self.dropout(self.ssm(self.norm_ssm(x), attention_mask))
        if self._has_attention:
            x = x + self.dropout(self.attn(self.norm_attn(x), attention_mask))
        zero = x.new_zeros(())
        if self._has_moe:
            moe_out, load_balance, z_loss = self.moe(
                self.norm_moe(x),
                attention_mask,
                token_weights=token_weights,
                return_components=True,
            )
            x = x + self.dropout(moe_out)
        else:
            load_balance = zero
            z_loss = zero
            x = x + self.dropout(self.mlp(self.norm_mlp(x)))
        if return_components:
            return x, load_balance, z_loss
        return x, load_balance


class VariantLM(nn.Module):
    """Architecture-parameterised byte-level LM with core-compatible outputs."""

    protocol_version: str = PROTOCOL_VERSION

    def __init__(self, spec: ArchitectureSpec) -> None:
        super().__init__()
        if spec.name == "synapse_hybrid":
            raise ValueError("use SynapseHybridCore for the unchanged hybrid arm")
        self.spec = spec
        self.config = spec.core_config()
        # Keep identical parameter ordering/initialisation to SynapseHybridCore
        # when all optional components are enabled, so state-dict parity tests
        # can compare both implementations directly.
        self.token_embedding = nn.Embedding(self.config.vocab_size, spec.dim)
        self.position_embedding = nn.Embedding(spec.max_seq_len, spec.dim)
        self.embedding_dropout = nn.Dropout(spec.dropout)
        self.blocks = nn.ModuleList([ArchitectureBlock(spec) for _ in range(spec.layers)])
        self.final_norm = nn.LayerNorm(spec.dim)
        self.lm_head = nn.Linear(spec.dim, self.config.vocab_size, bias=False)
        self.lm_head.weight = self.token_embedding.weight
        self.value_head = nn.Sequential(
            nn.Linear(spec.dim, spec.dim),
            nn.SiLU(),
            nn.Linear(spec.dim, 1),
        )
        self.world_state_head = nn.Linear(spec.dim, spec.dim)
        self.mtp_heads = nn.ModuleList()
        self._init_parameters()

    def _init_parameters(self) -> None:
        with torch.no_grad():
            nn.init.normal_(self.token_embedding.weight, mean=0.0, std=0.02)
            nn.init.normal_(self.position_embedding.weight, mean=0.0, std=0.02)

    def parameter_count(self) -> int:
        return sum(parameter.numel() for parameter in self.parameters())

    def forward(
        self,
        input_ids: torch.Tensor,
        attention_mask: torch.Tensor | None = None,
        labels: torch.Tensor | None = None,
        lm_weight: torch.Tensor | None = None,
        value_targets: torch.Tensor | None = None,
        return_diagnostics: bool = False,
    ) -> dict[str, Any]:
        if input_ids.ndim != 2:
            raise ValueError("input_ids must have shape [batch, seq]")
        batch, steps = input_ids.shape
        if steps < 1 or steps > self.spec.max_seq_len:
            raise ValueError(f"sequence length must be between 1 and {self.spec.max_seq_len}")
        device = input_ids.device
        ids = input_ids.clamp(0, self.config.vocab_size - 1)
        if attention_mask is None:
            attention_mask = torch.ones((batch, steps), dtype=torch.bool, device=device)
        else:
            attention_mask = attention_mask.bool()
        positions = torch.arange(steps, device=device).unsqueeze(0)
        hidden = self.token_embedding(ids) + self.position_embedding(positions)
        hidden = self.embedding_dropout(hidden * attention_mask.unsqueeze(-1).to(hidden.dtype))
        if lm_weight is None:
            aux_token_weights = attention_mask.to(hidden.dtype)
        else:
            aux_token_weights = attention_mask.to(hidden.dtype) * lm_weight.to(
                dtype=hidden.dtype, device=device
            ).reshape(batch, 1)
        aux_total = hidden.new_zeros(())
        z_total = hidden.new_zeros(())
        attn_max_logit = 0.0
        for block in self.blocks:
            hidden, block_aux, block_z = block(
                hidden,
                attention_mask,
                token_weights=aux_token_weights,
                return_components=True,
            )
            aux_total = aux_total + block_aux
            z_total = z_total + block_z
            if hasattr(block, "attn"):
                attn_max_logit = max(attn_max_logit, block.attn.last_max_logit)
        aux_loss = aux_total / max(1, len(self.blocks))
        z_loss = z_total / max(1, len(self.blocks))
        normalized = self.final_norm(hidden)
        logits = self.lm_head(normalized)
        last_indices = (
            torch.arange(steps, device=device)
            .unsqueeze(0)
            .expand(batch, steps)
            .masked_fill(~attention_mask, -1)
            .max(dim=1)
            .values.clamp_min(0)
        )
        gathered = normalized[torch.arange(batch, device=device), last_indices]
        values = self.value_head(gathered).squeeze(-1)
        zero = logits.new_zeros(())
        lm_loss = zero
        world_loss = zero
        value_loss = zero
        lm_weight_sum = zero
        supervised_lm_tokens = 0
        if labels is not None:
            if labels.shape != ids.shape:
                raise ValueError("labels must match input_ids shape")
            shift_logits = logits[:, :-1, :].contiguous()
            shift_labels = labels[:, 1:].contiguous()
            token_loss = F.cross_entropy(
                shift_logits.reshape(-1, self.config.vocab_size),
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
                predicted_world = self.world_state_head(normalized[:, :-1, :])
                target_world = self.token_embedding(ids[:, 1:]).detach()
                world_error = F.mse_loss(predicted_world, target_world, reduction="none").mean(
                    dim=-1
                )
                world_loss = (world_error * weight_mask).sum() / weight_mask.sum().clamp_min(1.0)
        if value_targets is not None:
            targets = value_targets.to(dtype=values.dtype, device=device)
            mask = torch.isfinite(targets)
            if bool(mask.any()):
                value_loss = F.mse_loss(values[mask], targets[mask])
        total_loss = (
            lm_loss
            + self.spec.moe_aux_weight * aux_loss
            + self.spec.moe_z_loss_weight * z_loss
            + self.spec.value_loss_weight * value_loss
            + self.spec.world_loss_weight * world_loss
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
            "mtp_logits": (),
            "attn_max_logit": attn_max_logit,
            "attn_max_logit_pre_clip": attn_max_logit,
            "lm_weight_sum": lm_weight_sum,
            "supervised_lm_tokens": supervised_lm_tokens,
            "protocol_version": PROTOCOL_VERSION,
        }
        if return_diagnostics:
            result["hidden_states"] = normalized.detach()
        return result


def build_architecture(
    name: str,
    *,
    seed: int | None = None,
    device: str | torch.device = "cpu",
    **overrides: Any,
) -> nn.Module:
    """Build one of the five real architecture arms.

    ``seed`` optionally resets the global torch RNG immediately before
    construction so separate arms/seeds have reproducible initialisation.
    """
    spec = architecture_spec(name, **overrides)
    if seed is not None:
        torch.manual_seed(int(seed))
    if spec.name == "synapse_hybrid":
        model: nn.Module = SynapseHybridCore(spec.core_config())
    else:
        model = VariantLM(spec)
    return model.to(torch.device(device))


def architecture_parameter_counts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for name in ARCHITECTURE_TABLE:
        model = build_architecture(name, device="cpu")
        counts[name] = int(model.parameter_count())  # type: ignore[attr-defined]
    return counts


def architecture_metadata() -> dict[str, Any]:
    counts = architecture_parameter_counts()
    target = counts["synapse_hybrid"]
    return {
        "protocol_version": PROTOCOL_VERSION,
        "width_depth": {
            "dim": DEFAULT_DIM,
            "layers": DEFAULT_LAYERS,
            "heads": DEFAULT_HEADS,
            "max_seq_len": DEFAULT_MAX_SEQ_LEN,
            "vocab_size": 259,
            "top_k": 1,
        },
        "parameter_counts": counts,
        "reference_parameter_count": target,
        "max_abs_parameter_deviation": max(abs(value - target) for value in counts.values()),
        "max_relative_parameter_deviation": round(
            max(abs(value - target) for value in counts.values()) / target, 8
        ),
        "arms": {name: architecture_spec(name).to_dict() for name in ARCHITECTURE_TABLE},
        "note": (
            "Same width/depth/context for every arm; integer hidden sizes chosen "
            "to parameter-match the unchanged default hybrid core within 0.32%; "
            "exact counts are reported and no padding parameters are used."
        ),
    }


__all__ = [
    "ARCHITECTURE_TABLE",
    "ArchitectureBlock",
    "ArchitectureSpec",
    "DenseMLP",
    "PROTOCOL_VERSION",
    "VariantLM",
    "architecture_metadata",
    "architecture_parameter_counts",
    "architecture_spec",
    "build_architecture",
]

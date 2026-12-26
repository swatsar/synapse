"""From-scratch miniature hybrid neural core (experimental stage 1).

Architecture (one compact causal language model, no pretrained weights):

* byte-level token embeddings + learned positional embeddings;
* each hybrid block applies three residual sublayers:
  1. **Gated recurrent state mixer (SSM-style)** - diagonal gated linear
     recurrence scanning the sequence (constant memory per step, causal);
  2. **Causal multi-head self-attention** (Transformer context);
  3. **Sparse top-k Mixture-of-Experts** feed-forward with load-balancing
     auxiliary loss;
* a causal LM head (tied with token embeddings);
* a **value head** (per-sequence scalar quality/outcome prediction);
* an auxiliary **world-state head** predicting the next token embedding from
  the current hidden state (a small world-model/dynamics auxiliary objective).

It is deliberately compact for CPU tests and controlled growth; it is not a
pretrained LLM, not a full GNN/multimodal/world-model stack, and it is never
activated or served by this module.
"""

from __future__ import annotations

import math
from typing import Any

import torch
from torch import nn
from torch.nn import functional as F

from synapse.neural_core.config import CoreConfig
from synapse.neural_core.tokenizer import EOS_ID

PROTOCOL_VERSION = "1.0"


class GatedRecurrentStateSpace(nn.Module):
    """Diagonal gated linear recurrence (SSM-style) with causal scan."""

    def __init__(self, dim: int, dropout: float = 0.0) -> None:
        super().__init__()
        self.gate_proj = nn.Linear(dim, dim)
        self.candidate_proj = nn.Linear(dim, dim)
        self.out_proj = nn.Linear(dim, dim)
        self.dropout = nn.Dropout(dropout)

    def forward(
        self,
        x: torch.Tensor,
        attention_mask: torch.Tensor | None = None,
    ) -> torch.Tensor:
        batch, steps, dim = x.shape
        gate = torch.sigmoid(self.gate_proj(x))
        candidate = torch.tanh(self.candidate_proj(x))
        state = x.new_zeros(batch, dim)
        outputs: list[torch.Tensor] = []
        for step in range(steps):
            update = gate[:, step] * state + (1.0 - gate[:, step]) * candidate[:, step]
            if attention_mask is not None:
                valid = attention_mask[:, step].to(x.dtype).unsqueeze(-1)
                update = torch.where(valid > 0, update, state)
                state = update
                out = update * valid
            else:
                state = update
                out = state
            outputs.append(out)
        sequence = torch.stack(outputs, dim=1)
        return self.dropout(self.out_proj(sequence))


class CausalSelfAttention(nn.Module):
    """Multi-head causal self-attention with padding-key masking.

    Optional stage-3 variants: RoPE on Q/K, grouped-query attention (GQA) and
    a latent-KV (MLA-style) projection. All are off by default so legacy
    checkpoints keep exactly the same parameter names.
    """

    def __init__(
        self,
        dim: int,
        heads: int,
        max_seq_len: int,
        dropout: float = 0.0,
        *,
        config: CoreConfig | None = None,
    ) -> None:
        super().__init__()
        if dim % heads != 0:
            raise ValueError("dim must be divisible by heads")
        self.dim = dim
        self.heads = heads
        self.head_dim = dim // heads
        self.config = config
        self.last_max_logit: float = 0.0
        self.last_pre_clip_max_logit: float = 0.0
        self.last_clip_scale: float = 1.0
        if config is not None and config.kv_latent_dim:
            self.q_proj = nn.Linear(dim, dim, bias=False)
            self.kv_down = nn.Linear(dim, config.kv_latent_dim, bias=False)
            self.kv_up = nn.Linear(config.kv_latent_dim, 2 * heads * self.head_dim, bias=False)
        elif config is not None and config.kv_heads:
            self.q_proj = nn.Linear(dim, dim, bias=False)
            self.kv_proj = nn.Linear(dim, 2 * config.kv_heads * self.head_dim, bias=False)
        else:
            self.qkv = nn.Linear(dim, dim * 3, bias=False)
        self.proj = nn.Linear(dim, dim)
        self.dropout = nn.Dropout(dropout)
        mask = torch.tril(torch.ones(max_seq_len, max_seq_len, dtype=torch.bool))
        self.register_buffer("causal_mask", mask, persistent=False)
        if config is not None and config.rope:
            half = self.head_dim // 2
            positions = torch.arange(max_seq_len, dtype=torch.float32)
            frequencies = torch.arange(0, half, dtype=torch.float32)
            angles = torch.outer(
                positions, 1.0 / (float(config.rope_theta) ** (2.0 * frequencies / self.head_dim))
            )
            self.register_buffer("rope_cos", angles.cos(), persistent=False)
            self.register_buffer("rope_sin", angles.sin(), persistent=False)

    def _apply_rope(self, x: torch.Tensor) -> torch.Tensor:
        steps = x.shape[2]
        cos = self.rope_cos[:steps].unsqueeze(0).unsqueeze(0).to(x.dtype)
        sin = self.rope_sin[:steps].unsqueeze(0).unsqueeze(0).to(x.dtype)
        even, odd = x[..., ::2], x[..., 1::2]
        return torch.stack((even * cos - odd * sin, even * sin + odd * cos), dim=-1).flatten(-2)

    def forward(
        self,
        x: torch.Tensor,
        attention_mask: torch.Tensor | None = None,
    ) -> torch.Tensor:
        batch, steps, dim = x.shape
        if self.config is not None and self.config.kv_latent_dim:
            query = self.q_proj(x).reshape(batch, steps, self.heads, self.head_dim)
            query = query.transpose(1, 2)
            latent = self.kv_down(x)
            kv = self.kv_up(latent).reshape(batch, steps, 2, self.heads, self.head_dim)
            key = kv[:, :, 0].transpose(1, 2)
            value = kv[:, :, 1].transpose(1, 2)
        elif self.config is not None and self.config.kv_heads:
            query = self.q_proj(x).reshape(batch, steps, self.heads, self.head_dim)
            query = query.transpose(1, 2)
            kv = self.kv_proj(x).reshape(batch, steps, 2, self.config.kv_heads, self.head_dim)
            repeats = self.heads // self.config.kv_heads
            key = kv[:, :, 0].transpose(1, 2).repeat_interleave(repeats, dim=1)
            value = kv[:, :, 1].transpose(1, 2).repeat_interleave(repeats, dim=1)
        else:
            projected = self.qkv(x).reshape(batch, steps, 3, self.heads, self.head_dim)
            projected = projected.permute(2, 0, 3, 1, 4)
            query, key, value = projected[0], projected[1], projected[2]
        if self.config is not None and self.config.rope:
            query = self._apply_rope(query)
            key = self._apply_rope(key)
        scores = torch.matmul(query, key.transpose(-2, -1)) / math.sqrt(self.head_dim)
        causal = self.causal_mask[:steps, :steps]
        scores = scores.masked_fill(~causal, float("-inf"))
        if attention_mask is not None:
            key_mask = attention_mask[:, None, None, :].bool()
            scores = scores.masked_fill(~key_mask, float("-inf"))
        tau = float(self.config.qk_clip_tau) if self.config is not None else 0.0
        with torch.no_grad():
            finite = scores[torch.isfinite(scores)]
            pre_clip_max = float(finite.abs().max().item()) if finite.numel() else 0.0
            clip_scale = 1.0
            if tau > 0.0 and finite.numel():
                from synapse.neural_core.optim import qk_clip_scale

                clip_scale = float(qk_clip_scale(finite.detach(), max_logit=tau).item())
            self.last_pre_clip_max_logit = pre_clip_max
            self.last_clip_scale = clip_scale
        if clip_scale != 1.0:
            scores = scores * clip_scale
        with torch.no_grad():
            finite_after = scores[torch.isfinite(scores)]
            self.last_max_logit = (
                float(finite_after.abs().max().item()) if finite_after.numel() else 0.0
            )
        weights = torch.softmax(scores, dim=-1)
        weights = torch.nan_to_num(weights, nan=0.0)
        weights = self.dropout(weights)
        output = torch.matmul(weights, value)
        output = output.transpose(1, 2).reshape(batch, steps, dim)
        return self.proj(output)


class SparseMixtureOfExperts(nn.Module):
    """Top-k routed sparse MoE over MLP experts with load-balancing loss."""

    def __init__(
        self,
        dim: int,
        experts: int,
        hidden: int,
        *,
        top_k: int = 1,
        dropout: float = 0.0,
        shared_expert: bool = False,
        z_loss_weight: float = 0.0,
    ) -> None:
        super().__init__()
        self.experts_count = experts
        self.top_k = min(max(1, top_k), experts)
        self.z_loss_weight = float(z_loss_weight)
        self.router = nn.Linear(dim, experts, bias=False)
        self.experts = nn.ModuleList(
            [
                nn.Sequential(
                    nn.Linear(dim, hidden),
                    nn.SiLU(),
                    nn.Dropout(dropout),
                    nn.Linear(hidden, dim),
                )
                for _ in range(experts)
            ]
        )
        if shared_expert:
            self.shared_expert = nn.Sequential(
                nn.Linear(dim, hidden),
                nn.SiLU(),
                nn.Dropout(dropout),
                nn.Linear(hidden, dim),
            )
        else:
            self.shared_expert = None

    def forward(
        self,
        x: torch.Tensor,
        attention_mask: torch.Tensor | None = None,
        token_weights: torch.Tensor | None = None,
        return_components: bool = False,
    ) -> tuple[torch.Tensor, ...]:
        batch, steps, dim = x.shape
        flat = x.reshape(batch * steps, dim)
        logits = self.router(flat)
        probs = torch.softmax(logits, dim=-1)
        top_probs, top_idx = torch.topk(probs, self.top_k, dim=-1)
        if self.top_k > 1:
            top_probs = top_probs / top_probs.sum(dim=-1, keepdim=True).clamp_min(1e-9)
        expert_outputs = torch.stack([expert(flat) for expert in self.experts], dim=1)
        selected = torch.gather(
            expert_outputs,
            1,
            top_idx.unsqueeze(-1).expand(-1, -1, dim),
        )
        if self.top_k == 1:
            routed = selected[:, 0, :]
        else:
            routed = (selected * top_probs.unsqueeze(-1)).sum(dim=1)
        if attention_mask is not None:
            valid = attention_mask.reshape(-1).bool()
        else:
            valid = torch.ones(flat.shape[0], dtype=torch.bool, device=x.device)
        if token_weights is not None:
            flat_weights = token_weights.reshape(-1).to(dtype=probs.dtype, device=x.device)
            flat_weights = flat_weights.clamp_min(0.0)
            valid = valid & (flat_weights > 0)
        else:
            flat_weights = torch.ones(flat.shape[0], dtype=probs.dtype, device=x.device)
        if valid.any():
            active_weights = flat_weights[valid]
            weight_sum = active_weights.sum().clamp_min(1e-12)
            top1 = top_idx[:, 0][valid]
            counts = torch.zeros(self.experts_count, dtype=probs.dtype, device=x.device)
            counts.scatter_add_(0, top1, active_weights)
            fractions = counts / weight_sum
            mean_probs = (probs[valid] * active_weights.unsqueeze(-1)).sum(dim=0) / weight_sum
            load_balance = self.experts_count * torch.sum(mean_probs * fractions)
            z_values = torch.logsumexp(logits, dim=-1).square()[valid]
            z_loss = (z_values * active_weights).sum() / weight_sum
        else:
            load_balance = probs.sum() * 0.0
            z_loss = logits.sum() * 0.0
        aux = load_balance + self.z_loss_weight * z_loss
        if self.shared_expert is not None:
            routed = routed + self.shared_expert(flat)
        routed = routed.reshape(batch, steps, dim)
        if return_components:
            return routed, load_balance, z_loss
        return routed, aux


class HybridBlock(nn.Module):
    """Residual block: gated recurrence + causal attention + sparse MoE."""

    def __init__(self, config: CoreConfig) -> None:
        super().__init__()
        self.norm_ssm = nn.LayerNorm(config.dim)
        self.ssm = GatedRecurrentStateSpace(config.dim, dropout=config.dropout)
        self.norm_attn = nn.LayerNorm(config.dim)
        self.attn = CausalSelfAttention(
            config.dim,
            config.heads,
            config.max_seq_len,
            dropout=config.dropout,
            config=config,
        )
        self.norm_moe = nn.LayerNorm(config.dim)
        self.moe = SparseMixtureOfExperts(
            config.dim,
            config.experts,
            config.expert_hidden,
            top_k=config.top_k,
            dropout=config.dropout,
            shared_expert=config.moe_shared_expert,
            z_loss_weight=config.moe_z_loss_weight,
        )
        self.dropout = nn.Dropout(config.dropout)

    def forward(
        self,
        x: torch.Tensor,
        attention_mask: torch.Tensor | None = None,
        token_weights: torch.Tensor | None = None,
        return_components: bool = False,
    ) -> tuple[torch.Tensor, ...]:
        x = x + self.dropout(self.ssm(self.norm_ssm(x), attention_mask))
        x = x + self.dropout(self.attn(self.norm_attn(x), attention_mask))
        if return_components:
            moe_out, load_balance, z_loss = self.moe(
                self.norm_moe(x),
                attention_mask,
                token_weights=token_weights,
                return_components=True,
            )
            x = x + self.dropout(moe_out)
            return x, load_balance, z_loss
        moe_out, aux = self.moe(self.norm_moe(x), attention_mask, token_weights=token_weights)
        x = x + self.dropout(moe_out)
        return x, aux


class SynapseHybridCore(nn.Module):
    """Miniature own hybrid neural core with LM/value/world-state objectives."""

    protocol_version: str = PROTOCOL_VERSION

    def __init__(self, config: CoreConfig | None = None) -> None:
        super().__init__()
        self.config = config or CoreConfig()
        self._pos_scale = 0.0 if self.config.rope else 1.0
        self._gradient_checkpointing = False
        self.token_embedding = nn.Embedding(self.config.vocab_size, self.config.dim)
        self.position_embedding = nn.Embedding(self.config.max_seq_len, self.config.dim)
        self.embedding_dropout = nn.Dropout(self.config.dropout)
        self.blocks = nn.ModuleList([HybridBlock(self.config) for _ in range(self.config.layers)])
        self.final_norm = nn.LayerNorm(self.config.dim)
        self.lm_head = nn.Linear(self.config.dim, self.config.vocab_size, bias=False)
        # Weight tying is deliberate for a small from-scratch model.
        self.lm_head.weight = self.token_embedding.weight
        self.value_head = nn.Sequential(
            nn.Linear(self.config.dim, self.config.dim),
            nn.SiLU(),
            nn.Linear(self.config.dim, 1),
        )
        self.world_state_head = nn.Linear(self.config.dim, self.config.dim)
        self.mtp_heads = nn.ModuleList(
            [
                nn.Linear(self.config.dim, self.config.vocab_size, bias=False)
                for _ in range(self.config.mtp_steps)
            ]
        )
        self._init_parameters()

    def _init_parameters(self) -> None:
        """Small-scale initialization for tied byte embeddings and MTP heads.

        ``nn.Embedding``'s default N(0, 1) combined with the tied LM head made
        initial logits have standard deviation ``~sqrt(dim)`` (about 4 for the
        tiny config), so random untrained predictions were confidently wrong and
        cross-entropy started around 12.3 instead of ``ln(vocab_size) ~ 5.56``
        (P1 diagnostic root cause).  A small normal scale keeps initial logits
        near zero (near-uniform baseline) and is the standard Transformer
        initialization.  Existing checkpoints are loaded strictly afterwards;
        parameter names, shapes, count and int8 format are unchanged.
        """
        with torch.no_grad():
            nn.init.normal_(self.token_embedding.weight, mean=0.0, std=0.02)
            nn.init.normal_(self.position_embedding.weight, mean=0.0, std=0.02)
            for head in self.mtp_heads:
                nn.init.normal_(head.weight, mean=0.0, std=0.02)

    def parameter_count(self) -> int:
        return sum(parameter.numel() for parameter in self.parameters())

    def own_weight_snapshot(self) -> dict[str, torch.Tensor]:
        """Return detached CPU clones of this core's own trainable weights.

        Callers can inspect or compare the snapshot without mutating live
        model parameters; weight changes go through controlled candidate
        training only.
        """
        return {
            name: parameter.detach().cpu().clone() for name, parameter in self.named_parameters()
        }

    def own_weight_summary(self, *, include_tensors: bool = True) -> dict[str, Any]:
        """Return compact read-only statistics for the core's own weights."""
        from synapse.neural_core.weights import summarize_state_dict

        return summarize_state_dict(
            self.own_weight_snapshot(),
            include_tensors=include_tensors,
        )

    def enable_gradient_checkpointing(self) -> None:
        """Trade compute for activation memory during training (torch built-in)."""
        self._gradient_checkpointing = True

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
        if steps < 1 or steps > self.config.max_seq_len:
            raise ValueError(f"sequence length must be between 1 and {self.config.max_seq_len}")
        device = input_ids.device
        ids = input_ids.clamp(0, self.config.vocab_size - 1)
        if attention_mask is None:
            attention_mask = torch.ones((batch, steps), dtype=torch.bool, device=device)
        else:
            attention_mask = attention_mask.bool()
        positions = torch.arange(steps, device=device).unsqueeze(0)
        hidden = self.token_embedding(ids) + self._pos_scale * self.position_embedding(positions)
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
        attn_max_logit_pre_clip = 0.0
        for block in self.blocks:
            if self._gradient_checkpointing and self.training and torch.is_grad_enabled():
                from torch.utils.checkpoint import checkpoint

                hidden, block_aux, block_z = checkpoint(
                    block,
                    hidden,
                    attention_mask,
                    aux_token_weights,
                    True,
                    use_reentrant=False,
                )
            else:
                hidden, block_aux, block_z = block(
                    hidden,
                    attention_mask,
                    token_weights=aux_token_weights,
                    return_components=True,
                )
            aux_total = aux_total + block_aux
            z_total = z_total + block_z
            attn_max_logit = max(attn_max_logit, block.attn.last_max_logit)
            attn_max_logit_pre_clip = max(
                attn_max_logit_pre_clip, block.attn.last_pre_clip_max_logit
            )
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
            + self.config.moe_aux_weight * aux_loss
            + self.config.moe_z_loss_weight * z_loss
            + self.config.value_loss_weight * value_loss
            + self.config.world_loss_weight * world_loss
        )
        result = {
            "loss": total_loss,
            "lm_loss": lm_loss,
            "value_loss": value_loss,
            "world_loss": world_loss,
            "moe_aux_loss": aux_loss,
            "moe_z_loss": z_loss,
            "logits": logits,
            "values": values,
            "mtp_logits": tuple(head(normalized) for head in self.mtp_heads),
            "attn_max_logit": attn_max_logit,
            "attn_max_logit_pre_clip": attn_max_logit_pre_clip,
            "lm_weight_sum": lm_weight_sum,
            "supervised_lm_tokens": supervised_lm_tokens,
            "protocol_version": PROTOCOL_VERSION,
        }
        if return_diagnostics:
            result["hidden_states"] = normalized.detach()
        return result

    @torch.no_grad()
    def generate(
        self,
        input_ids: torch.Tensor,
        *,
        max_new_tokens: int = 16,
        eos_token_id: int = EOS_ID,
    ) -> torch.Tensor:
        """Greedy byte generation for diagnostics only (not an activation path)."""
        if input_ids.ndim != 2 or input_ids.shape[0] != 1:
            raise ValueError("generate expects a single [1, seq] prompt")
        if not 1 <= max_new_tokens <= 256:
            raise ValueError("max_new_tokens must be between 1 and 256")
        self.eval()
        sequence = input_ids.clone()
        for _ in range(max_new_tokens):
            window = sequence[:, -self.config.max_seq_len :]
            logits = self.forward(window)["logits"][:, -1, :]
            next_token = torch.argmax(logits, dim=-1, keepdim=True)
            sequence = torch.cat([sequence, next_token], dim=1)
            if int(next_token.item()) == eos_token_id:
                break
        return sequence


__all__ = [
    "CausalSelfAttention",
    "GatedRecurrentStateSpace",
    "HybridBlock",
    "PROTOCOL_VERSION",
    "SparseMixtureOfExperts",
    "SynapseHybridCore",
]

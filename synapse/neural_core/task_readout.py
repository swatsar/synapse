"""Opt-in, task-conditioned residual readout for frozen experimental cores."""

from __future__ import annotations

import torch
from torch import nn
from torch.nn import functional as F

from synapse.neural_core.model import SynapseHybridCore


class TaskReadout(nn.Module):
    """Freeze a dedicated core and train a correction for one visible prefix.

    Supply a private core instance. The optional source tag reuses its existing
    task representation. Only the readout state needs a separate checkpoint.
    """

    def __init__(
        self,
        core: SynapseHybridCore,
        *,
        tag: int,
        source_tag: int | None = None,
        rank: int = 32,
    ):
        super().__init__()
        vocab = core.config.vocab_size
        for token in (tag, source_tag):
            if token is not None and not 0 <= token < vocab:
                raise ValueError("task tag out of vocabulary")
        if rank < 1 or tag is None:
            raise ValueError("a task tag and a positive rank are required")
        self.tag = tag
        self.source_tag = source_tag
        self.core = core.requires_grad_(False).eval()
        self.readout = nn.Sequential(
            nn.Linear(core.config.dim, rank, bias=False),
            nn.SiLU(),
            nn.Linear(rank, vocab, bias=False),
        ).to(core.lm_head.weight)
        nn.init.zeros_(self.readout[-1].weight)

    def train(self, mode: bool = True):
        super().train(mode)
        self.core.eval()
        return self

    def forward(
        self,
        input_ids: torch.Tensor,
        attention_mask: torch.Tensor | None = None,
        labels: torch.Tensor | None = None,
        *,
        force_readout: bool = False,
    ) -> dict[str, torch.Tensor]:
        if input_ids.ndim != 2 or input_ids.size(1) < 1:
            raise ValueError("expected a nonempty [batch, sequence] input")
        if attention_mask is None:
            attention_mask = torch.ones_like(input_ids, dtype=torch.bool)
        if attention_mask.shape != input_ids.shape:
            raise ValueError("attention_mask must match input_ids")
        visible = attention_mask.bool()
        selected = input_ids[:, 0].eq(self.tag) & visible[:, 0]
        routed = input_ids
        if self.source_tag is not None:
            routed = input_ids.clone()
            routed[selected, 0] = self.source_tag
        with torch.no_grad():
            base = self.core(routed, attention_mask=visible, return_diagnostics=True)
        delta = self.readout(base["hidden_states"])
        logits = base["logits"]
        # The ungated ablation is evaluation-only. It never changes the route.
        if force_readout:
            if labels is not None:
                raise ValueError("force_readout is for evaluation only")
            logits = logits + delta
        else:
            logits = torch.where(selected[:, None, None], logits + delta, logits)
        result = {"logits": logits}
        if labels is not None:
            if labels.shape != input_ids.shape:
                raise ValueError("labels must match input_ids")
            active = selected[:, None] & visible[:, 1:] & labels[:, 1:].ne(-100)
            if not active.any():
                raise ValueError("no supervised target tokens")
            result["loss"] = F.cross_entropy(logits[:, :-1][active], labels[:, 1:][active])
        return result

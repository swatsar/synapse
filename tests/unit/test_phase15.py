"""Regressions for conditional task readouts. No checkpoints or GPU required."""

import pytest
import torch

from synapse.neural_core.model import SynapseHybridCore
from synapse.neural_core.task_readout import TaskReadout

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("source", [None, 80])
def test_readout_only_updates_visible_target_rows(source):
    torch.manual_seed(7)
    base = SynapseHybridCore().eval()
    model = TaskReadout(base, tag=87, source_tag=source, rank=8)
    ids = torch.tensor([[80, 1, 2], [87, 1, 2], [87, 1, 2], [81, 87, 2]])
    mask = torch.ones_like(ids, dtype=torch.bool)
    mask[2, 0] = False
    routed = ids.clone()
    if source is not None:
        routed[1, 0] = source
    original = base(routed, attention_mask=mask)["logits"]
    model.train()
    assert not base.training
    assert torch.equal(model(ids, attention_mask=mask)["logits"], original)
    opt = torch.optim.AdamW(model.readout.parameters(), lr=0.01)
    labels = ids.clone()
    labels[:, :2] = -100
    model(ids, attention_mask=mask, labels=labels)["loss"].backward()
    opt.step()
    assert all(p.grad is None and not p.requires_grad for p in base.parameters())
    result = model(ids, attention_mask=mask)["logits"]
    assert torch.equal(result[[0, 2, 3]], original[[0, 2, 3]])
    assert not torch.equal(result[1], original[1])
    assert ids[1, 0].item() == 87


def test_readout_excludes_non_target_labels():
    model = TaskReadout(SynapseHybridCore(), tag=87, rank=8)
    ids = torch.tensor([[80, 1, 2], [87, 1, 2]])
    labels = ids.clone()
    a = model(ids, labels=labels)["loss"]
    labels[0].fill_(5)
    assert torch.equal(model(ids, labels=labels)["loss"], a)
    with pytest.raises(ValueError, match="supervised"):
        model(ids[:1], labels=labels[:1])


def test_invalid_route_rejected():
    with pytest.raises(ValueError):
        TaskReadout(SynapseHybridCore(), tag=-1)

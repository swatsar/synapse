"""Two-stage continual-learning probe with genuine gradient updates.

Uses a small synthetic torch model so the anti-forgetting machinery can be
verified quickly and honestly. Results are NOT evidence about Qwen2.5 weights;
they verify replay/retention measurement mechanics.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import torch

PROTOCOL_VERSION: str = "1.0"
MODEL_ID: str = "synthetic-tiny-continual-probe"


@dataclass(frozen=True)
class StageResult:
    stage: str
    task_a_loss: float
    task_b_loss: float
    weights_hash: str


@dataclass(frozen=True)
class ForgettingReport:
    with_replay: tuple[StageResult, ...]
    without_replay: tuple[StageResult, ...]
    retention_with_replay: float
    retention_without_replay: float
    evidence: dict[str, Any]
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


def _model(seed: int = 0) -> torch.nn.Module:
    torch.manual_seed(seed)
    return torch.nn.Sequential(
        torch.nn.Linear(4, 8), torch.nn.ReLU(), torch.nn.Linear(8, 2)
    )


def _loss(model: torch.nn.Module, x: torch.Tensor, y: torch.Tensor) -> float:
    return float(torch.nn.functional.mse_loss(model(x), y).item())


def _train(model: torch.nn.Module, x: torch.Tensor, y: torch.Tensor, steps: int = 12) -> None:
    optimizer = torch.optim.SGD(model.parameters(), lr=0.05)
    model.train()
    for _ in range(steps):
        optimizer.zero_grad()
        loss = torch.nn.functional.mse_loss(model(x), y)
        loss.backward()
        optimizer.step()


def _hash(model: torch.nn.Module) -> str:
    import hashlib

    digest = hashlib.sha256()
    for tensor in model.parameters():
        digest.update(tensor.detach().numpy().tobytes())
    return digest.hexdigest()


def run_replay_experiment(*, seed: int = 0, steps: int = 12) -> ForgettingReport:
    """Train task B after task A, with and without replay of task A."""
    torch.manual_seed(seed)
    x_a = torch.randn(16, 4)
    y_a = torch.randn(16, 2)
    x_b = torch.randn(16, 4)
    y_b = torch.randn(16, 2)

    results: dict[str, tuple[StageResult, ...]] = {}
    for mode in ("without_replay", "with_replay"):
        model = _model(seed)
        _train(model, x_a, y_a, steps)
        stage1 = StageResult("A", _loss(model, x_a, y_a), _loss(model, x_b, y_b), _hash(model))
        if mode == "with_replay":
            x_mix = torch.cat([x_b, x_a[:8]])
            y_mix = torch.cat([y_b, y_a[:8]])
        else:
            x_mix, y_mix = x_b, y_b
        _train(model, x_mix, y_mix, steps)
        stage2 = StageResult("B", _loss(model, x_a, y_a), _loss(model, x_b, y_b), _hash(model))
        results[mode] = (stage1, stage2)

    def retention(stages: tuple[StageResult, ...]) -> float:
        initial, final = stages
        # Lower loss on old task A is better; normalise against initial A.
        return round(max(0.0, min(1.0, 1 - max(0.0, final.task_a_loss - initial.task_a_loss))), 3)

    return ForgettingReport(
        with_replay=results["with_replay"],
        without_replay=results["without_replay"],
        retention_with_replay=retention(results["with_replay"]),
        retention_without_replay=retention(results["without_replay"]),
        evidence={
            "model_id": MODEL_ID,
            "synthetic": True,
            "not_qwen_evidence": True,
            "seed": seed, "steps": steps,
            "note": "Verifies replay measurement mechanics only.",
        },
    )


__all__ = [
    "PROTOCOL_VERSION", "ForgettingReport", "StageResult",
    "run_replay_experiment",
]

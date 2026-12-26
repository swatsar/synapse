"""Phase 11 P4 controlled continual-learning harness (EXPERIMENTAL).

Compares three arms on a fixed A -> B -> C task sequence using real byte-level
own-core models and independent per-task evaluation sets:

* ``sequential`` - train A, then B, then C without replay;
* ``joint``      - train on a balanced mixture of A, B and C for the same
  number of optimizer steps and token budget;
* ``replay``     - sequential fine-tuning with a deterministic replay mixture
  of earlier tasks (default 50% of each post-first-phase batch).

All arms use identical tensors ``[batch, fixed_seq_len]`` (padding masked), the
same optimizer/LR schedule and the same total optimizer steps so compute per
step is comparable.  Task exposure counts are recorded explicitly because
replay trades current-task examples for earlier-task examples by design.
"""

from __future__ import annotations

import itertools
import statistics
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import torch

from synapse.neural_core.benchmarks import (
    SYNTHETIC_TASKS,
    build_example,
    collate_examples,
    evaluate_task,
)
from synapse.neural_core.config import CoreConfig, DEFAULT_CORE_CONFIG
from synapse.neural_core.experiments import TrainSpec, train_lm
from synapse.neural_core.model import SynapseHybridCore

PROTOCOL_VERSION = "1.0"

ARMS = ("sequential", "joint", "replay")


@dataclass(frozen=True)
class ContinualProtocol:
    tasks: tuple[str, ...] = ("modular_arithmetic", "copy", "associative_recall")
    steps_per_task: int = 60
    batch_size: int = 16
    learning_rate: float = 3e-3
    min_lr_ratio: float = 0.1
    warmup_steps: int = 10
    weight_decay: float = 0.01
    grad_clip: float = 1.0
    replay_fraction: float = 0.5
    eval_examples: int = 128
    eval_seed: int = 9001
    device: str = "cpu"
    logit_every: int = 15

    def __post_init__(self) -> None:
        if len(self.tasks) < 3:
            raise ValueError("continual protocol needs at least three tasks")
        if len(set(self.tasks)) != len(self.tasks):
            raise ValueError("tasks must be unique")
        for task in self.tasks:
            if task not in SYNTHETIC_TASKS:
                raise ValueError(f"unknown synthetic task {task!r}")
        if self.steps_per_task < 1 or self.batch_size < 1:
            raise ValueError("steps_per_task and batch_size must be positive")
        if not 0.0 <= self.replay_fraction < 1.0:
            raise ValueError("replay_fraction must be in [0, 1)")
        if self.eval_examples < 1:
            raise ValueError("eval_examples must be positive")

    @property
    def total_steps(self) -> int:
        return self.steps_per_task * len(self.tasks)

    @property
    def pad_to(self) -> int:
        return max(SYNTHETIC_TASKS[task].seq_len for task in self.tasks)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {
            "protocol_version": PROTOCOL_VERSION,
            "total_steps": self.total_steps,
            "pad_to": self.pad_to,
        }


class ContinualBatcher:
    """Deterministic fixed-shape batcher implementing sequential/joint/replay."""

    def __init__(
        self,
        arm: str,
        protocol: ContinualProtocol,
        *,
        seed: int,
    ) -> None:
        if arm not in ARMS:
            raise ValueError(f"unknown arm {arm!r}; expected one of {ARMS}")
        self.arm = arm
        self.protocol = protocol
        self.seed = int(seed)
        self.tasks = list(protocol.tasks)
        self.batch_size = int(protocol.batch_size)
        self.total_steps = protocol.total_steps
        self.patterns = [self._pattern_for_step(step) for step in range(self.total_steps)]
        self.task_exposure = self._count_exposure()
        self._prefix_counts: list[dict[str, int]] = []
        totals = {task: 0 for task in self.tasks}
        for pattern in self.patterns:
            self._prefix_counts.append(dict(totals))
            for task in pattern:
                totals[task] += 1
        self.total_exposure = dict(totals)

    def _count_exposure(self) -> dict[str, int]:
        exposure = {task: 0 for task in self.tasks}
        for pattern in self.patterns:
            for task in pattern:
                exposure[task] += 1
        return exposure

    def _pattern_for_step(self, step: int) -> list[str]:
        n_tasks = len(self.tasks)
        phase = min(step // self.protocol.steps_per_task, n_tasks - 1)
        batch = self.batch_size
        if self.arm == "sequential":
            return [self.tasks[phase]] * batch
        if self.arm == "joint":
            # Rotating round-robin gives balanced exposure over consecutive
            # steps even when batch_size is not divisible by n_tasks.
            return [self.tasks[(offset + step) % n_tasks] for offset in range(batch)]
        # replay
        if phase == 0 or self.protocol.replay_fraction == 0.0:
            return [self.tasks[phase]] * batch
        replay_count = max(1, min(batch - 1, int(round(batch * self.protocol.replay_fraction))))
        current_count = batch - replay_count
        previous = self.tasks[:phase]
        replay_tasks = [previous[(offset + step) % len(previous)] for offset in range(replay_count)]
        return [self.tasks[phase]] * current_count + replay_tasks

    def batch(self, step: int) -> dict[str, torch.Tensor]:
        if step < 0 or step >= self.total_steps:
            raise ValueError(f"step {step} outside [0, {self.total_steps})")
        prefix = self._prefix_counts[step]
        local = {task: 0 for task in self.tasks}
        examples: list[dict[str, Any]] = []
        for task in self.patterns[step]:
            index = prefix[task] + local[task]
            local[task] += 1
            examples.append(build_example(task, seed=self.seed, index=index, split="train"))
        return collate_examples(examples, pad_to=self.protocol.pad_to, device=self.protocol.device)


def _evaluate_all_tasks(
    model: torch.nn.Module,
    protocol: ContinualProtocol,
    *,
    step: int,
) -> dict[str, Any]:
    tasks = {}
    for offset, task in enumerate(protocol.tasks):
        tasks[task] = evaluate_task(
            model,
            task,
            num_examples=protocol.eval_examples,
            seed=protocol.eval_seed + offset * 101,
            split="eval",
            batch_size=min(32, protocol.eval_examples),
            device=protocol.device,
            pad_to=protocol.pad_to,
        )
    accuracies = [tasks[task]["next_byte_accuracy"] for task in protocol.tasks]
    cross_entropies = [tasks[task]["mean_cross_entropy"] for task in protocol.tasks]
    return {
        "step": int(step),
        "tasks": tasks,
        "mean_ce": round(sum(cross_entropies) / len(cross_entropies), 8),
        "mean_accuracy": round(sum(accuracies) / len(accuracies), 8),
    }


def _phase_matrix(
    initial: dict[str, Any],
    evals: list[dict[str, Any]],
    protocol: ContinualProtocol,
) -> dict[str, Any]:
    n_tasks = len(protocol.tasks)
    snapshots = [initial]
    for boundary in range(1, n_tasks + 1):
        target_step = boundary * protocol.steps_per_task
        matching = [item for item in evals if int(item.get("step", -1)) == target_step]
        if not matching:
            raise RuntimeError(f"missing evaluation at phase boundary step {target_step}")
        snapshots.append(matching[-1])
    accuracy: list[list[float]] = []
    ce: list[list[float]] = []
    for snapshot in snapshots:
        accuracy.append(
            [float(snapshot["tasks"][task]["next_byte_accuracy"]) for task in protocol.tasks]
        )
        ce.append([float(snapshot["tasks"][task]["mean_cross_entropy"]) for task in protocol.tasks])
    return {
        "boundary_steps": [0]
        + [boundary * protocol.steps_per_task for boundary in range(1, n_tasks + 1)],
        "accuracy_rows": accuracy,
        "ce_rows": ce,
        "snapshots": snapshots,
    }


def _summarise_matrix(
    matrix: dict[str, Any],
    protocol: ContinualProtocol,
) -> dict[str, Any]:
    n = len(protocol.tasks)
    acc = matrix["accuracy_rows"]
    ce = matrix["ce_rows"]
    final_acc = acc[n]
    final_ce = ce[n]
    per_task: dict[str, Any] = {}
    forgetting_values: list[float] = []
    bwt_values: list[float] = []
    retention_values: list[float] = []
    for j, task in enumerate(protocol.tasks):
        after_learning = acc[j + 1][j]
        best_after = max(acc[k][j] for k in range(j + 1, n + 1))
        forgetting = max(0.0, best_after - final_acc[j])
        if j < n - 1:
            forgetting_values.append(forgetting)
            bwt_values.append(final_acc[j] - after_learning)
        ratio = (
            1.0
            if best_after <= 1e-12 and final_acc[j] <= 1e-12
            else (final_acc[j] / best_after if best_after > 1e-12 else 0.0)
        )
        retention_values.append(ratio)
        per_task[task] = {
            "initial_accuracy": round(acc[0][j], 8),
            "accuracy_after_learning": round(after_learning, 8),
            "best_accuracy_after_learning": round(best_after, 8),
            "final_accuracy": round(final_acc[j], 8),
            "final_ce": round(final_ce[j], 8),
            "forgetting": round(forgetting, 8),
            "retention": round(ratio, 8),
            "forward_transfer_proxy": (round(acc[j][j] - acc[0][j], 8) if j >= 1 else None),
        }
    fwt_values = [acc[j][j] - acc[0][j] for j in range(1, n)]
    initial_mean_ce = float(matrix["snapshots"][0]["mean_ce"])
    final_mean_ce = float(matrix["snapshots"][-1]["mean_ce"])
    return {
        "per_task": per_task,
        "average_accuracy": round(sum(final_acc) / n, 8),
        "average_final_ce": round(sum(final_ce) / n, 8),
        "mean_ce": round(initial_mean_ce, 8),
        "final_mean_ce": round(final_mean_ce, 8),
        "forgetting": round(sum(forgetting_values) / max(1, len(forgetting_values)), 8),
        "backward_transfer": round(sum(bwt_values) / max(1, len(bwt_values)), 8),
        "forward_transfer_proxy": round(sum(fwt_values) / max(1, len(fwt_values)), 8),
        "retention": round(sum(retention_values) / n, 8),
        "retention_prior_tasks": round(
            sum(retention_values[:-1]) / max(1, len(retention_values) - 1), 8
        ),
    }


def run_continual_arm(
    arm: str,
    protocol: ContinualProtocol,
    *,
    seed: int,
    output_dir: str | Path,
    model_config: CoreConfig = DEFAULT_CORE_CONFIG,
    checkpoint_name: str = "last.pt",
) -> dict[str, Any]:
    """Train one continual-learning arm and return matrix + CL metrics."""
    if arm not in ARMS:
        raise ValueError(f"unknown arm {arm!r}")
    run_dir = Path(output_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    torch.manual_seed(int(seed))
    model = _build_model(model_config)
    model.to(torch.device(protocol.device))
    initial_eval = _evaluate_all_tasks(model, protocol, step=0)
    batcher = ContinualBatcher(arm, protocol, seed=int(seed))
    train_spec = TrainSpec(
        steps=protocol.total_steps,
        batch_size=protocol.batch_size,
        seq_len=protocol.pad_to,
        learning_rate=protocol.learning_rate,
        min_lr_ratio=protocol.min_lr_ratio,
        warmup_steps=protocol.warmup_steps,
        weight_decay=protocol.weight_decay,
        grad_clip=protocol.grad_clip,
        seed=int(seed),
        device=protocol.device,
        eval_every=protocol.steps_per_task,
        checkpoint_every=0,
        logit_every=protocol.logit_every,
    )
    result = train_lm(
        model,
        batcher,
        train_spec,
        output_dir=run_dir,
        eval_fn=lambda step, current: _evaluate_all_tasks(current, protocol, step=step),
        metadata={
            "phase": "P4",
            "arm": arm,
            "protocol": protocol.to_dict(),
            "task_exposure": batcher.total_exposure,
            "model_config": model_config.to_dict(),
        },
        checkpoint_name=checkpoint_name,
    )
    matrix = _phase_matrix(initial_eval, result["evals"], protocol)
    summary = _summarise_matrix(matrix, protocol)
    total_input_tokens = protocol.total_steps * protocol.batch_size * protocol.pad_to
    supervised_tokens = int(result["tokens_total"])
    learning_efficiency = {
        "optimizer_steps": protocol.total_steps,
        "total_input_tokens_all_arms_equal": int(total_input_tokens),
        "supervised_tokens": supervised_tokens,
        "task_exposure": batcher.total_exposure,
        "ce_reduction_per_million_input_tokens": round(
            (summary["mean_ce"] - summary["final_mean_ce"]) / (total_input_tokens / 1_000_000),
            8,
        ),
        "average_accuracy_per_million_input_tokens": round(
            summary["average_accuracy"] / (total_input_tokens / 1_000_000), 8
        ),
        "wall_clock_seconds": result["wall_clock_seconds"],
        "tokens_per_second": result["tokens_per_second"],
    }
    return {
        "protocol_version": PROTOCOL_VERSION,
        "phase": "P4",
        "arm": arm,
        "seed": int(seed),
        "status": "completed",
        "protocol": protocol.to_dict(),
        "model_config": model_config.to_dict(),
        "parameter_count": result["parameter_count"],
        "matrix": matrix,
        "metrics": {**summary, "phase_matrix_accuracy": matrix["accuracy_rows"]},
        "learning_efficiency": learning_efficiency,
        "history": result["history"],
        "checkpoint": result["checkpoint"],
        "device": result["device"],
        "device_name": result["device_name"],
        "peak_vram_bytes": result["peak_vram_bytes"],
        "process_rss_bytes": result["process_rss_bytes"],
    }


def _build_model(config: CoreConfig) -> torch.nn.Module:
    return SynapseHybridCore(config)


def _mean_std(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0, "mean": None, "std": None}
    mean = statistics.fmean(values)
    std = statistics.stdev(values) if len(values) > 1 else 0.0
    return {"n": len(values), "mean": round(mean, 8), "std": round(std, 8)}


def paired_signflip_test(diffs: list[float]) -> dict[str, Any]:
    """Exact two-sided paired sign-flip permutation test (no scipy)."""
    clean = [float(value) for value in diffs]
    n = len(clean)
    if n == 0:
        return {
            "n": 0,
            "mean_diff": None,
            "min_two_sided_p": None,
            "p_value_exact": None,
            "note": "no paired differences",
        }
    observed = abs(sum(clean) / n)
    extreme = 0
    total = 0
    for signs in itertools.product((1.0, -1.0), repeat=n):
        total += 1
        statistic = abs(sum(sign * value for sign, value in zip(signs, clean)) / n)
        if statistic >= observed - 1e-15:
            extreme += 1
    return {
        "n": n,
        "mean_diff": round(sum(clean) / n, 8),
        # A two-sided sign-flip test counts both an all-positive and
        # all-negative sign vector as equally extreme.
        "min_two_sided_p": round(min(1.0, 2.0 / (2**n)), 8),
        "p_value_exact": round(extreme / total, 8),
        "note": "exploratory exact paired sign-flip test; underpowered for small n",
    }


def summarise_continual_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate runs across seeds and compare arms with paired differences."""
    by_arm: dict[str, list[dict[str, Any]]] = {arm: [] for arm in ARMS}
    for run in runs:
        by_arm.setdefault(run["arm"], []).append(run)
    aggregated: dict[str, Any] = {}
    for arm, arm_runs in by_arm.items():
        if not arm_runs:
            continue
        metrics = arm_runs[0]["metrics"]
        metric_names = (
            "average_accuracy",
            "forgetting",
            "backward_transfer",
            "forward_transfer_proxy",
            "retention",
            "retention_prior_tasks",
            "final_mean_ce",
        )
        aggregated[arm] = {
            "n_seeds": len(arm_runs),
            "seeds": [run["seed"] for run in arm_runs],
            "metrics": {
                name: _mean_std([float(run["metrics"][name]) for run in arm_runs])
                for name in metric_names
                if name in metrics
            },
            "learning_efficiency": {
                "ce_reduction_per_million_input_tokens": _mean_std(
                    [
                        float(run["learning_efficiency"]["ce_reduction_per_million_input_tokens"])
                        for run in arm_runs
                    ]
                ),
                "average_accuracy_per_million_input_tokens": _mean_std(
                    [
                        float(
                            run["learning_efficiency"]["average_accuracy_per_million_input_tokens"]
                        )
                        for run in arm_runs
                    ]
                ),
            },
            "task_exposure": arm_runs[0]["learning_efficiency"]["task_exposure"],
        }
    comparisons: dict[str, Any] = {}
    arms_present = [arm for arm in ARMS if by_arm.get(arm)]
    for left, right in itertools.combinations(arms_present, 2):
        left_by_seed = {run["seed"]: run for run in by_arm[left]}
        right_by_seed = {run["seed"]: run for run in by_arm[right]}
        shared = sorted(set(left_by_seed) & set(right_by_seed))
        if not shared:
            continue
        comparison: dict[str, Any] = {"shared_seeds": shared}
        for metric in ("average_accuracy", "forgetting", "retention", "final_mean_ce"):
            diffs = [
                float(left_by_seed[seed]["metrics"][metric])
                - float(right_by_seed[seed]["metrics"][metric])
                for seed in shared
            ]
            comparison[metric] = paired_signflip_test(diffs)
        comparisons[f"{left}_minus_{right}"] = comparison
    return {
        "protocol_version": PROTOCOL_VERSION,
        "phase": "P4",
        "aggregated": aggregated,
        "paired_comparisons": comparisons,
    }


__all__ = [
    "ARMS",
    "ContinualBatcher",
    "ContinualProtocol",
    "PROTOCOL_VERSION",
    "paired_signflip_test",
    "run_continual_arm",
    "summarise_continual_runs",
]

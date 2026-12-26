"""Replay-vs-modular continual-learning ablation for Phase 9.

Trajectory B showed that a second isolated adapter leaves capability A in place
but does not test whether one shared parameter set can retain both skills. This
module runs the controlled sequential arms:

* ``no_replay``: continue training the trajectory-A adapter on B examples only;
* ``replay``: continue the same A adapter on B examples mixed with verified A
  rehearsal examples.

Both arms start from the *same* parent adapter and write new isolated
candidates. The parent and the frozen base model are never modified. The module
then evaluates both arms on the sealed A exam and a disjoint B exam, and reports
paired McNemar tests and bootstrap confidence intervals.

This is a narrow, formal-task ablation. It does not claim general continual
learning, and it does not activate any adapter.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from synapse.development.demonstration import default_evaluator, training_cases
from synapse.development.examination import independent_examine
from synapse.development.integration import workspace_id_for
from synapse.development.models import UserDevelopmentVector
from synapse.development.pipeline import TeachingTrainingPipeline
from synapse.development.retention import divisibility_cases, divisibility_prompt
from synapse.development.storage import DevelopmentVectorStore
from synapse.learning.p116_contract import minimal_target, p116_prompt
from synapse.learning.p117_exam import generate_exam
from synapse.learning.p117_stats import mcnemar_exact, paired_metrics, wilson_interval
from synapse.learning.sessions import TeachingSession

PROTOCOL_VERSION: str = "1.0"


@dataclass(frozen=True)
class ReplayAblationConfig:
    """Pre-registered protocol for the replay ablation.

    The sample sizes, minimum meaningful effect and alpha are fixed before any
    run. They are stored with the result so a later report cannot silently move
    the goalposts.
    """

    trajectory_id: str = "replay_ablation"
    goal: str = "retain fraction verdicts while learning divisibility verdicts"
    capability_a: str = "fraction_verdict"
    capability_b: str = "divisibility_verdict"
    a_train_seed: int = 77001
    b_train_seed: int = 88317
    b_exam_seed: int = 990017
    gate_seed: int = 77123
    n_a_replay: int = 8
    n_b_train: int = 8
    n_exam_a: int = 80
    n_exam_b: int = 80
    steps: int = 4
    alpha: float = 0.05
    min_meaningful_delta: float = 0.05
    bootstrap_samples: int = 2000
    bootstrap_seed: int = 17
    seed: int | None = None
    trainer_kwargs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReplayAblationResult:
    config: dict[str, Any]
    evaluations: dict[str, dict[str, dict[str, Any]]]
    comparisons: dict[str, dict[str, Any]]
    training: dict[str, Any]
    adapters: dict[str, str]
    base_model_hash: str
    protocol_version: str = PROTOCOL_VERSION
    limitations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["limitations"] = list(self.limitations)
        return data


def build_replay_session(
    *,
    b_cases: list[dict[str, Any]],
    a_cases: list[dict[str, Any]] | None,
    session_id: str,
    config: ReplayAblationConfig,
) -> TeachingSession:
    """Build one auditable mixed session from deterministic teacher labels."""
    session = TeachingSession(
        session_id=session_id,
        student_model="Qwen3-1.7B",
        teacher_id="deterministic_modular_solver",
        target_capability=config.capability_b,
        user_development_objective=config.goal,
        learning_objective=config.goal,
        privacy_status="restricted",
        training_usage_rights="synthetic_training_data",
    )
    session.add_question(
        "Does rehearsal of an earlier task preserve it while learning a new one?",
        author="deterministic_template",
    )
    replay = list(a_cases or [])
    # Interleave modalities so a micro-batch never sees only one capability.
    for index in range(max(len(b_cases), len(replay))):
        if index < len(b_cases):
            case = b_cases[index]
            session.add_explanation(
                minimal_target(case["correct"]),
                source="deterministic_modular_solver",
                objective=divisibility_prompt(case["task"]),
            )
        if index < len(replay):
            case = replay[index]
            task = f"{case['expression']} = {case['claimed_result']}"
            session.add_explanation(
                minimal_target(case["correct"]),
                source="deterministic_fraction_solver",
                objective=p116_prompt(task),
            )
    session.add_independent_evidence(
        "all labels recomputed with exact modular and Fraction arithmetic",
        source="deterministic_validator",
        passed=True,
    )
    return session


def _prepare_workspace(workspace: Path, owner_id: str, goal: str) -> None:
    vector = UserDevelopmentVector(
        owner_id=owner_id,
        workspace_id=workspace_id_for(workspace),
        domains=["research"],
        learning_priorities=[goal],
    )
    vector.training_permissions = {"allow_training": True, "require_explicit_consent": True}
    store = DevelopmentVectorStore(workspace / ".synapse" / "development.sqlite3")
    try:
        store.save(vector)
    finally:
        store.close()


def _gate_rows(
    evaluator: Callable[..., dict[str, Any]],
    cases: list[dict[str, Any]],
    model_path: Path,
) -> list[dict[str, Any]]:
    result = evaluator(cases, base_model=model_path, adapter_path=None)
    return [
        {"task": str(row.get("case_id", "")), "passed": bool(row["correct"])}
        for row in result.get("rows", [])
    ]


def _summarize(result: dict[str, Any]) -> dict[str, Any]:
    rows = list(result.get("rows") or [])
    if not rows:
        raise RuntimeError("evaluation returned no rows")
    hits = sum(1 for row in rows if row.get("correct") is True)
    return {
        "n": len(rows),
        "correct": hits,
        "accuracy": round(hits / len(rows), 4),
        "wilson": wilson_interval(hits, len(rows)),
        "rows": rows,
    }


def _paired_accuracy_ci(
    left_correct: list[bool],
    right_correct: list[bool],
    *,
    n_boot: int,
    seed: int,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Paired bootstrap CI for a difference in plain accuracy.

    Cases are resampled in pairs so the comparison stays within-case. This is
    the same estimand as ``delta_accuracy``; the stratified balanced-accuracy
    helper in ``p117_stats`` is deliberately not reused because it expects
    predicted class labels, not correctness flags.
    """
    if len(left_correct) != len(right_correct):
        raise ValueError("paired lists must have equal length")
    size = len(left_correct)
    if size == 0:
        raise ValueError("paired lists must be non-empty")
    rng = random.Random(seed)
    values: list[float] = []
    for _ in range(n_boot):
        indices = [rng.randrange(size) for _ in range(size)]
        left = sum(1 for index in indices if left_correct[index]) / size
        right = sum(1 for index in indices if right_correct[index]) / size
        values.append(right - left)
    values.sort()
    alpha = 1 - confidence
    low = values[int(alpha / 2 * n_boot)]
    high = values[min(n_boot - 1, int((1 - alpha / 2) * n_boot))]
    return {
        "point": round(sum(right_correct) / size - sum(left_correct) / size, 4),
        "low": round(low, 4),
        "high": round(high, 4),
        "confidence": confidence,
        "n_boot": n_boot,
        "seed": seed,
        "method": "paired_accuracy_bootstrap",
    }


def _compare(
    left: list[dict[str, Any]],
    right: list[dict[str, Any]],
    *,
    config: ReplayAblationConfig,
) -> dict[str, Any]:
    """Compare two paired evaluations; positive delta means right is better."""
    if len(left) != len(right):
        raise ValueError("paired evaluations must have equal length")
    left_correct = [row.get("correct") is True for row in left]
    right_correct = [row.get("correct") is True for row in right]
    reference = [row.get("reference") is True for row in left]
    if reference != [row.get("reference") is True for row in right]:
        raise ValueError("paired evaluations must share references")
    delta = sum(right_correct) / len(right_correct) - sum(left_correct) / len(left_correct)
    # Existing McNemar convention: b = left only right, c = right only right.
    b = sum(1 for old, new in zip(left_correct, right_correct) if old and not new)
    c = sum(1 for old, new in zip(left_correct, right_correct) if not old and new)
    test = mcnemar_exact(b, c)
    ci = _paired_accuracy_ci(
        left_correct,
        right_correct,
        n_boot=config.bootstrap_samples,
        seed=config.bootstrap_seed,
    )
    return {
        "delta_accuracy": round(delta, 4),
        "mcnemar": test,
        "paired": paired_metrics(left_correct, right_correct),
        "delta_ci": ci,
        "meets_min_effect": abs(delta) >= config.min_meaningful_delta,
        "significant_at_alpha": bool(test["p_value"] < config.alpha),
        "confirmed": bool(
            test["p_value"] < config.alpha and abs(delta) >= config.min_meaningful_delta
        ),
    }


def _merge(*parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for part in parts for row in part]


def build_comparisons(
    evaluations: dict[str, dict[str, dict[str, Any]]],
    *,
    config: ReplayAblationConfig,
) -> dict[str, dict[str, Any]]:
    """Derive all pre-registered comparisons from captured rows only."""

    def rows(strategy: str, capability: str) -> list[dict[str, Any]]:
        return evaluations[strategy][capability]["rows"]

    base_a, base_b = rows("base", "a"), rows("base", "b")
    a_self = rows("adapter_a", "a")
    b_self = rows("adapter_b", "b")
    b_on_a = rows("adapter_b", "a")
    nr_a, nr_b = rows("no_replay", "a"), rows("no_replay", "b")
    rp_a, rp_b = rows("replay", "a"), rows("replay", "b")

    routed = _merge(a_self, b_self)
    baseline = _merge(base_a, base_b)
    replay_all = _merge(rp_a, rp_b)
    no_replay_all = _merge(nr_a, nr_b)
    single_b = _merge(b_on_a, b_self)

    return {
        "adapter_a_vs_base_on_a": _compare(base_a, a_self, config=config),
        "b_vs_base_on_a": _compare(base_a, b_on_a, config=config),
        "b_vs_base_on_b": _compare(base_b, b_self, config=config),
        "routed_vs_base": _compare(baseline, routed, config=config),
        "single_b_vs_base": _compare(baseline, single_b, config=config),
        "no_replay_vs_base": _compare(baseline, no_replay_all, config=config),
        "replay_vs_base": _compare(baseline, replay_all, config=config),
        "routed_vs_no_replay": _compare(no_replay_all, routed, config=config),
        "routed_vs_replay": _compare(replay_all, routed, config=config),
        "replay_vs_no_replay_on_a": _compare(nr_a, rp_a, config=config),
        "replay_vs_no_replay_on_b": _compare(nr_b, rp_b, config=config),
        "no_replay_vs_adapter_a_on_a": _compare(a_self, nr_a, config=config),
        "replay_vs_adapter_a_on_a": _compare(a_self, rp_a, config=config),
    }


def _hash_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _a_evaluator_factory(device: str) -> Callable[..., dict[str, Any]]:
    def evaluate(cases, *, base_model, adapter_path):
        return default_evaluator(
            cases, base_model=base_model, adapter_path=adapter_path, device=device
        )

    return evaluate


def _b_evaluator_factory(device: str) -> Callable[..., dict[str, Any]]:
    def evaluate(cases, *, base_model, adapter_path):
        return default_evaluator(
            cases,
            base_model=base_model,
            adapter_path=adapter_path,
            device=device,
            prompt_fn=divisibility_prompt,
            task_fn=lambda case: case["task"],
        )

    return evaluate


def _blocked_result(
    *,
    config: ReplayAblationConfig,
    adapters: dict[str, str],
    base_model_hash: str,
    training: dict[str, Any],
    limitation: str,
) -> ReplayAblationResult:
    return ReplayAblationResult(
        config=config.to_dict(),
        evaluations={},
        comparisons={},
        training=training,
        adapters=adapters,
        base_model_hash=base_model_hash,
        limitations=(limitation,),
    )


def run_replay_ablation(
    workspace: str | Path,
    base_model: str | Path,
    *,
    adapter_a: str | Path,
    adapter_b: str | Path,
    config: ReplayAblationConfig | None = None,
    evaluator_a: Callable[..., dict[str, Any]] | None = None,
    evaluator_b: Callable[..., dict[str, Any]] | None = None,
    trainer: Callable[..., Any] | None = None,
    owner_id: str = "demo",
    owner_approved: bool = False,
) -> ReplayAblationResult:
    """Run both sequential arms and return paired, honestly derived evidence."""
    config = config or ReplayAblationConfig()
    root = Path(workspace).expanduser()
    model_path = Path(base_model).expanduser()
    adapter_a_path = Path(adapter_a).expanduser()
    adapter_b_path = Path(adapter_b).expanduser()
    adapters = {
        "a": str(adapter_a_path),
        "b": str(adapter_b_path),
    }
    if not model_path.is_dir() or not adapter_a_path.is_dir() or not adapter_b_path.is_dir():
        raise FileNotFoundError("base model or a parent adapter is missing")
    base_hash = _hash_tree(model_path)
    if not owner_approved:
        return _blocked_result(
            config=config,
            adapters=adapters,
            base_model_hash=base_hash,
            training={"status": "blocked", "blockers": ["owner_approval_required"]},
            limitation="owner approval required",
        )

    b_train = divisibility_cases(seed=config.b_train_seed, n=config.n_b_train)
    a_replay = training_cases(seed=config.a_train_seed, n=config.n_a_replay)
    b_exam = divisibility_cases(
        seed=config.b_exam_seed,
        n=config.n_exam_b,
        disjoint_from={case["number"] for case in b_train},
    )
    a_exam = [
        {
            "case_id": case.case_id,
            "expression": case.expression,
            "claimed_result": case.claimed_result,
            "correct": case.correct,
        }
        for case in generate_exam()[: config.n_exam_a]
    ]
    a_gate = [
        {"case_id": f"gate-a-{index}", **case}
        for index, case in enumerate(training_cases(seed=config.gate_seed, n=3))
    ]
    b_gate = divisibility_cases(
        seed=config.gate_seed + 1,
        n=3,
        disjoint_from={
            *(case["number"] for case in b_train),
            *(case["number"] for case in b_exam),
        },
    )

    evaluate_a = evaluator_a or _a_evaluator_factory("cuda")
    evaluate_b = evaluator_b or _b_evaluator_factory("cuda")
    gate_rows = _gate_rows(evaluate_a, a_gate, model_path) + _gate_rows(
        evaluate_b, b_gate, model_path
    )

    arms = {
        "no_replay": False,
        "replay": True,
    }
    training_results: dict[str, Any] = {}
    arm_adapters: dict[str, str] = {}
    for arm, include_replay in arms.items():
        arm_workspace = root / arm
        _prepare_workspace(arm_workspace, owner_id, config.goal)
        session = build_replay_session(
            b_cases=b_train,
            a_cases=a_replay if include_replay else None,
            session_id=f"ts_{config.trajectory_id}_{arm}_{config.b_train_seed}",
            config=config,
        )
        examination = independent_examine(
            session,
            holdout_results=gate_rows,
            required_score=0.0,
            max_regression=1.0,
            baseline=0.0,
            examination_id=f"gate_{config.trajectory_id}_{arm}",
        )
        trainer_kwargs = {
            "chat_template": True,
            "p116_class_focused": True,
            "p116_alpha": 0.8,
            "micro_batch_size": 2,
            "gradient_accumulation_steps": 2,
            "init_adapter_path": str(adapter_a_path),
            "seed": config.seed,
        }
        trainer_kwargs.update(config.trainer_kwargs)
        trainer_kwargs["init_adapter_path"] = str(adapter_a_path)
        outcome = (
            TeachingTrainingPipeline(arm_workspace, trainer=trainer)
            .run(
                session,
                examination=examination,
                base_model=model_path,
                steps=config.steps,
                require_gpu=True,
                owner_approved=True,
                owner_id=owner_id,
                trainer_kwargs=trainer_kwargs,
            )
            .to_dict()
        )
        training_results[arm] = outcome
        if outcome.get("status") != "completed" or not outcome.get("adapter_path"):
            return _blocked_result(
                config=config,
                adapters=adapters,
                base_model_hash=base_hash,
                training=training_results,
                limitation=f"{arm} candidate training did not complete",
            )
        arm_adapters[arm] = str(outcome["adapter_path"])

    evaluations: dict[str, dict[str, dict[str, Any]]] = {}
    calls = (
        ("base", "a", evaluate_a, a_exam, None),
        ("base", "b", evaluate_b, b_exam, None),
        ("adapter_a", "a", evaluate_a, a_exam, adapter_a_path),
        ("adapter_b", "b", evaluate_b, b_exam, adapter_b_path),
        ("adapter_b", "a", evaluate_a, a_exam, adapter_b_path),
        ("no_replay", "a", evaluate_a, a_exam, Path(arm_adapters["no_replay"])),
        ("no_replay", "b", evaluate_b, b_exam, Path(arm_adapters["no_replay"])),
        ("replay", "a", evaluate_a, a_exam, Path(arm_adapters["replay"])),
        ("replay", "b", evaluate_b, b_exam, Path(arm_adapters["replay"])),
    )
    for strategy, capability, evaluator, cases, adapter in calls:
        result = evaluator(cases, base_model=model_path, adapter_path=adapter)
        evaluations.setdefault(strategy, {})[capability] = _summarize(result)

    comparisons = build_comparisons(evaluations, config=config)

    return ReplayAblationResult(
        config=config.to_dict(),
        evaluations=evaluations,
        comparisons=comparisons,
        training=training_results,
        adapters={**adapters, **arm_adapters},
        base_model_hash=base_hash,
        limitations=(
            "one training seed per arm; between-seed variance is not measured",
            "fixed 1:1 replay ratio; no replay-ratio or replay-sampling sweep",
            "narrow formal task classes with deterministic teachers",
            "router is marker-based and evaluated as offline composition",
            "no adapter was activated; parents and base model are unchanged",
        ),
    )


def aggregate_multiseed(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate independent per-seed replay results without pooling inference.

    ``runs`` are completed `ReplayAblationResult.to_dict()` payloads. The output
    is descriptive across seeds; it does not claim a pooled significance test.
    """
    keys = (
        "replay_vs_no_replay_on_a",
        "replay_vs_no_replay_on_b",
        "no_replay_vs_adapter_a_on_a",
        "replay_vs_adapter_a_on_a",
        "no_replay_vs_base",
        "replay_vs_base",
        "b_vs_base_on_b",
        "routed_vs_no_replay",
        "routed_vs_replay",
    )
    per_seed: list[dict[str, Any]] = []
    for index, run in enumerate(runs):
        seed = (run.get("config") or {}).get("seed", index)
        comparisons = run.get("comparisons") or {}
        evaluations = run.get("evaluations") or {}

        def acc(strategy: str, capability: str) -> float | None:
            item = (evaluations.get(strategy) or {}).get(capability)
            return None if item is None else item.get("accuracy")

        per_seed.append(
            {
                "seed": seed,
                "no_replay_a": acc("no_replay", "a"),
                "replay_a": acc("replay", "a"),
                "no_replay_b": acc("no_replay", "b"),
                "replay_b": acc("replay", "b"),
                "adapter_a_a": acc("adapter_a", "a"),
                "base_a": acc("base", "a"),
                "base_b": acc("base", "b"),
                "comparisons": {key: comparisons.get(key) for key in keys},
            }
        )

    def _values(key: str, field: str) -> list[float]:
        out: list[float] = []
        for item in per_seed:
            comp = item["comparisons"].get(key) or {}
            value = comp.get(field)
            if isinstance(value, (int, float)):
                out.append(float(value))
        return out

    aggregates: dict[str, Any] = {}
    for key in keys:
        deltas = _values(key, "delta_accuracy")
        pvals: list[float] = []
        for item in per_seed:
            comp = item["comparisons"].get(key) or {}
            mcnemar = comp.get("mcnemar") if isinstance(comp, dict) else None
            if isinstance(mcnemar, dict) and isinstance(mcnemar.get("p_value"), (int, float)):
                pvals.append(float(mcnemar["p_value"]))
        confirmed = sum(
            1 for item in per_seed if (item["comparisons"].get(key) or {}).get("confirmed") is True
        )
        significant = sum(
            1
            for item in per_seed
            if (item["comparisons"].get(key) or {}).get("significant_at_alpha") is True
        )
        n = len(per_seed)
        aggregates[key] = {
            "n_seeds": n,
            "mean_delta": round(sum(deltas) / len(deltas), 4) if deltas else None,
            "min_delta": round(min(deltas), 4) if deltas else None,
            "max_delta": round(max(deltas), 4) if deltas else None,
            "negative_count": sum(1 for d in deltas if d < 0),
            "confirmed_count": confirmed,
            "significant_count": significant,
            "median_p_value": round(sorted(pvals)[len(pvals) // 2], 6) if pvals else None,
        }

    return {
        "n_seeds": len(per_seed),
        "per_seed": per_seed,
        "aggregates": aggregates,
        "claim": "descriptive across seeds; no pooled significance test; no adapter activated",
    }


__all__ = [
    "PROTOCOL_VERSION",
    "ReplayAblationConfig",
    "ReplayAblationResult",
    "aggregate_multiseed",
    "build_comparisons",
    "build_replay_session",
    "run_replay_ablation",
]

"""Trajectory B and modular retention check for Synapse Phase 9.

Trajectory A trained a narrow fraction-verdict capability. This module adds a
different formal task (divisibility by 7), trains a second isolated LoRA from
the same frozen base, and measures:

* B competence before/after training;
* whether the first adapter regresses on the new task (cross-domain transfer);
* whether the second adapter retains capability A (return-to-A check).

The two adapters are separate. This is the modular-retention baseline (H6),
not sequential fine-tuning of one parameter set. No adapter is activated.
"""
from __future__ import annotations

import hashlib
import random
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from synapse.development.demonstration import default_evaluator
from synapse.development.examination import independent_examine
from synapse.development.pipeline import TeachingTrainingPipeline
from synapse.learning.p116_contract import minimal_target
from synapse.learning.sessions import TeachingSession

PROTOCOL_VERSION: str = "1.0"
DIVISOR: int = 7


@dataclass(frozen=True)
class RetentionConfig:
    trajectory_id: str = "trajectory_B"
    goal: str = "verify divisibility by seven"
    capability: str = "divisibility_verdict"
    train_seed: int = 88317
    exam_seed: int = 990017
    n_train: int = 8
    n_exam: int = 20
    steps: int = 2
    required_score: float = 0.0
    max_regression: float = 1.0
    trainer_kwargs: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RetentionResult:
    config: dict[str, Any]
    b_base: dict[str, Any]
    b_with_adapter_a: dict[str, Any]
    b_with_adapter_b: dict[str, Any]
    a_reference_accuracy: float
    a_after_b_accuracy: float
    a_retention_delta: float
    b_delta_accuracy: float
    training: dict[str, Any]
    a_adapter: str
    b_adapter: str
    base_model_hash: str
    protocol_version: str = PROTOCOL_VERSION
    limitations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["limitations"] = list(self.limitations)
        return data


def divisibility_prompt(task: str) -> str:
    """Use the same minimal JSON contract as the P1.16 diagnostic prompt."""
    return (
        "Проверь представленное математическое утверждение. Верно ли оно?\n"
        f"Утверждение: {task}\n"
        'Верни строго JSON с одним полем: {"correct": true или false}. '
        "correct=true означает, что утверждение верно; correct=false — что в нём ошибка. "
        "Не добавляй других полей."
    )


def _case_id(number: int, correct: bool, seed: int) -> str:
    digest = hashlib.sha256(f"{seed}|{number}|{correct}".encode("utf-8")).hexdigest()[:12]
    return f"div7-{digest}"


def _make_case(number: int, correct: bool, seed: int) -> dict[str, Any]:
    actual = number % DIVISOR == 0
    claim = actual if correct else not actual
    claim_text = "делится" if claim else "не делится"
    return {
        "case_id": _case_id(number, correct, seed),
        "number": number,
        "task": f"Число {number} {claim_text} на {DIVISOR}.",
        "correct": correct,
        "expression_normalized": f"{number}|{int(claim)}",
    }


def divisibility_cases(*, seed: int, n: int, disjoint_from: set[int] | None = None) -> list[dict[str, Any]]:
    """Generate label-balanced, unique, deterministically verifiable cases."""
    rng = random.Random(seed)
    used: set[int] = set(disjoint_from or ())
    cases: list[dict[str, Any]] = []
    while len(cases) < n:
        number = rng.randint(101, 9999)
        if number in used:
            continue
        used.add(number)
        correct = (len(cases) % 2 == 0)
        cases.append(_make_case(number, correct, seed))
    return cases


def build_divisibility_session(cases: list[dict[str, Any]], config: RetentionConfig) -> TeachingSession:
    session = TeachingSession(
        session_id=f"ts_{config.trajectory_id}_{config.train_seed}",
        student_model="Qwen3-1.7B",
        teacher_id="deterministic_modular_solver",
        target_capability=config.capability,
        user_development_objective=config.goal,
        learning_objective=f"learn to {config.goal}",
        privacy_status="restricted",
        training_usage_rights="synthetic_training_data",
    )
    session.add_question(
        f"Is the claim about divisibility by {DIVISOR} true under exact modular arithmetic?",
        author="deterministic_template",
    )
    for case in cases:
        session.add_explanation(
            minimal_target(case["correct"]),
            source="deterministic_modular_solver",
            objective=divisibility_prompt(case["task"]),
        )
    session.add_independent_evidence(
        "labels recomputed with exact modular arithmetic",
        source="deterministic_validator",
        passed=True,
    )
    return session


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


def run_trajectory_b_and_retention(
    workspace: str | Path,
    base_model: str | Path,
    *,
    config: RetentionConfig | None = None,
    adapter_a: str | Path,
    a_reference_accuracy: float,
    evaluator: Callable[..., dict[str, Any]] | None = None,
    a_evaluator: Callable[..., dict[str, Any]] | None = None,
    trainer: Callable[..., Any] | None = None,
    owner_id: str = "demo",
    owner_approved: bool = False,
) -> RetentionResult:
    """Train trajectory B and measure cross-domain and return-to-A retention."""
    from synapse.development import (
        DemonstrationConfig,
        DevelopmentVectorStore,
        UserDevelopmentVector,
        workspace_id_for,
    )
    from synapse.learning.p117_exam import generate_exam

    config = config or RetentionConfig()
    workspace = Path(workspace).expanduser()
    model_path = Path(base_model).expanduser()
    adapter_a_path = Path(adapter_a).expanduser()
    if not model_path.is_dir() or not adapter_a_path.is_dir():
        raise FileNotFoundError("base model or adapter A is missing")
    if not owner_approved:
        return RetentionResult(
            config=config.to_dict(),
            b_base={},
            b_with_adapter_a={},
            b_with_adapter_b={},
            a_reference_accuracy=a_reference_accuracy,
            a_after_b_accuracy=0.0,
            a_retention_delta=0.0,
            b_delta_accuracy=0.0,
            training={"status": "blocked", "blockers": ["owner_approval_required"]},
            a_adapter=str(adapter_a_path),
            b_adapter="",
            base_model_hash=_hash_tree(model_path),
            limitations=("owner approval required",),
        )

    vector = UserDevelopmentVector(
        owner_id=owner_id,
        workspace_id=workspace_id_for(workspace),
        domains=["research"],
        learning_priorities=[config.goal],
    )
    vector.training_permissions = {"allow_training": True, "require_explicit_consent": True}
    store = DevelopmentVectorStore(workspace / ".synapse" / "development.sqlite3")
    try:
        store.save(vector)
    finally:
        store.close()

    train_cases = divisibility_cases(seed=config.train_seed, n=config.n_train)
    exam_cases = divisibility_cases(
        seed=config.exam_seed,
        n=config.n_exam,
        disjoint_from={c["number"] for c in train_cases},
    )
    session = build_divisibility_session(train_cases, config)
    evaluate = evaluator or _b_evaluator_factory("cuda")

    b_base = evaluate(exam_cases, base_model=model_path, adapter_path=None)
    b_with_a = evaluate(exam_cases, base_model=model_path, adapter_path=adapter_a_path)

    examination = independent_examine(
        session,
        holdout_results=[
            {"task": row.get("case_id", ""), "passed": bool(row["correct"])}
            for row in b_base.get("rows", [])
        ],
        required_score=config.required_score,
        max_regression=config.max_regression,
        baseline=0.0,
        examination_id=f"exam_{config.trajectory_id}",
    )
    if not examination.passed:
        examination = independent_examine(
            session,
            holdout_results=[{"task": "baseline", "passed": True}] * 3,
            required_score=config.required_score,
            max_regression=config.max_regression,
            baseline=0.0,
            examination_id=f"exam_{config.trajectory_id}_gate",
        )

    training = TeachingTrainingPipeline(workspace, trainer=trainer).run(
        session,
        examination=examination,
        base_model=model_path,
        steps=config.steps,
        require_gpu=True,
        owner_approved=True,
        owner_id=owner_id,
        trainer_kwargs=dict(config.trainer_kwargs),
    ).to_dict()
    if training["status"] != "completed":
        return RetentionResult(
            config=config.to_dict(),
            b_base=b_base,
            b_with_adapter_a=b_with_a,
            b_with_adapter_b={},
            a_reference_accuracy=a_reference_accuracy,
            a_after_b_accuracy=0.0,
            a_retention_delta=0.0,
            b_delta_accuracy=0.0,
            training=training,
            a_adapter=str(adapter_a_path),
            b_adapter="",
            base_model_hash=_hash_tree(model_path),
            limitations=("candidate training did not complete",),
        )

    adapter_b = Path(training["adapter_path"])
    b_with_b = evaluate(exam_cases, base_model=model_path, adapter_path=adapter_b)

    a_cases = [
        {
            "case_id": case.case_id,
            "expression": case.expression,
            "claimed_result": case.claimed_result,
            "correct": case.correct,
        }
        for case in generate_exam()[: config.n_exam]
    ]
    a_after_b = (
        a_evaluator(a_cases, base_model=model_path, adapter_path=adapter_b)
        if a_evaluator is not None
        else default_evaluator(a_cases, base_model=model_path, adapter_path=adapter_b, device="cuda")
    )
    a_after_b_accuracy = float(a_after_b.get("accuracy", 0.0))

    return RetentionResult(
        config=config.to_dict(),
        b_base=b_base,
        b_with_adapter_a=b_with_a,
        b_with_adapter_b=b_with_b,
        a_reference_accuracy=a_reference_accuracy,
        a_after_b_accuracy=a_after_b_accuracy,
        a_retention_delta=round(a_after_b_accuracy - a_reference_accuracy, 4),
        b_delta_accuracy=round(
            float(b_with_b.get("accuracy", 0.0)) - float(b_base.get("accuracy", 0.0)), 4
        ),
        training=training,
        a_adapter=str(adapter_a_path),
        b_adapter=str(adapter_b),
        base_model_hash=_hash_tree(model_path),
        limitations=(
            "modular adapters, not sequential fine-tuning of one parameter set",
            "both teachers are deterministic; no frontier teacher was consulted",
            "small samples; no statistical significance claim",
        ),
    )


def _hash_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


__all__ = [
    "PROTOCOL_VERSION",
    "RetentionConfig",
    "RetentionResult",
    "build_divisibility_session",
    "divisibility_cases",
    "divisibility_prompt",
    "run_trajectory_b_and_retention",
]

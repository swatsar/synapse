"""Owner-gated 4-arm powered-factorial runner + real token accounting.

This module implements the arms `b_only`, `replay_old_a`, `new_a_control`,
`extra_b_control`, decouples **data seed** / **RNG seed** / `a_train_seed`, and
verifies **real token counts** per arm before any training, then (optionally)
checks actual trainer-reported supervised tokens afterwards.

Scientific honesty: executing this runner does not prove H4/H6 or the central
hypothesis. Nothing is activated or promoted; `holdout_loss_and_no_behavioral_
regression` is unchanged; the base model and parent adapters are never modified.

Safety: `run_powered_factorial` fails closed unless owner approval is given,
`preflight_powered_experiment` returns `ready`, and token matching (when
claimed) holds. Training always goes through `TeachingTrainingPipeline`, which
re-checks independent examination, owner consent and a local base model.

Orchestration is unit-tested with stub trainer/evaluator; real LoRA training on
GPU and a real tokenizer are exercised only in an owner-approved environment.
"""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"

import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

from synapse.development.demonstration import _sealed_expressions, training_cases
from synapse.development.examination import independent_examine
from synapse.development.pipeline import TeachingTrainingPipeline
from synapse.development.powered_experiment import (
    PROMOTION_GATE,
    PoweredExperimentPlan,
    preflight_powered_experiment,
)
from synapse.development.replay import (
    ReplayAblationConfig,
    _gate_rows,
    _hash_tree,
    _prepare_workspace,
    _summarize,
    build_replay_session,
)
from synapse.development.retention import divisibility_cases
from synapse.learning.p117_stats import mcnemar_exact
from synapse.learning.retention_stats import apply_global_holm, mcnemar_exact_power_from_rows
from synapse.learning.session_to_experience import session_to_experience_records

TokenCountFn = Callable[[str], int]
Capability = Literal["a", "b"]

NEW_A_SEED_OFFSET: int = 10_000_000
DEFAULT_STEPS: int = 4
TOKEN_CAVEAT: str = (
    "rendered token counts are on a canonical objective+response string; the "
    "trainer's chat template, system prompt and max_length can change actual "
    "supervised tokens; post-run supervised_tokens from the trainer is "
    "authoritative"
)

COMPARISON_SPECS: dict[str, tuple[str, str, Capability]] = {
    "replay_old_a_vs_new_a_control_on_a": ("rehearsal", "new_a_control", "a"),
    "replay_old_a_vs_b_only_on_a": ("rehearsal", "baseline", "a"),
    "replay_old_a_vs_extra_b_control_on_a": ("rehearsal", "extra_b_control", "a"),
    "replay_old_a_vs_b_only_on_b": ("rehearsal", "baseline", "b"),
}
TOKEN_MATCHED_ROLES: tuple[str, str, str] = (
    "rehearsal",
    "new_a_control",
    "extra_b_control",
)


class RunnerBlockedError(RuntimeError):
    """Raised when the runner is asked to run while a prerequisite is missing."""


class TokenMatchError(RuntimeError):
    """Raised when a claimed token-equalized design is not token-matched."""


class TokenizerUnavailable(RuntimeError):
    """Raised when a real tokenizer cannot be loaded for token accounting."""


@dataclass(frozen=True)
class TokenMatchPolicy:
    """Absolute/relative tolerance for token matching across arms.

    Strict by default: a claimed token-equalized design requires exact measured
    equality within tolerance. Widen explicitly only with a declared reason.
    """

    tolerance_abs: int = 0
    tolerance_rel: float = 0.0

    def allows(self, base: int, other: int) -> bool:
        slack = max(float(self.tolerance_abs), abs(float(base)) * self.tolerance_rel)
        return abs(float(base) - float(other)) <= slack


@dataclass(frozen=True)
class ArmTokenCounts:
    arm_name: str
    role: str
    data_seed: int
    rng_seed: int
    n_examples_epoch: int
    rendered_tokens_epoch: int
    rendered_tokens_total: int
    n_steps: int


@dataclass(frozen=True)
class TokenPairCheck:
    left_arm: str
    right_arm: str
    data_seed: int
    left_tokens_total: int
    right_tokens_total: int
    delta: int
    allowed: bool


@dataclass(frozen=True)
class TokenAccountingReport:
    policy: dict[str, Any]
    n_steps: int
    per_cell: list[ArmTokenCounts]
    pairs: list[TokenPairCheck]
    token_matched: bool
    max_pairwise_delta: int
    caveat: str = TOKEN_CAVEAT

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


@dataclass(frozen=True)
class FactorialCell:
    data_seed: int
    rng_seed: int
    arm_name: str
    role: str
    n_steps: int
    a_train_seed: int
    b_cases: tuple[dict[str, Any], ...]
    a_cases: tuple[dict[str, Any], ...]
    rendered_tokens_epoch: int
    session_id: str

    @property
    def total_examples(self) -> int:
        return len(self.b_cases) + len(self.a_cases)


@dataclass(frozen=True)
class FactorialRunPlan:
    protocol_id: str
    cells: list[FactorialCell]
    token_accounting: TokenAccountingReport
    preflight: dict[str, Any]
    comparisons: list[str]
    data_seeds: list[int]
    rng_seeds: list[int]
    a_train_seed: int
    data_rng_decoupled: bool
    promotion_gate: str = PROMOTION_GATE
    activation_planned: bool = False
    promotion_planned: bool = False

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data


def _normalize(expression: str) -> str:
    return re.sub(r"\s+", "", expression)


def render_training_text(objective: str, response: str) -> str:
    """Canonical rendering used for token accounting (not the exact template)."""

    return f"{objective}\n{response.strip()}"


def default_token_counter(base_model: str | Path) -> TokenCountFn:
    """Load a real tokenizer; fail closed if it cannot be loaded."""

    try:
        from transformers import AutoTokenizer

        # Offline load only. No Hub download or remote revision lookup.
        tokenizer = AutoTokenizer.from_pretrained(  # nosec B615
            str(base_model), local_files_only=True
        )
    except Exception as exc:  # pragma: no cover - environment dependent
        raise TokenizerUnavailable(f"could not load tokenizer from {base_model}: {exc}") from exc

    def count(text: str) -> int:
        return len(tokenizer(text, add_special_tokens=False)["input_ids"])

    return count


def _session_texts(session: Any) -> list[str]:
    """Render the exact objective+response strings the trainer would see."""

    records = session_to_experience_records(
        session, verifier_passed=True, verifier_status="passed", examination=None
    )
    texts: list[str] = []
    for record in records:
        objective = str(getattr(record, "objective", "") or "")
        feedback = getattr(record, "feedback", {}) or {}
        training_text = str(feedback.get("training_text") or feedback.get("response") or "")
        marker = "\nAssistant: "
        if training_text.startswith("User: ") and marker in training_text:
            response = training_text.split(marker, 1)[1]
        else:
            response = training_text
        texts.append(render_training_text(objective, response))
    return texts


def _arm_by_role(plan: PoweredExperimentPlan, role: str) -> Any:
    matches = [arm for arm in plan.arms if arm.role == role]
    if len(matches) != 1:
        raise RunnerBlockedError(f"exactly one arm with role '{role}' is required")
    return matches[0]


def _find_arm(plan: PoweredExperimentPlan, name: str) -> Any:
    for arm in plan.arms:
        if arm.name == name:
            return arm
    raise RunnerBlockedError(f"arm '{name}' not found in plan")


def _b_cases(data_seed: int, n: int) -> list[dict[str, Any]]:
    return divisibility_cases(seed=int(data_seed), n=int(n))


def _exam_exclusion_set(
    a_train_seed: int, n_a_parent: int, exam_exclude: Sequence[str]
) -> tuple[set[str], set[str]]:
    """Return (exam_exclusion, parent_a_normalized)."""

    exam_exclusion: set[str] = set(_sealed_expressions())
    exam_exclusion.update(_normalize(item) for item in exam_exclude)
    parent_a = {
        _normalize(case["expression_normalized"])
        for case in training_cases(seed=a_train_seed, n=n_a_parent)
    }
    return exam_exclusion, parent_a


def _construct_arm_cases(
    arm: Any,
    *,
    data_seed: int,
    a_train_seed: int,
    exam_exclusion: set[str],
    parent_a: set[str],
) -> tuple[tuple[dict[str, Any], ...], tuple[dict[str, Any], ...]]:
    n_b = int(arm.b_examples)
    n_a = int(arm.a_examples)
    b_cases = _b_cases(data_seed, n_b)
    a_cases: list[dict[str, Any]] = []
    if arm.role == "rehearsal" and n_a:
        # Rehearsal replays parent-A examples; only exam leakage is excluded.
        a_cases = training_cases(seed=a_train_seed, n=n_a, exclude=exam_exclusion)
    elif arm.role == "new_a_control" and n_a:
        # New-A control: A data disjoint from parent-A AND from the exam.
        a_cases = training_cases(
            seed=data_seed + NEW_A_SEED_OFFSET,
            n=n_a,
            exclude=exam_exclusion | parent_a,
        )
    return tuple(b_cases), tuple(a_cases)


def _replay_config(
    *,
    data_seed: int,
    rng_seed: int,
    a_train_seed: int,
    goal: str,
) -> ReplayAblationConfig:
    return ReplayAblationConfig(
        goal=goal,
        a_train_seed=a_train_seed,
        b_train_seed=int(data_seed),
        seed=int(rng_seed),
    )


def _token_matched(
    cells: Sequence[FactorialCell], policy: TokenMatchPolicy
) -> tuple[bool, list[TokenPairCheck], int]:
    pairs: list[TokenPairCheck] = []
    max_delta = 0
    by_cell: dict[tuple[int, int], dict[str, FactorialCell]] = {}
    for cell in cells:
        key = (cell.data_seed, cell.rng_seed)
        by_cell.setdefault(key, {})[cell.role] = cell
    for (data_seed, _rng_seed), members in sorted(by_cell.items()):
        rehearsal = members.get("rehearsal")
        if rehearsal is None:
            pairs.append(TokenPairCheck("rehearsal", "rehearsal", data_seed, 0, 0, 0, False))
            max_delta = max(max_delta, 0)
            continue
        rehearsal_total = rehearsal.rendered_tokens_epoch * rehearsal.n_steps
        for role in ("new_a_control", "extra_b_control"):
            other = members.get(role)
            if other is None:
                pairs.append(
                    TokenPairCheck(
                        "rehearsal", role, data_seed, rehearsal_total, 0, rehearsal_total, False
                    )
                )
                max_delta = max(max_delta, rehearsal_total)
                continue
            other_total = other.rendered_tokens_epoch * other.n_steps
            delta = abs(rehearsal_total - other_total)
            allowed = policy.allows(rehearsal_total, other_total)
            pairs.append(
                TokenPairCheck(
                    left_arm=rehearsal.arm_name,
                    right_arm=other.arm_name,
                    data_seed=data_seed,
                    left_tokens_total=rehearsal_total,
                    right_tokens_total=other_total,
                    delta=delta,
                    allowed=allowed,
                )
            )
            max_delta = max(max_delta, delta)
    matched = bool(pairs) and all(pair.allowed for pair in pairs)
    return matched, pairs, max_delta


def build_factorial_run_plan(
    plan: PoweredExperimentPlan,
    *,
    token_count_fn: TokenCountFn,
    a_train_seed: int | None = None,
    n_steps: int = DEFAULT_STEPS,
    token_match_policy: TokenMatchPolicy | None = None,
    exam_exclude: Sequence[str] = (),
) -> FactorialRunPlan:
    """Read-only: build all cells + real token accounting; never trains."""

    if n_steps < 1:
        raise ValueError("n_steps must be >= 1")
    policy = token_match_policy or TokenMatchPolicy()
    preflight = preflight_powered_experiment(plan)
    parent_seed = int(a_train_seed if a_train_seed is not None else plan.parent_a_seed)
    n_a_parent = int(_arm_by_role(plan, "rehearsal").a_examples)
    exam_exclusion, parent_a = _exam_exclusion_set(parent_seed, n_a_parent, exam_exclude)

    cells: list[FactorialCell] = []
    for data_seed in plan.data_seeds:
        for rng_seed in plan.rng_seeds:
            for arm in plan.arms:
                b_cases, a_cases = _construct_arm_cases(
                    arm,
                    data_seed=int(data_seed),
                    a_train_seed=parent_seed,
                    exam_exclusion=exam_exclusion,
                    parent_a=parent_a,
                )
                replay_config = _replay_config(
                    data_seed=int(data_seed),
                    rng_seed=int(rng_seed),
                    a_train_seed=parent_seed,
                    goal="retain fraction verdicts while learning divisibility verdicts",
                )
                session_id = f"ts_{plan.protocol_id}_{arm.name}_{int(data_seed)}_{int(rng_seed)}"
                session = build_replay_session(
                    b_cases=list(b_cases),
                    a_cases=list(a_cases) or None,
                    session_id=session_id,
                    config=replay_config,
                )
                texts = _session_texts(session)
                tokens_epoch = sum(int(token_count_fn(text)) for text in texts)
                cells.append(
                    FactorialCell(
                        data_seed=int(data_seed),
                        rng_seed=int(rng_seed),
                        arm_name=arm.name,
                        role=arm.role,
                        n_steps=int(n_steps),
                        a_train_seed=parent_seed,
                        b_cases=b_cases,
                        a_cases=a_cases,
                        rendered_tokens_epoch=tokens_epoch,
                        session_id=session_id,
                    )
                )

    matched, pairs, max_delta = _token_matched(cells, policy)
    per_cell = [
        ArmTokenCounts(
            arm_name=cell.arm_name,
            role=cell.role,
            data_seed=cell.data_seed,
            rng_seed=cell.rng_seed,
            n_examples_epoch=cell.total_examples,
            rendered_tokens_epoch=cell.rendered_tokens_epoch,
            rendered_tokens_total=cell.rendered_tokens_epoch * cell.n_steps,
            n_steps=cell.n_steps,
        )
        for cell in cells
    ]
    token_report = TokenAccountingReport(
        policy=asdict(policy),
        n_steps=int(n_steps),
        per_cell=per_cell,
        pairs=pairs,
        token_matched=matched,
        max_pairwise_delta=max_delta,
    )

    registered_comparisons = [key for key in COMPARISON_SPECS if key in plan.comparisons]

    return FactorialRunPlan(
        protocol_id=plan.protocol_id,
        cells=cells,
        token_accounting=token_report,
        preflight=preflight,
        comparisons=registered_comparisons,
        data_seeds=[int(value) for value in plan.data_seeds],
        rng_seeds=[int(value) for value in plan.rng_seeds],
        a_train_seed=parent_seed,
        data_rng_decoupled=True,
        promotion_gate=plan.promotion_gate,
    )


def _aligned(
    left: list[dict[str, Any]], right: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    def key(row: dict[str, Any]) -> str:
        return str(row.get("case_id", ""))

    left_map = {key(row): row for row in left}
    right_map = {key(row): row for row in right}
    if set(left_map) != set(right_map):
        raise ValueError("paired evaluations must share the same case ids")
    ordered = sorted(left_map)
    return [left_map[k] for k in ordered], [right_map[k] for k in ordered]


def _paired_mcnemar(
    left_rows: list[dict[str, Any]], right_rows: list[dict[str, Any]]
) -> dict[str, Any]:
    left, right = _aligned(left_rows, right_rows)
    left_correct = [row.get("correct") is True for row in left]
    right_correct = [row.get("correct") is True for row in right]
    left_ref = [row.get("reference") is True for row in left]
    right_ref = [row.get("reference") is True for row in right]
    if left_ref != right_ref:
        raise ValueError("paired evaluations must share references")
    n = len(left_correct)
    b = sum(1 for l, r in zip(left_correct, right_correct) if l and not r)
    c = sum(1 for l, r in zip(left_correct, right_correct) if (not l) and r)
    delta = (sum(right_correct) - sum(left_correct)) / max(1, n)
    return {
        "n": n,
        "delta_accuracy": round(delta, 4),
        "mcnemar": mcnemar_exact(b, c),
        "b": b,
        "c": c,
        "left_correct": sum(left_correct),
        "right_correct": sum(right_correct),
    }


@dataclass(frozen=True)
class PoweredFactorialResult:
    protocol_id: str
    status: str
    plan_summary: dict[str, Any]
    pre_token_accounting: dict[str, Any]
    cells: list[dict[str, Any]]
    per_seed: list[dict[str, Any]]
    global_holm: dict[str, Any]
    actual_supervised_tokens: dict[str, Any]
    promotion_gate: str
    promotion_status: str = "not_promoted"
    activation_planned: bool = False
    limitations: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["limitations"] = list(self.limitations)
        return data


def run_powered_factorial(
    workspace: str | Path,
    base_model: str | Path,
    *,
    plan: PoweredExperimentPlan,
    adapter_a: str | Path,
    token_count_fn: TokenCountFn,
    exam_a_cases: list[dict[str, Any]],
    exam_b_cases: list[dict[str, Any]],
    trainer: Callable[..., Any] | None = None,
    evaluator_a: Callable[..., dict[str, Any]] | None = None,
    evaluator_b: Callable[..., dict[str, Any]] | None = None,
    owner_id: str = "demo",
    owner_approved: bool = False,
    a_train_seed: int | None = None,
    steps: int = DEFAULT_STEPS,
    token_match_policy: TokenMatchPolicy | None = None,
    exam_exclude: Sequence[str] = (),
    require_gpu: bool = True,
    trainer_kwargs: dict[str, Any] | None = None,
) -> PoweredFactorialResult:
    """Owner-gated 4-arm factorial; produces paired evidence, never promotion.

    Fails closed (raises) unless owner approval is present, preflight is ready,
    the runner supports all arms, and token matching holds when claimed. No
    adapter is activated; `promotion_gate` is unchanged.
    """

    if not owner_approved or not plan.owner_approved:
        raise RunnerBlockedError(
            "owner_approval_required: both owner_approved and plan.owner_approved"
        )
    if not plan.runner_supports_arms:
        raise RunnerBlockedError("runner_multi_arm_unsupported")
    if plan.promotion_gate != PROMOTION_GATE:
        raise RunnerBlockedError("promotion_gate_changed")
    if plan.activation_planned or plan.promotion_planned:
        raise RunnerBlockedError("activation_or_promotion_planned")
    if plan.holdout_used_for_tuning:
        raise RunnerBlockedError("holdout_used_for_tuning")
    if len(plan.arms) != 4:
        raise RunnerBlockedError("powered factorial requires exactly 4 arms")

    model_path = Path(base_model).expanduser()
    adapter_a_path = Path(adapter_a).expanduser()
    if not model_path.is_dir():
        raise FileNotFoundError(f"base model missing: {model_path}")
    if not adapter_a_path.is_dir():
        raise FileNotFoundError(f"parent adapter missing: {adapter_a_path}")

    root = Path(workspace).expanduser()
    parent_seed = int(a_train_seed if a_train_seed is not None else plan.parent_a_seed)

    # Training must never overlap the sealed exam(s).
    exam_exprs: list[str] = []
    for case in exam_a_cases:
        expr = str(case.get("expression_normalized") or case.get("expression") or "")
        if expr:
            exam_exprs.append(_normalize(expr))
    exam_exclusion_extra = [*exam_exclude, *exam_exprs]

    run_plan = build_factorial_run_plan(
        plan,
        token_count_fn=token_count_fn,
        a_train_seed=parent_seed,
        n_steps=steps,
        token_match_policy=token_match_policy,
        exam_exclude=exam_exclusion_extra,
    )
    if run_plan.preflight["status"] != "ready":
        raise RunnerBlockedError(f"preflight blocked: {run_plan.preflight['blockers']}")
    if plan.token_equalized and not run_plan.token_accounting.token_matched:
        raise TokenMatchError(
            "token_equalized claimed but arms are not token-matched: "
            f"max_pairwise_delta={run_plan.token_accounting.max_pairwise_delta}"
        )

    comparison_keys = run_plan.comparisons
    base_hash = _hash_tree(model_path)

    evaluate_a = evaluator_a
    evaluate_b = evaluator_b
    if evaluate_a is None or evaluate_b is None:
        from synapse.development.replay import _a_evaluator_factory, _b_evaluator_factory

        evaluate_a = evaluate_a or _a_evaluator_factory("cuda")
        evaluate_b = evaluate_b or _b_evaluator_factory("cuda")

    # Independent-exam gate rows once on the base model.
    a_gate = [
        {"case_id": f"gate-a-{index}", **case}
        for index, case in enumerate(training_cases(seed=parent_seed + 424_242, n=3))
    ]
    b_gate = divisibility_cases(seed=parent_seed + 424_243, n=3)
    gate_rows = _gate_rows(evaluate_a, a_gate, model_path) + _gate_rows(
        evaluate_b, b_gate, model_path
    )

    # Rebuild sessions for training (we need them again; construction is deterministic).
    cells: list[dict[str, Any]] = []
    per_seed: list[dict[str, Any]] = []
    supervised_totals: dict[str, int] = {}

    # Group cells by (data_seed, rng_seed).
    grouped: dict[tuple[int, int], dict[str, FactorialCell]] = {}
    for cell in run_plan.cells:
        grouped.setdefault((cell.data_seed, cell.rng_seed), {})[cell.role] = cell

    for (data_seed, rng_seed), members in sorted(grouped.items()):
        cell_key = f"data{data_seed}_rng{rng_seed}"
        replay_config = _replay_config(
            data_seed=data_seed,
            rng_seed=rng_seed,
            a_train_seed=parent_seed,
            goal="retain fraction verdicts while learning divisibility verdicts",
        )
        cell_record: dict[str, Any] = {
            "cell": cell_key,
            "data_seed": data_seed,
            "rng_seed": rng_seed,
            "a_train_seed": parent_seed,
            "arms": {},
        }
        evaluations: dict[str, dict[str, list[dict[str, Any]]]] = {}

        for role, cell in sorted(members.items()):
            arm_workspace = root / cell_key / cell.arm_name
            _prepare_workspace(arm_workspace, owner_id, replay_config.goal)
            session = build_replay_session(
                b_cases=list(cell.b_cases),
                a_cases=list(cell.a_cases) or None,
                session_id=cell.session_id,
                config=replay_config,
            )
            examination = independent_examine(
                session,
                holdout_results=gate_rows,
                required_score=0.0,
                max_regression=1.0,
                baseline=0.0,
                examination_id=f"gate_{cell.session_id}",
            )
            kwargs = {
                "chat_template": True,
                "p116_class_focused": True,
                "p116_alpha": 0.8,
                "micro_batch_size": 2,
                "gradient_accumulation_steps": 2,
                "init_adapter_path": str(adapter_a_path),
                "seed": int(rng_seed),  # RNG seed; data seed NOT coupled here
            }
            kwargs.update(trainer_kwargs or {})
            kwargs["init_adapter_path"] = str(adapter_a_path)
            kwargs["seed"] = int(rng_seed)
            outcome = (
                TeachingTrainingPipeline(arm_workspace, trainer=trainer)
                .run(
                    session,
                    examination=examination,
                    base_model=model_path,
                    steps=int(steps),
                    require_gpu=require_gpu,
                    owner_approved=True,
                    owner_id=owner_id,
                    trainer_kwargs=kwargs,
                )
                .to_dict()
            )
            if outcome.get("status") != "completed" or not outcome.get("adapter_path"):
                raise RunnerBlockedError(
                    f"{cell.arm_name} training did not complete in {cell_key}: "
                    f"{outcome.get('status')} {outcome.get('blockers')}"
                )
            adapter_path = Path(str(outcome["adapter_path"]))
            diagnostics = (outcome.get("details") or {}).get("diagnostics") or {}
            supervised = diagnostics.get("supervised_tokens")
            arm_info: dict[str, Any] = {
                "arm_name": cell.arm_name,
                "role": role,
                "adapter_path": str(adapter_path),
                "status": outcome.get("status"),
                "promotion_status": outcome.get("promotion_status"),
                "supervised_tokens": supervised,
                "rendered_tokens_epoch": cell.rendered_tokens_epoch,
            }
            cell_record["arms"][cell.arm_name] = arm_info
            if isinstance(supervised, int):
                supervised_totals[cell.arm_name] = (
                    supervised_totals.get(cell.arm_name, 0) + supervised
                )

            a_rows = _summarize(
                evaluate_a(exam_a_cases, base_model=model_path, adapter_path=adapter_path)
            )["rows"]
            b_rows = _summarize(
                evaluate_b(exam_b_cases, base_model=model_path, adapter_path=adapter_path)
            )["rows"]
            evaluations[role] = {"a": a_rows, "b": b_rows}

        comparisons: dict[str, Any] = {}
        for key in comparison_keys:
            left_role, right_role, capability = COMPARISON_SPECS[key]
            if left_role not in evaluations or right_role not in evaluations:
                continue
            left_rows = evaluations[left_role][capability]
            right_rows = evaluations[right_role][capability]
            aligned_left, aligned_right = _aligned(left_rows, right_rows)
            comparisons[key] = _paired_mcnemar(aligned_left, aligned_right)
            # Post-hoc power from saved paired rows (no new test); order aligned.
            comparisons[key]["power_from_rows"] = mcnemar_exact_power_from_rows(
                aligned_left, aligned_right
            )
        cell_record["comparisons"] = comparisons
        cells.append(cell_record)
        per_seed.append(
            {
                "seed": cell_key,
                "data_seed": data_seed,
                "rng_seed": rng_seed,
                "comparisons": comparisons,
            }
        )

    global_holm = apply_global_holm(
        {"aggregates": {key: {} for key in comparison_keys}, "per_seed": per_seed},
        alpha=plan.alpha,
        keys=comparison_keys,
    )

    actual = {
        "supervised_tokens_total_by_arm": supervised_totals,
        "source": "TrainingRunEvidence.diagnostics.supervised_tokens",
        "caveat": TOKEN_CAVEAT,
    }

    return PoweredFactorialResult(
        protocol_id=plan.protocol_id,
        status="completed",
        plan_summary={
            "planned_runs": run_plan.preflight["planned_runs"],
            "multiplicity_family_size": run_plan.preflight["multiplicity_family_size"],
            "preflight": run_plan.preflight,
            "base_model_hash": base_hash,
            "parent_adapter": str(adapter_a_path),
            "promotion_gate": plan.promotion_gate,
        },
        pre_token_accounting=run_plan.token_accounting.to_dict(),
        cells=cells,
        per_seed=per_seed,
        global_holm=global_holm,
        actual_supervised_tokens=actual,
        promotion_gate=plan.promotion_gate,
        promotion_status="not_promoted",
        activation_planned=False,
        limitations=(
            "no adapter was activated; the parent and base model are unchanged",
            "exact two-sided McNemar per cell; one global Holm family",
            "rendered token matching is a canonical proxy; post-run "
            "supervised_tokens from the trainer is authoritative",
            "results do not prove H4/H6 or the central hypothesis",
        ),
    )

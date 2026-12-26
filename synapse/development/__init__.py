"""User Development Vector: individual direction of Synapse development."""

from __future__ import annotations

PROTOCOL_VERSION: str = "1.0"

from synapse.development.demonstration import (
    DemonstrationConfig,
    DemonstrationResult,
    build_teaching_session,
    default_evaluator,
    run_trajectory_a,
    training_cases,
)
from synapse.development.curriculum import (
    AdaptiveCurriculumEngine,
    CurriculumPlan,
    LearningObjective,
)
from synapse.development.examination import ExaminationResult, independent_examine
from synapse.development.gaps import CapabilityGap, CapabilityGapDetector
from synapse.development.integration import (
    record_evaluation_outcome,
    record_task_outcome,
    record_training_outcome,
    workspace_id_for,
)
from synapse.development.pipeline import TeachingTrainingPipeline, TeachingTrainingResult
from synapse.development.routing import (
    CapabilityRouter,
    RetentionRoutingReport,
    RouteRule,
    build_retention_report,
)
from synapse.development.retention import (
    RetentionConfig,
    RetentionResult,
    build_divisibility_session,
    divisibility_cases,
    divisibility_prompt,
    run_trajectory_b_and_retention,
)
from synapse.development.replay import (
    ReplayAblationConfig,
    ReplayAblationResult,
    aggregate_multiseed,
    build_comparisons,
    build_replay_session,
    run_replay_ablation,
)
from synapse.development.powered_experiment import (
    ExperimentArm,
    PoweredExperimentPlan,
    preflight_powered_experiment,
    render_preflight_markdown,
    stage1_plan,
    target_plan,
    target_plan_with_frozen_exam,
)
from synapse.development.powered_exam import (
    EXAM_A_N,
    FrozenExamA,
    build_frozen_exam_a,
    exam_a_summary,
    exclusion_expressions,
    freeze_exam_a,
    verify_frozen_exam_a,
)
from synapse.development.powered_runner import (
    COMPARISON_SPECS,
    RunnerBlockedError,
    TokenMatchError,
    TokenMatchPolicy,
    build_factorial_run_plan,
    run_powered_factorial,
)
from synapse.development.models import (
    Capability,
    CapabilityGraph,
    CapabilityStatus,
    GoalHorizon,
    GoalKind,
    GoalStatus,
    UserDevelopmentVector,
    UserGoal,
)
from synapse.development.storage import DevelopmentVectorStore

__all__ = [
    "PROTOCOL_VERSION",
    "AdaptiveCurriculumEngine",
    "DemonstrationConfig",
    "DemonstrationResult",
    "build_teaching_session",
    "default_evaluator",
    "run_trajectory_a",
    "training_cases",
    "CurriculumPlan",
    "LearningObjective",
    "Capability",
    "CapabilityGraph",
    "CapabilityStatus",
    "CapabilityGap",
    "CapabilityGapDetector",
    "DevelopmentVectorStore",
    "ExaminationResult",
    "independent_examine",
    "GoalHorizon",
    "GoalKind",
    "GoalStatus",
    "UserDevelopmentVector",
    "UserGoal",
    "record_evaluation_outcome",
    "record_task_outcome",
    "record_training_outcome",
    "workspace_id_for",
    "TeachingTrainingPipeline",
    "TeachingTrainingResult",
    "CapabilityRouter",
    "RetentionRoutingReport",
    "RouteRule",
    "build_retention_report",
    "RetentionConfig",
    "RetentionResult",
    "build_divisibility_session",
    "divisibility_cases",
    "divisibility_prompt",
    "run_trajectory_b_and_retention",
    "ReplayAblationConfig",
    "ReplayAblationResult",
    "aggregate_multiseed",
    "build_comparisons",
    "build_replay_session",
    "run_replay_ablation",
    "ExperimentArm",
    "PoweredExperimentPlan",
    "preflight_powered_experiment",
    "render_preflight_markdown",
    "stage1_plan",
    "target_plan",
    "target_plan_with_frozen_exam",
    "EXAM_A_N",
    "FrozenExamA",
    "build_frozen_exam_a",
    "exam_a_summary",
    "exclusion_expressions",
    "freeze_exam_a",
    "verify_frozen_exam_a",
    "COMPARISON_SPECS",
    "RunnerBlockedError",
    "TokenMatchError",
    "TokenMatchPolicy",
    "build_factorial_run_plan",
    "run_powered_factorial",
]

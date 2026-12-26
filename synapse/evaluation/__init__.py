"""Evaluation Engine package for Phase 10 (EXPERIMENTAL, stdlib only)."""

from synapse.evaluation.engine import (
    EVALUATION_MODES,
    MODE_CORE_ONLY,
    MODE_CORE_PLUS_TOOLS,
    MODE_FULL_SYSTEM,
    REGISTRY_VERSION,
    EvaluationEngine,
    EvaluationEngineError,
    build_benchmark_registry,
    registry_sha256,
    validate_registry,
)

__all__ = [
    "EVALUATION_MODES",
    "MODE_CORE_ONLY",
    "MODE_CORE_PLUS_TOOLS",
    "MODE_FULL_SYSTEM",
    "REGISTRY_VERSION",
    "EvaluationEngine",
    "EvaluationEngineError",
    "build_benchmark_registry",
    "registry_sha256",
    "validate_registry",
]

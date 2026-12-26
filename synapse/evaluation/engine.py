"""Versioned benchmark registry and mode-separated Evaluation Engine (Phase 10).

EXPERIMENTAL, stdlib only, no new dependencies. This module is *evaluation
infrastructure*: it defines a versioned registry of Phase 10 neural-learning
(P3) and world (P4) benchmarks, and it records/report evaluation results in
three **independent, never merged** modes:

``synapse_core_only``
    Only the own neural core (``theta``) with direct inputs/outputs. No tools,
    no retrieval, no external LLMs, no orchestration. This is the **only** mode
    whose results may be attributed to own-core ability.

``synapse_core_plus_tools``
    Own neural core plus explicitly declared tools. Results describe the
    combined core+tools system, never own-core ability alone.

``synapse_full_system``
    Full Synapse product (orchestrator, agents, memory, tools, and any
    external models actually configured). Results describe the product and are
    never attributed to ``theta``.

Honesty rules enforced here:

* every default benchmark entry is ``status = "N/A"`` with
  ``integration_status = "not_integrated"``, ``official_version = None``,
  ``license = None``, ``dataset_availability = "unverified"`` and
  ``official_verification = "not_performed"`` -- official versions, licenses,
  methodologies and dataset availability have **not** been verified and no
  harness is integrated or stubbed;
* ``EvaluationEngine.record_result`` refuses results for any benchmark that is
  not verified and integrated, so placeholder/fake results cannot be recorded;
* records are stored per mode and ``report()`` returns three separate buckets;
* any attempt to combine modes into one own-core intelligence metric raises
  :class:`EvaluationEngineError`.

Nothing here writes files, calls the network, runs harnesses, trains,
activates/promotes candidates, modifies base weights or bypasses
``InvocationService``.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from typing import Any

PROTOCOL_VERSION = "1.0"
REGISTRY_VERSION = "1.0"

MODE_CORE_ONLY = "synapse_core_only"
MODE_CORE_PLUS_TOOLS = "synapse_core_plus_tools"
MODE_FULL_SYSTEM = "synapse_full_system"
EVALUATION_MODES = (MODE_CORE_ONLY, MODE_CORE_PLUS_TOOLS, MODE_FULL_SYSTEM)

MODE_DEFINITIONS: dict[str, dict[str, Any]] = {
    MODE_CORE_ONLY: {
        "label": "Synapse Core Only",
        "attributed_to_own_core": True,
        "definition": (
            "Only the own neural core (theta) with direct inputs/outputs; no tools, "
            "no retrieval, no external LLMs, no orchestration."
        ),
    },
    MODE_CORE_PLUS_TOOLS: {
        "label": "Synapse Core + Tools",
        "attributed_to_own_core": False,
        "definition": (
            "Own neural core plus explicitly declared tools (retrieval, calculator, "
            "code execution, memory, browser, etc.). Results describe the combined "
            "core+tools system, not own-core ability alone."
        ),
    },
    MODE_FULL_SYSTEM: {
        "label": "Synapse Full System",
        "attributed_to_own_core": False,
        "definition": (
            "Full Synapse product: orchestrator, agents, memory, tools and any external "
            "models actually configured. Results describe the product and are never "
            "attributed to the own core."
        ),
    },
}

STATUS_NA = "N/A"
STATUS_READY = "ready"
ALLOWED_STATUSES = (STATUS_NA, STATUS_READY)
ALLOWED_INTEGRATION_STATUSES = ("not_integrated", "integrated")
ALLOWED_VERIFICATION_STATUSES = ("not_performed", "verified", "unsupported")
ALLOWED_DATASET_AVAILABILITY = ("unverified", "available", "unavailable")
RESULT_STATUSES = ("completed",)

MEASUREMENT_FIELDS = (
    "convergence_steps",
    "perplexity",
    "accuracy",
    "generalization_gap",
    "throughput_tokens_per_second",
    "peak_memory_bytes",
    "compute_flops_measured",
)

HONEST_LIMITS = (
    "Registry entries are N/A until official version, license, methodology and "
    "dataset availability are verified before integration. No official harness is "
    "integrated and no stub or external model imitating the own core exists. "
    "Results in separate modes are never merged into one own-core intelligence "
    "metric; only synapse_core_only is attributable to the own core."
)


class EvaluationEngineError(ValueError):
    """Raised for invalid registry entries, modes, results or forbidden merges."""


def _benchmark(
    benchmark_id: str,
    name: str,
    suite: str,
    category: str,
    description: str,
    primary_metrics: tuple[str, ...],
) -> dict[str, Any]:
    return {
        "benchmark_id": benchmark_id,
        "name": name,
        "suite": suite,
        "category": category,
        "description": description,
        "entry_version": "1.0",
        "primary_metrics": list(primary_metrics),
        "eligible_modes": list(EVALUATION_MODES),
        "official_source": None,
        "official_version": None,
        "license": None,
        "dataset_availability": "unverified",
        "methodology_verified": False,
        "integration_status": "not_integrated",
        "official_verification": "not_performed",
        "status": STATUS_NA,
        "notes": (
            "Official version/license/methodology/dataset availability not verified; "
            "no official harness integrated and no stub."
        ),
    }


_NEURAL_LEARNING_BENCHMARKS = (
    _benchmark(
        "copy",
        "Copy",
        "neural_learning",
        "sequence_transduction",
        "Copy an input sequence to the output.",
        ("accuracy", "convergence_steps"),
    ),
    _benchmark(
        "reverse",
        "Reverse",
        "neural_learning",
        "sequence_transduction",
        "Emit the input sequence in reverse order.",
        ("accuracy", "convergence_steps"),
    ),
    _benchmark(
        "selective_copy",
        "Selective Copy",
        "neural_learning",
        "sequence_transduction",
        "Copy only marked tokens from a sequence.",
        ("accuracy", "convergence_steps"),
    ),
    _benchmark(
        "associative_recall",
        "Associative Recall",
        "neural_learning",
        "associative_memory",
        "Recall values associated with keys presented in context.",
        ("accuracy", "generalization_gap"),
    ),
    _benchmark(
        "mqar",
        "MQAR",
        "neural_learning",
        "associative_memory",
        "Multi-Query Associative Recall over key-value pairs.",
        ("accuracy", "generalization_gap"),
    ),
    _benchmark(
        "induction_tasks",
        "Induction Tasks",
        "neural_learning",
        "in_context_learning",
        "Predict the token following a previously seen bigram/pattern.",
        ("accuracy", "convergence_steps"),
    ),
    _benchmark(
        "dyck",
        "Dyck",
        "neural_learning",
        "formal_language",
        "Recognize or complete balanced bracket sequences.",
        ("accuracy", "generalization_gap"),
    ),
    _benchmark(
        "parity",
        "Parity",
        "neural_learning",
        "algorithmic",
        "Compute bit parity over an input sequence.",
        ("accuracy", "generalization_gap"),
    ),
    _benchmark(
        "modular_arithmetic",
        "Modular Arithmetic",
        "neural_learning",
        "algorithmic",
        "Evaluate modular arithmetic expressions.",
        ("accuracy", "generalization_gap"),
    ),
    _benchmark(
        "tinystories",
        "TinyStories",
        "neural_learning",
        "language_modeling",
        "Small-vocabulary synthetic story language modeling.",
        ("perplexity", "throughput_tokens_per_second"),
    ),
    _benchmark(
        "babylm",
        "BabyLM",
        "neural_learning",
        "language_modeling",
        "Developmentally plausible small-scale language modeling.",
        ("perplexity", "accuracy"),
    ),
    _benchmark(
        "wikitext",
        "WikiText",
        "neural_learning",
        "language_modeling",
        "WikiText language-modeling corpus evaluation.",
        ("perplexity", "throughput_tokens_per_second"),
    ),
    _benchmark(
        "blimp",
        "BLiMP",
        "neural_learning",
        "linguistic_knowledge",
        "Minimal-pair grammatical acceptability judgments.",
        ("accuracy",),
    ),
)

_WORLD_BENCHMARKS = (
    _benchmark(
        "arc_agi",
        "ARC-AGI",
        "world",
        "abstract_reasoning",
        "Abstraction and Reasoning Corpus grid induction tasks.",
        ("accuracy",),
    ),
    _benchmark(
        "swe_bench",
        "SWE-bench",
        "world",
        "software_engineering",
        "Resolve real repository issues with executable tests.",
        ("accuracy",),
    ),
    _benchmark(
        "terminal_bench",
        "Terminal-Bench",
        "world",
        "terminal_agents",
        "Complete tasks in a terminal/shell environment.",
        ("accuracy",),
    ),
    _benchmark(
        "livecodebench",
        "LiveCodeBench",
        "world",
        "coding",
        "Contamination-free competitive programming evaluation.",
        ("accuracy",),
    ),
    _benchmark(
        "livebench",
        "LiveBench",
        "world",
        "general_capability",
        "Contamination-resistant general capability benchmark suite.",
        ("accuracy",),
    ),
    _benchmark(
        "metr_time_horizons",
        "METR Time Horizons",
        "world",
        "agentic_capability",
        "Task-completion time-horizon evaluation.",
        ("accuracy",),
    ),
    _benchmark(
        "hle",
        "HLE",
        "world",
        "expert_reasoning",
        "Humanity's Last Exam expert-level questions.",
        ("accuracy",),
    ),
    _benchmark(
        "frontiermath",
        "FrontierMath",
        "world",
        "mathematics",
        "Advanced research-level mathematics problems.",
        ("accuracy",),
    ),
    _benchmark(
        "gpqa_diamond",
        "GPQA Diamond",
        "world",
        "science_qa",
        "Graduate-level science questions (Diamond subset).",
        ("accuracy",),
    ),
    _benchmark(
        "mmlu_pro",
        "MMLU-Pro",
        "world",
        "knowledge",
        "Broad multi-subject knowledge and reasoning questions.",
        ("accuracy",),
    ),
    _benchmark(
        "gaia",
        "GAIA",
        "world",
        "agentic_tasks",
        "Real-world assistant questions requiring tool use.",
        ("accuracy",),
    ),
    _benchmark(
        "bfcl",
        "BFCL",
        "world",
        "function_calling",
        "Berkeley Function Calling Leaderboard tool-use evaluation.",
        ("accuracy",),
    ),
    _benchmark(
        "longmemeval",
        "LongMemEval",
        "world",
        "long_term_memory",
        "Long-term conversational memory question answering.",
        ("accuracy",),
    ),
    _benchmark(
        "memoryagentbench",
        "MemoryAgentBench",
        "world",
        "agent_memory",
        "Memory capabilities of agent systems.",
        ("accuracy",),
    ),
    _benchmark(
        "webarena",
        "WebArena",
        "world",
        "web_agents",
        "Task completion in realistic web environments.",
        ("accuracy",),
    ),
    _benchmark(
        "mmmu_pro",
        "MMMU-Pro",
        "world",
        "multimodal",
        "Multidisciplinary multimodal understanding and reasoning.",
        ("accuracy",),
    ),
    _benchmark(
        "mlperf",
        "MLPerf",
        "world",
        "systems_training_inference",
        "ML systems training/inference performance benchmarks.",
        ("throughput_tokens_per_second", "peak_memory_bytes", "compute_flops_measured"),
    ),
)


def build_benchmark_registry() -> dict[str, Any]:
    """Return a fresh JSON-safe copy of the versioned Phase 10 registry.

    All entries are honestly ``N/A`` / ``not_integrated`` / ``unverified``.
    No official version, license, dataset availability or methodology is
    claimed without verification, and no harness is stubbed.
    """
    return {
        "protocol_version": PROTOCOL_VERSION,
        "registry_version": REGISTRY_VERSION,
        "registry_kind": "phase10_evaluation_benchmarks",
        "status_legend": {
            STATUS_NA: "official version/license/methodology/dataset availability not verified",
            STATUS_READY: "verified, integrated and eligible to record results",
        },
        "mode_definitions": {mode: dict(MODE_DEFINITIONS[mode]) for mode in EVALUATION_MODES},
        "measurement_fields": list(MEASUREMENT_FIELDS),
        "honest_limits": HONEST_LIMITS,
        "benchmark_count": len(_NEURAL_LEARNING_BENCHMARKS) + len(_WORLD_BENCHMARKS),
        "benchmarks": [
            {
                **entry,
                "primary_metrics": list(entry["primary_metrics"]),
                "eligible_modes": list(entry["eligible_modes"]),
            }
            for entry in (*_NEURAL_LEARNING_BENCHMARKS, *_WORLD_BENCHMARKS)
        ],
    }


def registry_sha256(registry: Mapping[str, Any]) -> str:
    """Stable SHA-256 of the canonical JSON form of a registry."""
    canonical = json.dumps(registry, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _require_benchmark_entry(entry: Any, index: int) -> None:
    if not isinstance(entry, Mapping):
        raise EvaluationEngineError(f"benchmarks[{index}] must be an object")
    benchmark_id = entry.get("benchmark_id")
    if not isinstance(benchmark_id, str) or not benchmark_id:
        raise EvaluationEngineError(f"benchmarks[{index}].benchmark_id is required")
    for field in ("name", "suite", "status", "integration_status", "official_verification"):
        value = entry.get(field)
        if not isinstance(value, str) or not value:
            raise EvaluationEngineError(f"benchmarks[{index}].{field} must be a non-empty string")
    if entry["suite"] not in ("neural_learning", "world"):
        raise EvaluationEngineError(
            f"benchmarks[{index}].suite must be 'neural_learning' or 'world'"
        )
    status = entry["status"]
    if status not in ALLOWED_STATUSES:
        raise EvaluationEngineError(f"benchmarks[{index}].status must be one of {ALLOWED_STATUSES}")
    if entry["integration_status"] not in ALLOWED_INTEGRATION_STATUSES:
        raise EvaluationEngineError(f"benchmarks[{index}].integration_status is invalid")
    if entry["official_verification"] not in ALLOWED_VERIFICATION_STATUSES:
        raise EvaluationEngineError(f"benchmarks[{index}].official_verification is invalid")
    availability = entry.get("dataset_availability")
    if availability not in ALLOWED_DATASET_AVAILABILITY:
        raise EvaluationEngineError(f"benchmarks[{index}].dataset_availability is invalid")
    modes = entry.get("eligible_modes")
    if (
        not isinstance(modes, (list, tuple))
        or not modes
        or any(mode not in EVALUATION_MODES for mode in modes)
    ):
        raise EvaluationEngineError(
            f"benchmarks[{index}].eligible_modes must list valid evaluation modes"
        )
    metrics = entry.get("primary_metrics")
    if (
        not isinstance(metrics, (list, tuple))
        or not metrics
        or any(not isinstance(metric, str) or not metric for metric in metrics)
    ):
        raise EvaluationEngineError(
            f"benchmarks[{index}].primary_metrics must be a non-empty string list"
        )
    verified_fields = (
        isinstance(entry.get("official_version"), str) and bool(entry["official_version"]),
        isinstance(entry.get("license"), str) and bool(entry["license"]),
        entry.get("methodology_verified") is True,
        availability == "available",
    )
    if status == STATUS_READY:
        if entry["integration_status"] != "integrated":
            raise EvaluationEngineError(f"benchmarks[{index}] cannot be ready without integration")
        if not all(verified_fields):
            raise EvaluationEngineError(
                f"benchmarks[{index}] ready requires official_version, license, "
                "verified methodology and available dataset"
            )
        if entry["official_verification"] != "verified":
            raise EvaluationEngineError(
                f"benchmarks[{index}] ready requires official_verification='verified'"
            )
    elif entry["integration_status"] == "integrated":
        if not all(verified_fields):
            raise EvaluationEngineError(
                f"benchmarks[{index}] integrated requires verified version, license, "
                "methodology and available dataset"
            )
    else:
        if entry["official_verification"] == "verified" and not all(verified_fields):
            raise EvaluationEngineError(
                f"benchmarks[{index}] verified status requires verified version, "
                "license, methodology and available dataset"
            )
        if entry["official_verification"] == "not_performed" and any(verified_fields):
            raise EvaluationEngineError(
                f"benchmarks[{index}] claims verified metadata while verification "
                "was not performed"
            )


def validate_registry(registry: Any) -> dict[str, Any]:
    """Validate a registry and return it unchanged when structurally honest."""
    if not isinstance(registry, Mapping):
        raise EvaluationEngineError("registry must be a mapping")
    for field in ("protocol_version", "registry_version"):
        value = registry.get(field)
        if not isinstance(value, str) or not value:
            raise EvaluationEngineError(f"registry.{field} must be a non-empty string")
    benchmarks = registry.get("benchmarks")
    if not isinstance(benchmarks, list) or not benchmarks:
        raise EvaluationEngineError("registry.benchmarks must be a non-empty list")
    seen: set[str] = set()
    for index, entry in enumerate(benchmarks):
        _require_benchmark_entry(entry, index)
        benchmark_id = entry["benchmark_id"]
        if benchmark_id in seen:
            raise EvaluationEngineError(f"duplicate benchmark_id: {benchmark_id}")
        seen.add(benchmark_id)
    count = registry.get("benchmark_count")
    if count is not None and count != len(benchmarks):
        raise EvaluationEngineError("benchmark_count does not match benchmarks")
    return dict(registry)


def _json_safe(value: Any, name: str) -> Any:
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise EvaluationEngineError(f"{name} must be JSON-safe with finite values") from exc
    return value


def _finite_metric(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvaluationEngineError(f"metric {name!r} must be a finite number")
    number = float(value)
    if not math.isfinite(number):
        raise EvaluationEngineError(f"metric {name!r} must be finite")
    return number


class EvaluationEngine:
    """Mode-separated evaluation result registry; no benchmark harness is run."""

    def __init__(self, registry: Mapping[str, Any] | None = None) -> None:
        self._registry = validate_registry(
            build_benchmark_registry() if registry is None else registry
        )
        self._registry_sha256 = registry_sha256(self._registry)
        self._benchmarks = {entry["benchmark_id"]: entry for entry in self._registry["benchmarks"]}
        self._results: dict[str, list[dict[str, Any]]] = {mode: [] for mode in EVALUATION_MODES}

    @property
    def registry(self) -> dict[str, Any]:
        return dict(self._registry)

    @property
    def registry_version(self) -> str:
        return str(self._registry["registry_version"])

    @property
    def registry_sha256(self) -> str:
        return self._registry_sha256

    def benchmark(self, benchmark_id: str) -> dict[str, Any]:
        entry = self._benchmarks.get(benchmark_id)
        if entry is None:
            raise EvaluationEngineError(f"unknown benchmark_id: {benchmark_id}")
        return dict(entry)

    @staticmethod
    def _validate_mode(mode: Any) -> str:
        if not isinstance(mode, str) or mode not in EVALUATION_MODES:
            raise EvaluationEngineError(
                "mode must be exactly one of "
                f"{EVALUATION_MODES}; merged/combined modes are forbidden"
            )
        return mode

    def record_result(
        self,
        *,
        benchmark_id: str,
        mode: str,
        metrics: Mapping[str, Any],
        sample_size: int | None = None,
        provenance: Mapping[str, Any] | None = None,
        notes: str | None = None,
    ) -> dict[str, Any]:
        """Record a result in exactly one mode for a verified integrated benchmark.

        Default registry entries are all ``N/A``/``not_integrated`` so this
        method rejects them: integration and official verification must happen
        before any result can be recorded. No placeholder results are possible.
        """
        mode = self._validate_mode(mode)
        benchmark = self._benchmarks.get(benchmark_id)
        if benchmark is None:
            raise EvaluationEngineError(f"unknown benchmark_id: {benchmark_id}")
        if mode not in benchmark["eligible_modes"]:
            raise EvaluationEngineError(
                f"mode {mode!r} is not eligible for benchmark {benchmark_id!r}"
            )
        if (
            benchmark["status"] != STATUS_READY
            or benchmark["integration_status"] != "integrated"
            or benchmark["official_verification"] != "verified"
        ):
            raise EvaluationEngineError(
                f"benchmark {benchmark_id!r} is {benchmark['status']!r}/"
                f"{benchmark['integration_status']!r}; official verification and "
                "integration are required before recording results (no stubs)"
            )
        if not isinstance(metrics, Mapping) or not metrics:
            raise EvaluationEngineError("metrics must be a non-empty mapping")
        normalized_metrics: dict[str, float] = {}
        for key, value in metrics.items():
            if not isinstance(key, str) or not key:
                raise EvaluationEngineError("metric names must be non-empty strings")
            normalized_metrics[key] = _finite_metric(value, key)
        if sample_size is not None:
            if isinstance(sample_size, bool) or not isinstance(sample_size, int) or sample_size < 1:
                raise EvaluationEngineError("sample_size must be a positive integer")
        if provenance is not None:
            if not isinstance(provenance, Mapping):
                raise EvaluationEngineError("provenance must be a mapping")
            _json_safe(dict(provenance), "provenance")
        if notes is not None and not isinstance(notes, str):
            raise EvaluationEngineError("notes must be a string")
        record = {
            "benchmark_id": benchmark_id,
            "benchmark_name": benchmark["name"],
            "suite": benchmark["suite"],
            "mode": mode,
            "attributed_to_own_core": mode == MODE_CORE_ONLY,
            "status": "completed",
            "metrics": normalized_metrics,
            "sample_size": sample_size,
            "provenance": dict(provenance) if provenance is not None else {},
            "notes": notes or "",
            "registry_version": self.registry_version,
            "registry_sha256": self._registry_sha256,
        }
        self._results[mode].append(record)
        return dict(record)

    def mode_summary(self, mode: str) -> dict[str, Any]:
        """Within-mode descriptive summary; never a cross-mode intelligence metric."""
        mode = self._validate_mode(mode)
        results = self._results[mode]
        per_benchmark: dict[str, dict[str, Any]] = {}
        for record in results:
            bucket = per_benchmark.setdefault(
                record["benchmark_id"], {"result_count": 0, "metrics": {}}
            )
            bucket["result_count"] += 1
            for key, value in record["metrics"].items():
                bucket["metrics"].setdefault(key, []).append(float(value))
        summaries: dict[str, Any] = {}
        for benchmark_id, bucket in sorted(per_benchmark.items()):
            summaries[benchmark_id] = {
                "result_count": bucket["result_count"],
                "mean_metrics": {
                    key: sum(values) / len(values)
                    for key, values in sorted(bucket["metrics"].items())
                },
            }
        return {
            "protocol_version": PROTOCOL_VERSION,
            "registry_version": self.registry_version,
            "mode": mode,
            "mode_definition": dict(MODE_DEFINITIONS[mode]),
            "attributed_to_own_core": mode == MODE_CORE_ONLY,
            "result_count": len(results),
            "benchmarks": summaries,
            "note": (
                "Within-mode descriptive summary only; not a single own-core "
                "intelligence metric and not comparable/mergeable across modes."
            ),
        }

    def report(self) -> dict[str, Any]:
        """Return separate per-mode reports with explicit non-merge metadata."""
        return {
            "protocol_version": PROTOCOL_VERSION,
            "registry_version": self.registry_version,
            "registry_sha256": self._registry_sha256,
            "registry_benchmark_count": len(self._benchmarks),
            "integrated_benchmark_count": sum(
                1 for entry in self._benchmarks.values() if entry["status"] == STATUS_READY
            ),
            "modes_are_independent": True,
            "cross_mode_aggregation": "forbidden",
            "merged_own_core_intelligence_metric": "not_defined_by_design",
            "modes": {
                mode: {
                    "label": MODE_DEFINITIONS[mode]["label"],
                    "definition": MODE_DEFINITIONS[mode]["definition"],
                    "attributed_to_own_core": mode == MODE_CORE_ONLY,
                    "result_count": len(self._results[mode]),
                    "results": [dict(record) for record in self._results[mode]],
                }
                for mode in EVALUATION_MODES
            },
            "honest_limits": HONEST_LIMITS,
        }

    def merge_modes_into_own_core_metric(self, *args: Any, **kwargs: Any) -> None:
        """Always raise: merging modes into one own-core metric is forbidden."""
        raise EvaluationEngineError(
            "merging core-only, core+tools and full-system results into one "
            "own-core intelligence metric is forbidden"
        )


def forbid_mode_merge(*args: Any, **kwargs: Any) -> None:
    """Module-level guard; always raises."""
    raise EvaluationEngineError(
        "merging evaluation modes into one own-core intelligence metric is forbidden"
    )

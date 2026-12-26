"""Read-only Evolution Engine diagnostics for the experimental own neural core.

The owner's research-only objective (``docs/architecture/universal-compute-platform.md`` §4)
is::

    J(a, theta) = L_task + lambda1*C_compute + lambda2*C_memory
                  + lambda3*L_regression + lambda4*C_latency

This module implements **neither** an architecture optimizer **nor** an automatic
choice of ``a``: it only scores the immutable, owner-approved candidate manifests
already recorded by :mod:`synapse.neural_core.registry`. Every term is derived
deterministically from manifest metadata; ``C_compute`` is not measured FLOPs,
``C_latency`` is not measured latency and ``L_regression`` is a heuristic, not a
behavioral-regression proof. The score is a bounded diagnostic over heterogeneous
units, NOT a proven architecture-optimality theorem; no global optimum, RL/AGI or
intelligence claim is made.

Nothing here writes files, opens the network, trains, generates candidates,
approves, accepts, activates or promotes anything, or mutates the registry or its
manifests. Stdlib only (no torch, no new dependencies). EXPERIMENTAL.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

PROTOCOL_VERSION = "1.0"

# Reference scales for monotone log-normalization of manifest-derived proxies.
_COMPUTE_REFERENCE = 1e9
_MEMORY_REFERENCE = 1e9
_LATENCY_MS_REFERENCE = 1e6
_REGRESSION_DELTA_CAP = 0.25

# Architectural flags of CoreConfig that can be exercised by a candidate.
_ARCHITECTURE_FLAGS = (
    "rope",
    "kv_heads",
    "kv_latent_dim",
    "mtp_steps",
    "qk_clip_tau",
    "moe_shared_expert",
    "moe_z_loss_weight",
)

_NORMALIZATION_NOTE = (
    "Units are heterogeneous: L_task is a validation loss while the four cost terms are "
    "dimensionless [0, 1] proxies derived from manifest metadata only. "
    "C_compute = log-normalized steps*parameter_count (not measured FLOPs); "
    "C_memory = checkpoint_bytes/checkpoint_fp32_tensor_bytes ratio or log-normalized "
    "parameter_count; L_regression = heuristic from validation_loss_improved plus a bounded "
    "relative_l2_delta penalty (not behavioral-regression proof); "
    "C_latency = duration_ms or mean-step-count proxy (not measured latency). "
    "Unavailable proxies default to 0.0, meaning unmeasured, NOT measured zero cost. "
    "Each cost term is clipped to [0, 1], so the score is a bounded diagnostic for a finite "
    "task loss, NOT a proven architecture-optimality theorem; no global optimum is claimed."
)


def _mapping(value: Any) -> dict:
    """Return a dict for manifest sub-objects, else an empty dict."""
    return value if isinstance(value, dict) else {}


def _finite_float(value: Any) -> float | None:
    """Return a finite float for JSON numbers, else None (no bools, no coercion)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _nonnegative_float(value: Any) -> float | None:
    """Return a finite non-negative float, else None for unusable metadata."""
    number = _finite_float(value)
    return number if number is not None and number >= 0.0 else None


def _int_or_none(value: Any) -> int | None:
    """Return a non-negative int for finite numeric metadata, else None."""
    number = _nonnegative_float(value)
    return int(number) if number is not None else None


def _str_or_none(value: Any) -> str | None:
    """Return a string identifier, else None."""
    return value if isinstance(value, str) and value else None


def _log_normalized(value: float, reference: float) -> float:
    """Monotone log1p normalization clipped to [0, 1]."""
    return min(1.0, max(0.0, math.log1p(value) / math.log1p(reference)))


def _truthy_scalar(value: Any) -> bool:
    """True only for truthy JSON scalars (flags are scalar CoreConfig fields)."""
    return isinstance(value, (bool, int, float, str)) and bool(value)


def _architecture_flags(manifest: dict) -> dict[str, Any]:
    """Subset of known architecture flags that are truthy, with their values."""
    architecture = _mapping(manifest.get("architecture"))
    return {
        name: architecture[name]
        for name in _ARCHITECTURE_FLAGS
        if _truthy_scalar(architecture.get(name))
    }


def _compute_cost(manifest: dict) -> float:
    """Normalized steps*parameter_count proxy; 0.0 when metadata is unusable."""
    steps = _nonnegative_float(manifest.get("steps"))
    parameters = _nonnegative_float(manifest.get("parameter_count"))
    if steps is None or parameters is None:
        return 0.0
    return _log_normalized(steps * parameters, _COMPUTE_REFERENCE)


def _memory_cost(manifest: dict) -> float:
    """Checkpoint/fp32 byte ratio clipped to [0, 1], else a parameter-count proxy."""
    checkpoint = _nonnegative_float(manifest.get("checkpoint_bytes"))
    fp32 = _nonnegative_float(manifest.get("checkpoint_fp32_tensor_bytes"))
    if checkpoint is not None and fp32 is not None and fp32 > 0.0:
        return min(1.0, max(0.0, checkpoint / max(1.0, fp32)))
    parameters = _nonnegative_float(manifest.get("parameter_count"))
    if parameters is None:
        return 0.0
    return _log_normalized(parameters, _MEMORY_REFERENCE)


def _regression_cost(manifest: dict) -> float:
    """Heuristic regression cost, not proof of behavioral regression.

    0.0 when ``validation_loss_improved`` is exactly True, else 1.0, plus a
    bounded penalty from ``weight_update.relative_l2_delta``; clipped to [0, 1].
    """
    base = 0.0 if manifest.get("validation_loss_improved") is True else 1.0
    delta = _finite_float(_mapping(manifest.get("weight_update")).get("relative_l2_delta"))
    penalty = min(_REGRESSION_DELTA_CAP, delta) if delta is not None and delta > 0.0 else 0.0
    return min(1.0, base + penalty)


def _latency_cost(manifest: dict) -> float:
    """Duration or step-count latency proxy; explicitly not measured latency."""
    durations: list[float] = []
    top_duration = _nonnegative_float(manifest.get("duration_ms"))
    if top_duration is not None:
        durations.append(top_duration)
    history = manifest.get("step_history")
    step_values: list[float] = []
    if isinstance(history, list):
        for row in history:
            if not isinstance(row, dict):
                continue
            duration = _nonnegative_float(row.get("duration_ms"))
            if duration is not None:
                durations.append(duration)
            step = _nonnegative_float(row.get("step"))
            if step is not None:
                step_values.append(step)
    if durations:
        return _log_normalized(sum(durations) / len(durations), _LATENCY_MS_REFERENCE)
    if step_values:
        mean_step = sum(step_values) / len(step_values)
        return min(1.0, max(0.0, mean_step / max(1.0, mean_step + 1.0)))
    steps = _nonnegative_float(manifest.get("steps"))
    if steps is None:
        return 0.0
    return min(1.0, max(0.0, steps / max(1.0, steps + 1.0)))


def _evidence(manifest: dict) -> dict:
    """Compact, JSON-safe provenance for a candidate's objective report."""
    return {
        "parameter_count": _int_or_none(manifest.get("parameter_count")),
        "steps": _int_or_none(manifest.get("steps")),
        "checkpoint_bytes": _int_or_none(manifest.get("checkpoint_bytes")),
        "validation_loss_improved": manifest.get("validation_loss_improved") is True,
        "architecture_flags": _architecture_flags(manifest),
        "activated": manifest.get("activated") is True,
        "promoted": manifest.get("promoted") is True,
        "base_version": _str_or_none(manifest.get("base_version")),
    }


@dataclass(frozen=True)
class EvolutionWeights:
    """lambda1..lambda4 for the research-only J(a, theta) diagnostic.

    Weights must be finite non-negative numbers; they are caller-supplied
    preferences, not learned or tuned values. There is no architecture search,
    no holdout tuning and no claim of optimal weights.
    """

    compute: float = 1.0
    memory: float = 1.0
    regression: float = 1.0
    latency: float = 1.0

    def __post_init__(self) -> None:
        for name in ("compute", "memory", "regression", "latency"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be a finite non-negative number")
            number = float(value)
            if not math.isfinite(number) or number < 0.0:
                raise ValueError(f"{name} must be a finite non-negative number")

    def to_dict(self) -> dict[str, float]:
        """Return the four weights as plain JSON-safe floats."""
        return {
            name: float(getattr(self, name))
            for name in ("compute", "memory", "regression", "latency")
        }


def _weights_or_default(weights: EvolutionWeights | None) -> EvolutionWeights:
    if weights is None:
        return EvolutionWeights()
    if not isinstance(weights, EvolutionWeights):
        raise ValueError("weights must be an EvolutionWeights instance or None")
    return weights


def evolution_objective(manifest: dict, *, weights: EvolutionWeights | None = None) -> dict:
    """Score one candidate manifest with the research-only objective.

    ``J = L_task + lambda1*C_compute + lambda2*C_memory + lambda3*L_regression
    + lambda4*C_latency`` where ``L_task`` is ``validation_after.loss`` and the
    four costs are deterministic, manifest-only proxies (see ``normalization``).

    Returns ``status="computed"`` with a finite JSON float ``score``, or the
    honest ``status="insufficient_data"`` with ``score=None`` and a ``reason``
    when ``validation_after.loss`` is missing/non-finite or the score overflows.
    This is a read-only diagnostic: no candidate generation, training,
    regression/safety experiment, acceptance, activation or promotion occurs.
    """
    if not isinstance(manifest, dict):
        raise ValueError("manifest must be a dict")
    active = _weights_or_default(weights)
    weight_dict = active.to_dict()
    base: dict[str, Any] = {
        "version_id": _str_or_none(manifest.get("version_id")),
        "score": None,
        "terms": {
            "task_loss": None,
            "compute_cost": None,
            "memory_cost": None,
            "regression_cost": None,
            "latency_cost": None,
        },
        "weights": weight_dict,
        "normalization": _NORMALIZATION_NOTE,
        "status": "insufficient_data",
        "evidence": _evidence(manifest),
        "protocol_version": PROTOCOL_VERSION,
    }
    task_loss = _finite_float(_mapping(manifest.get("validation_after")).get("loss"))
    if task_loss is None:
        return {**base, "reason": "validation_after.loss is missing or non-finite"}
    terms = {
        "task_loss": task_loss,
        "compute_cost": _compute_cost(manifest),
        "memory_cost": _memory_cost(manifest),
        "regression_cost": _regression_cost(manifest),
        "latency_cost": _latency_cost(manifest),
    }
    score = (
        terms["task_loss"]
        + weight_dict["compute"] * terms["compute_cost"]
        + weight_dict["memory"] * terms["memory_cost"]
        + weight_dict["regression"] * terms["regression_cost"]
        + weight_dict["latency"] * terms["latency_cost"]
    )
    if not math.isfinite(score):
        return {
            **base,
            "terms": terms,
            "reason": "objective score is non-finite for the supplied weights",
        }
    return {**base, "status": "computed", "terms": terms, "score": float(score)}


def compare_candidates(
    registry, *, weights: EvolutionWeights | None = None, limit: int = 50
) -> dict:
    """Rank recorded candidates by ascending J (lower is better, diagnostic only).

    Iterates ``registry.list_versions()`` (at most ``limit`` entries), loads each
    manifest with ``registry.get_manifest(version_id)``, and collects honest
    ``skipped`` entries for unavailable or insufficient-data manifests. Sorting is
    by ``(score, version_id)`` for determinism. The registry is only read: no
    writes, no acceptance, activation or promotion, no architecture mutation.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("limit must be a positive integer")
    active = _weights_or_default(weights)
    candidates: list[dict] = []
    skipped: list[dict] = []
    for entry in registry.list_versions()[:limit]:
        version_id = _str_or_none(entry.get("version_id")) if isinstance(entry, dict) else None
        if version_id is None:
            skipped.append({"version_id": None, "reason": "missing version_id in registry index"})
            continue
        manifest = registry.get_manifest(version_id)
        if not isinstance(manifest, dict):
            skipped.append({"version_id": version_id, "reason": "manifest unavailable"})
            continue
        report = evolution_objective(manifest, weights=active)
        if report["status"] != "computed" or report["score"] is None:
            skipped.append(
                {
                    "version_id": version_id,
                    "reason": report.get("reason") or "insufficient_data",
                }
            )
            continue
        candidates.append(report)
    candidates.sort(key=lambda item: (float(item["score"]), str(item["version_id"] or "")))
    return {
        "candidates": candidates,
        "skipped": skipped,
        "count": len(candidates),
        "best_version_id": candidates[0]["version_id"] if candidates else None,
        "weights": active.to_dict(),
        "note": "read-only diagnostic ranking; no acceptance, activation or promotion",
        "protocol_version": PROTOCOL_VERSION,
    }


def architecture_search_report(registry) -> dict:
    """Summarize which architecture flags existing candidates have exercised.

    Reports per-flag counts over truthy ``architecture`` flags, distinct
    ``optimizer`` names (manifest ``optimizer`` is a dict with ``name``), and
    distinct ``mtp_steps`` values, both at top level and in the nested
    ``architecture`` summary. This is a read-only census of immutable,
    owner-approved candidates: architecture search, controlled experiments,
    acceptance and activation are explicitly not implemented here.
    """
    versions = registry.list_versions()
    flag_counts = {name: 0 for name in _ARCHITECTURE_FLAGS}
    optimizer_names: set[str] = set()
    mtp_steps_values: set[int] = set()
    manifests_read = 0
    for entry in versions:
        version_id = _str_or_none(entry.get("version_id")) if isinstance(entry, dict) else None
        if version_id is None:
            continue
        manifest = registry.get_manifest(version_id)
        if not isinstance(manifest, dict):
            continue
        manifests_read += 1
        architecture = _mapping(manifest.get("architecture"))
        for name in _ARCHITECTURE_FLAGS:
            if _truthy_scalar(architecture.get(name)):
                flag_counts[name] += 1
        optimizer = manifest.get("optimizer")
        name = optimizer.get("name") if isinstance(optimizer, dict) else optimizer
        if isinstance(name, str) and name:
            optimizer_names.add(name)
        mtp_steps = _int_or_none(architecture.get("mtp_steps", manifest.get("mtp_steps")))
        if mtp_steps is not None:
            mtp_steps_values.add(mtp_steps)
    flags_exercised = [name for name in _ARCHITECTURE_FLAGS if flag_counts[name] > 0]
    optimizer_list = sorted(optimizer_names)
    mtp_steps_list = sorted(mtp_steps_values)
    return {
        "protocol_version": PROTOCOL_VERSION,
        "versions_count": len(versions),
        "manifests_read": manifests_read,
        "flag_counts": flag_counts,
        "flags_exercised": flags_exercised,
        "optimizer_names": optimizer_list,
        "mtp_steps_values": mtp_steps_list,
        "architecture": {
            "flags_considered": list(_ARCHITECTURE_FLAGS),
            "flag_counts": dict(flag_counts),
            "flags_exercised": list(flags_exercised),
            "optimizer_names": list(optimizer_list),
            "mtp_steps_values": list(mtp_steps_list),
        },
        "architecture_search": "not implemented",
        "experiments": "candidate-only",
        "acceptance": "owner approved outside this module",
        "activation": False,
        "note": (
            "read-only census of existing immutable candidates; no search, training, "
            "approval, activation or promotion"
        ),
    }


__all__ = [
    "PROTOCOL_VERSION",
    "EvolutionWeights",
    "architecture_search_report",
    "compare_candidates",
    "evolution_objective",
]

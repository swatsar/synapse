"""Durable long-horizon coding/computer task coordinator (experimental).

This package keeps a plan of steps, their gated action descriptors, evidence,
budgets, retries, checkpoints and resume state for long-running coding and
computer-use tasks. It never executes tools or approves actions itself: every
step must be executed through the existing InvocationService manifests
(`computer/*`, `browser/*`, `code/*`) and its result recorded afterwards.
"""

from __future__ import annotations

from synapse.horizon.models import (
    HorizonConflict,
    HorizonError,
    HorizonNotFound,
    HorizonScope,
    HorizonSession,
    HorizonStep,
    PROTOCOL_VERSION,
    SessionStatus,
    StepStatus,
)
from synapse.horizon.planner import (
    action_catalog,
    normalize_step,
    suggest_steps,
)

__all__ = [
    "HorizonConflict",
    "HorizonError",
    "HorizonNotFound",
    "HorizonScope",
    "HorizonSession",
    "HorizonStep",
    "PROTOCOL_VERSION",
    "SessionStatus",
    "StepStatus",
    "action_catalog",
    "normalize_step",
    "suggest_steps",
]

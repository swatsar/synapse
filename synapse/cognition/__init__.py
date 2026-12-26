"""Experimental Adaptive Cognitive Architecture (ACA) stage-0 kernel.

Public surface: six-kind durable cognitive memory, long-horizon project state
with checkpoints/resume, deterministic team composition and governed L1-L5
evolution assessment. Nothing here executes tasks, trains or activates models,
or grants capabilities; mutations exposed over HTTP go through InvocationService.
"""

from __future__ import annotations

from synapse.cognition.development import (
    EVOLUTION_POLICY,
    EvolutionLevel,
    EvolutionProposal,
    assess_evolution,
    evolution_policy,
)
from synapse.cognition.memory import CognitiveMemoryStore
from synapse.cognition.models import (
    ALLOWED_PROJECT_TRANSITIONS,
    CognitionConflict,
    CognitionError,
    CognitionNotFound,
    CognitionScope,
    CognitionValidationError,
    CognitiveMemoryRecord,
    CognitiveProject,
    MEMORY_KINDS,
    MEMORY_SOURCE_KINDS,
    MEMORY_VERIFICATIONS,
    MemoryKind,
    PHASE_STATUSES,
    PROJECT_TERMINAL_STATUSES,
    PROTOCOL_VERSION,
    PhaseStatus,
    ProjectPhase,
    ProjectStatus,
    can_transition_project,
)
from synapse.cognition.projects import ProjectStateStore, project_progress
from synapse.cognition.team import (
    AGENT_ROLE_CATALOG,
    RoleSpec,
    TeamMember,
    TeamPlan,
    compose_team,
    role_catalog,
)

__all__ = [
    "AGENT_ROLE_CATALOG",
    "ALLOWED_PROJECT_TRANSITIONS",
    "CognitionConflict",
    "CognitionError",
    "CognitionNotFound",
    "CognitionScope",
    "CognitionValidationError",
    "CognitiveMemoryRecord",
    "CognitiveMemoryStore",
    "CognitiveProject",
    "EVOLUTION_POLICY",
    "EvolutionLevel",
    "EvolutionProposal",
    "MEMORY_KINDS",
    "MEMORY_SOURCE_KINDS",
    "MEMORY_VERIFICATIONS",
    "MemoryKind",
    "PHASE_STATUSES",
    "PROJECT_TERMINAL_STATUSES",
    "PROTOCOL_VERSION",
    "PhaseStatus",
    "ProjectPhase",
    "ProjectStateStore",
    "ProjectStatus",
    "RoleSpec",
    "TeamMember",
    "TeamPlan",
    "assess_evolution",
    "can_transition_project",
    "compose_team",
    "evolution_policy",
    "project_progress",
    "role_catalog",
]

"""Deterministic dynamic agent-team composition for the ACA cognitive shell.

Agents are logical roles over a shared neural core (with optional future LoRA
specialization). This composer only proposes a team and computes the capability
intersection that each role *would* be allowed to use. It never grants a
capability, starts an agent, or invokes a tool: every real invocation still
passes through the unified InvocationService gate and the principal's grants.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from synapse.cognition.models import (
    CognitionValidationError,
    PROTOCOL_VERSION,
)

_WORD_RE = re.compile(r"[\w-]+", re.UNICODE)
_MAX_OBJECTIVE_CHARS = 20_000
_MAX_SKILLS = 64

_CODE_KEYWORDS = (
    "code",
    "код",
    "develop",
    "разработ",
    "implement",
    "реализ",
    "refactor",
    "рефактор",
    "bug",
    "баг",
    "fix",
    "исправ",
    "program",
    "программ",
    "script",
    "скрипт",
    "api",
    "function",
    "функци",
    "module",
    "модул",
    "repository",
    "репозитор",
    "patch",
    "патч",
    "build",
    "сборк",
    "compile",
    "компил",
)
_TEST_KEYWORDS = ("test", "тест", "qa", "quality", "качеств")
_REVIEW_KEYWORDS = (
    "review",
    "ревью",
    "провер",
    "verify",
    "верифик",
    "audit",
    "аудит",
    "critic",
    "критик",
)


@dataclass(frozen=True)
class RoleSpec:
    role: str
    title: str
    summary: str
    responsibilities: tuple[str, ...]
    required_capabilities: tuple[str, ...]
    keywords: tuple[str, ...] = ()
    priority: int = 100
    always: bool = False
    risk_trigger: bool = False
    adapter_hint: str = "shared_core"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "title": self.title,
            "summary": self.summary,
            "responsibilities": list(self.responsibilities),
            "required_capabilities": list(self.required_capabilities),
            "keywords": list(self.keywords),
            "priority": self.priority,
            "always": self.always,
            "risk_trigger": self.risk_trigger,
            "adapter_hint": self.adapter_hint,
            "note": self.note,
            "protocol_version": PROTOCOL_VERSION,
        }


AGENT_ROLE_CATALOG: tuple[RoleSpec, ...] = (
    RoleSpec(
        role="supervisor",
        title="Supervisor",
        summary="Coordinates work across the team without executing tools itself.",
        responsibilities=(
            "decompose the objective into trackable tasks",
            "assign owners and keep dependency order",
            "coordinate with the operator on blockers",
        ),
        required_capabilities=("goal:read", "taskboard:read", "taskboard:manage"),
        priority=0,
        always=True,
    ),
    RoleSpec(
        role="planner",
        title="Planner",
        summary="Builds a hierarchical plan grounded in goals and memory.",
        responsibilities=(
            "recall relevant memory and development goals",
            "produce a dependency-aware plan",
            "record checkpoints before risky steps",
        ),
        required_capabilities=(
            "goal:read",
            "taskboard:read",
            "memory:read",
            "llm:route",
        ),
        priority=1,
        always=True,
    ),
    RoleSpec(
        role="architect",
        title="Architect",
        summary="Designs system structure, interfaces and trade-offs.",
        responsibilities=(
            "analyse constraints and existing structure",
            "propose modular boundaries and invariants",
            "document decisions for the project state",
        ),
        required_capabilities=("fs:read", "code:analyze", "memory:read"),
        keywords=(
            "architect",
            "архитект",
            "design",
            "проектир",
            "structure",
            "структур",
            "schema",
            "схем",
            "engine",
            "движок",
            "platform",
            "платформ",
            "system",
            "систем",
        ),
        priority=10,
    ),
    RoleSpec(
        role="developer",
        title="Developer",
        summary="Implements code changes through gated tools.",
        responsibilities=(
            "implement scoped changes",
            "keep edits small and tested",
            "attach evidence to the submitted task",
        ),
        required_capabilities=(
            "fs:read",
            "fs:write",
            "patch:apply",
            "taskboard:claim",
        ),
        keywords=_CODE_KEYWORDS,
        priority=20,
    ),
    RoleSpec(
        role="researcher",
        title="Researcher",
        summary="Collects external and repository evidence with provenance.",
        responsibilities=(
            "search allowed sources and the workspace",
            "separate verified facts from hypotheses",
            "store findings with source references",
        ),
        required_capabilities=("network:http", "fs:read", "memory:read"),
        keywords=(
            "research",
            "исслед",
            "investigat",
            "изуч",
            "find",
            "найд",
            "search",
            "поиск",
            "compare",
            "сравн",
            "analy",
            "анализ",
            "document",
            "документ",
            "source",
            "источник",
            "web",
            "интернет",
        ),
        priority=30,
    ),
    RoleSpec(
        role="reviewer",
        title="Reviewer",
        summary="Independently reviews decisions and changes for regressions.",
        responsibilities=(
            "check correctness, security and scope",
            "challenge assumptions and unsafe shortcuts",
            "record review verdict and open issues",
        ),
        required_capabilities=("fs:read", "code:analyze", "memory:read"),
        keywords=(*_CODE_KEYWORDS, *_REVIEW_KEYWORDS),
        priority=40,
        risk_trigger=True,
    ),
    RoleSpec(
        role="tester",
        title="Tester",
        summary="Designs and verifies tests for the deliverable.",
        responsibilities=(
            "derive checks from acceptance criteria",
            "run focused verification through gated tools",
            "report pass/fail honestly with evidence",
        ),
        required_capabilities=("fs:read", "code:analyze"),
        keywords=(*_CODE_KEYWORDS, *_TEST_KEYWORDS),
        priority=50,
    ),
    RoleSpec(
        role="data_scientist",
        title="Data Scientist",
        summary="Analyzes datasets, metrics and model experiments.",
        responsibilities=(
            "inspect datasets and leakage risks",
            "compute metrics and uncertainty",
            "document reproducible experiment evidence",
        ),
        required_capabilities=("fs:read", "code:analyze", "llm:route"),
        keywords=(
            "data",
            "данн",
            "dataset",
            "датасет",
            "statistic",
            "статист",
            "benchmark",
            "бенчмарк",
            "machine",
            "машин",
            "model",
            "модел",
            "train",
            "трен",
            "experiment",
            "эксперимент",
            "metric",
            "метрик",
            "evaluation",
            "оценк",
        ),
        priority=60,
    ),
    RoleSpec(
        role="vision_agent",
        title="Vision Agent",
        summary="Inspects visual interfaces, screenshots and images.",
        responsibilities=(
            "read screenshots and visual artefacts",
            "compare visual state with requirements",
            "describe observations without inventing pixels",
        ),
        required_capabilities=("computer:inspect", "fs:read"),
        keywords=(
            "image",
            "изображ",
            "screenshot",
            "скриншот",
            "ui",
            "ux",
            "интерфейс",
            "visual",
            "визуал",
            "video",
            "видео",
            "graphic",
            "график",
            "browser",
            "браузер",
            "pixel",
            "пиксел",
        ),
        priority=70,
    ),
    RoleSpec(
        role="memory_manager",
        title="Memory Manager",
        summary="Curates durable memory and runs conservative consolidation.",
        responsibilities=(
            "deduplicate and reconcile memory records",
            "surface contradictions for review",
            "keep provenance and deletion policy intact",
        ),
        required_capabilities=("memory:read", "memory:write"),
        keywords=(
            "memory",
            "памят",
            "remember",
            "запомн",
            "knowledge",
            "знани",
            "consolidat",
            "консолид",
            "context",
            "контекст",
            "recall",
            "вспомн",
        ),
        priority=80,
    ),
    RoleSpec(
        role="learning_agent",
        title="Learning Agent",
        summary="Proposes controlled improvements; never self-promotes.",
        responsibilities=(
            "analyze outcomes and capability gaps",
            "propose memory/skill/adapter evolution stages",
            "require verification, approval and rollback evidence",
        ),
        required_capabilities=("memory:read", "llm:route"),
        keywords=(
            "learn",
            "обуч",
            "improve",
            "улучш",
            "skill",
            "навык",
            "train",
            "трен",
            "adapt",
            "адапт",
            "evolv",
            "эволюц",
            "growth",
            "развит",
        ),
        priority=90,
        note=(
            "proposal-only role; training/activation remains behind the existing "
            "owner-approved promotion gate"
        ),
    ),
)

_ROLES_BY_NAME = {spec.role: spec for spec in AGENT_ROLE_CATALOG}


def role_catalog() -> list[dict[str, Any]]:
    return [spec.to_dict() for spec in AGENT_ROLE_CATALOG]


@dataclass(frozen=True)
class TeamMember:
    role: str
    title: str
    summary: str
    responsibilities: tuple[str, ...]
    required_capabilities: tuple[str, ...]
    capability_scope: tuple[str, ...]
    missing_capabilities: tuple[str, ...]
    eligible: bool
    adapter_hint: str = "shared_core"
    grants_capabilities: bool = False
    can_execute_directly: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "title": self.title,
            "summary": self.summary,
            "responsibilities": list(self.responsibilities),
            "required_capabilities": list(self.required_capabilities),
            "capability_scope": list(self.capability_scope),
            "missing_capabilities": list(self.missing_capabilities),
            "eligible": self.eligible,
            "adapter_hint": self.adapter_hint,
            "grants_capabilities": self.grants_capabilities,
            "can_execute_directly": self.can_execute_directly,
            "note": self.note,
            "protocol_version": PROTOCOL_VERSION,
        }


@dataclass(frozen=True)
class TeamPlan:
    objective: str
    risk_level: int
    max_agents: int
    members: tuple[TeamMember, ...] = field(default_factory=tuple)
    unavailable_roles: tuple[str, ...] = ()
    missing_capabilities: tuple[str, ...] = ()
    grants_capabilities: bool = False
    execution_authority: bool = False
    deterministic: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "objective": self.objective,
            "risk_level": self.risk_level,
            "max_agents": self.max_agents,
            "member_count": len(self.members),
            "members": [member.to_dict() for member in self.members],
            "unavailable_roles": list(self.unavailable_roles),
            "missing_capabilities": list(self.missing_capabilities),
            "grants_capabilities": self.grants_capabilities,
            "execution_authority": self.execution_authority,
            "deterministic": self.deterministic,
            "note": (
                "team composition is advisory; every tool invocation still "
                "passes through InvocationService and capability intersection"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }


def _tokenize(text: str) -> set[str]:
    return {token.lower() for token in _WORD_RE.findall(text)}


def _matches(tokens: set[str], keywords: Iterable[str]) -> bool:
    for keyword in keywords:
        if any(token == keyword or token.startswith(keyword) for token in tokens):
            return True
    return False


def compose_team(
    objective: str,
    *,
    available_capabilities: Iterable[str] = (),
    max_agents: int = 6,
    risk_level: int = 1,
) -> TeamPlan:
    """Deterministically compose a role team constrained by real grants."""
    if not isinstance(objective, str):
        raise CognitionValidationError("objective must be a string")
    objective_text = objective.strip()
    if not objective_text:
        raise CognitionValidationError("objective is required")
    if len(objective_text) > _MAX_OBJECTIVE_CHARS:
        raise CognitionValidationError(f"objective exceeds {_MAX_OBJECTIVE_CHARS} characters")
    if not isinstance(max_agents, int) or isinstance(max_agents, bool):
        raise CognitionValidationError("max_agents must be an integer")
    if not 1 <= max_agents <= len(AGENT_ROLE_CATALOG):
        raise CognitionValidationError(
            f"max_agents must be between 1 and {len(AGENT_ROLE_CATALOG)}"
        )
    if not isinstance(risk_level, int) or isinstance(risk_level, bool):
        raise CognitionValidationError("risk_level must be an integer")
    if not 1 <= risk_level <= 5:
        raise CognitionValidationError("risk_level must be between 1 and 5")
    if isinstance(available_capabilities, (str, bytes)) or not isinstance(
        available_capabilities, Iterable
    ):
        raise CognitionValidationError("available_capabilities must be a list of strings")
    available: set[str] = set()
    for item in available_capabilities:
        if not isinstance(item, str):
            raise CognitionValidationError("available_capabilities must contain strings")
        value = item.strip()
        if value:
            available.add(value)

    tokens = _tokenize(objective_text.lower())
    selected: list[RoleSpec] = []
    ordered = sorted(
        enumerate(AGENT_ROLE_CATALOG),
        key=lambda pair: (pair[1].priority, pair[0]),
    )
    for _, spec in ordered:
        if len(selected) >= max_agents:
            break
        triggered = spec.always or _matches(tokens, spec.keywords)
        if not triggered and spec.risk_trigger and risk_level >= 3:
            triggered = True
        if triggered:
            selected.append(spec)
    if not selected:
        selected.append(_ROLES_BY_NAME["supervisor"])

    members: list[TeamMember] = []
    missing_union: set[str] = set()
    unavailable: list[str] = []
    for spec in selected:
        required = set(spec.required_capabilities)
        scope = tuple(sorted(required & available))
        missing = tuple(sorted(required - available))
        eligible = not missing
        if missing:
            unavailable.append(spec.role)
            missing_union.update(missing)
        members.append(
            TeamMember(
                role=spec.role,
                title=spec.title,
                summary=spec.summary,
                responsibilities=spec.responsibilities,
                required_capabilities=spec.required_capabilities,
                capability_scope=scope,
                missing_capabilities=missing,
                eligible=eligible,
                adapter_hint=spec.adapter_hint,
                grants_capabilities=False,
                can_execute_directly=False,
                note=spec.note,
            )
        )
    return TeamPlan(
        objective=objective_text,
        risk_level=risk_level,
        max_agents=max_agents,
        members=tuple(members),
        unavailable_roles=tuple(unavailable),
        missing_capabilities=tuple(sorted(missing_union)),
    )


__all__ = [
    "AGENT_ROLE_CATALOG",
    "PROTOCOL_VERSION",
    "RoleSpec",
    "TeamMember",
    "TeamPlan",
    "compose_team",
    "role_catalog",
]

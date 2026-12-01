"""Owner-scoped personal context assembly over existing memory APIs.

No new memory store: this is a retrieval/assembly facade over WorkspaceStore's
personal memories and owner profile. Memory content is always labelled as data,
never as system instructions.
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from typing import Any

PROTOCOL_VERSION: str = "1.0"
CONTEXT_POLICY_REVISION: str = "personal-context-v1"
DEFAULT_TOKEN_BUDGET: int = 1200

VERIFIED_PROVENANCE: frozenset[str] = frozenset({
    "user_explicit", "user_confirmed", "tool_observed",
})


@dataclass(frozen=True)
class PersonalAIContext:
    owner_id: str
    tenant_id: str
    workspace_id: str
    principal_id: str
    profile_revision: str | None = None
    memory_revision: str | None = None
    active_project_id: str | None = None
    active_goal_id: str | None = None
    selected_base_model: str | None = None
    active_personal_adapter: str | None = None
    context_policy_revision: str = CONTEXT_POLICY_REVISION
    capabilities: tuple[str, ...] = ()
    budgets: dict[str, Any] = field(default_factory=dict)
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ContextBlock:
    label: str
    content: str
    source_id: str
    provenance: str
    revision: int
    digest: str
    tokens: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AssembledContext:
    owner_id: str
    text: str
    blocks: tuple[ContextBlock, ...]
    selected_ids: tuple[str, ...]
    token_budget: int
    used_tokens: int
    truncated: bool
    retrieval_method: str
    policy_revision: str
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["blocks"] = [item.to_dict() for item in self.blocks]
        payload["protocol_version"] = PROTOCOL_VERSION
        return payload


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class PersonalContextManager:
    """Retrieve and assemble an owner's relevant memory under a hard budget."""

    def __init__(self, store: Any):
        self.store = store

    def build_context(
        self,
        *,
        principal: Any,
        workspace_root: str,
        active_project_id: str | None = None,
        active_goal_id: str | None = None,
        selected_base_model: str | None = None,
        active_personal_adapter: str | None = None,
        budgets: dict[str, Any] | None = None,
    ) -> PersonalAIContext:
        owner_id = f"{principal.tenant_id}:{principal.principal_id}"
        profile = self.store.get_owner_profile(owner_id)
        memories = self.store.list_personal_memories(owner_id, limit=1000)
        return PersonalAIContext(
            owner_id=owner_id,
            tenant_id=principal.tenant_id,
            workspace_id=str(workspace_root),
            principal_id=principal.principal_id,
            profile_revision=_digest(str(profile))[:16] if profile else None,
            memory_revision=_digest(
                "|".join(f"{m['memory_id']}:{m['revision']}" for m in memories)
            )[:16],
            active_project_id=active_project_id,
            active_goal_id=active_goal_id,
            selected_base_model=selected_base_model,
            active_personal_adapter=active_personal_adapter,
            capabilities=tuple(getattr(principal, "capabilities", ()) or ()),
            budgets=budgets or {},
        )

    def assemble(
        self,
        context: PersonalAIContext,
        *,
        query: str,
        token_budget: int = DEFAULT_TOKEN_BUDGET,
        include_inferred: bool = False,
    ) -> AssembledContext:
        """Select, rank, deduplicate and budget owner-scoped memories."""
        store = self.store
        profile = store.get_owner_profile(context.owner_id)
        candidates = store.search_personal_memories(
            context.owner_id, query, limit=100
        )
        # Workspace/project scoping: server-side workspace_id only. Never trust
        # a client-supplied owner id.
        candidates = [
            item for item in candidates
            if not item.get("workspace_id")
            or item["workspace_id"] == context.workspace_id
        ]
        if not include_inferred:
            candidates = [
                item for item in candidates
                if item.get("provenance") in VERIFIED_PROVENANCE
                or item.get("verification_status") == "verified_inventory"
            ]
        seen: set[str] = set()
        blocks: list[ContextBlock] = []
        used = 0
        truncated = False
        if profile:
            text = f"Профиль владельца: {str(profile)[:600]}"
            tokens = max(1, len(text) // 4)
            if tokens <= token_budget:
                blocks.append(ContextBlock(
                    label="OWNER PROFILE", content=text, source_id="owner_profile",
                    provenance="user_confirmed", revision=1, digest=_digest(text),
                    tokens=tokens,
                ))
                used += tokens
        for item in candidates:
            content = str(item.get("content", "")).strip()
            if not content:
                continue
            digest = _digest(content)
            if digest in seen:
                continue
            seen.add(digest)
            label = (
                "VERIFIED USER PREFERENCE"
                if item.get("provenance") in {"user_explicit", "user_confirmed"}
                else "VERIFIED PROJECT FACT"
            )
            text = f"[{label}] ({item['memory_id']} r{item['revision']}) {content[:1200]}"
            tokens = max(1, len(text) // 4)
            if used + tokens > token_budget:
                truncated = True
                continue
            blocks.append(ContextBlock(
                label=label, content=text, source_id=item["memory_id"],
                provenance=str(item.get("provenance") or "unknown"),
                revision=int(item.get("revision") or 1),
                digest=digest, tokens=tokens,
            ))
            used += tokens
        assembled = "\n".join(block.content for block in blocks)
        return AssembledContext(
            owner_id=context.owner_id, text=assembled,
            blocks=tuple(blocks),
            selected_ids=tuple(block.source_id for block in blocks),
            token_budget=token_budget, used_tokens=used, truncated=truncated,
            retrieval_method="lexical_provenance_weighted",
            policy_revision=CONTEXT_POLICY_REVISION,
        )


__all__ = [
    "CONTEXT_POLICY_REVISION", "DEFAULT_TOKEN_BUDGET", "AssembledContext",
    "ContextBlock", "PersonalAIContext", "PersonalContextManager",
    "VERIFIED_PROVENANCE",
]

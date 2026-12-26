"""
Unified Runtime Container for Synapse v3.4.1.

Implements SYSTEM_SPEC v3.4.1 Phase 1 & 2:
- Single source of truth for runtime assembly & Dependency Injection
- Service lifecycle management (start, stop, graceful shutdown)
- Health aggregation across all platform subsystems
- Background worker task tracking and cleanup

Protocol Version: 1.0
Specification: 3.4.1
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set

from synapse.api.agent_lifecycle import AgentLifecycleController
from synapse.budget.ledger import BudgetLedger
from synapse.api.invocation_service import InvocationService, get_invocation_service
from synapse.core.invocation_store import SqliteInvocationStore
from synapse.security.approval_authority import ApprovalAuthority
from synapse.security.principal import DEFAULT_OPERATOR_CAPABILITIES
from synapse.experience import ExperienceStore
from synapse.api.workspace_store import WorkspaceStore, default_workspace_store
from synapse.harnesses.hallmark import HallmarkHarness, get_hallmark_harness
from synapse.integrations.browser_controller import SecureBrowserController, get_browser_controller
from synapse.integrations.codex_engine import CodexEngine, get_codex_engine
from synapse.llm.credentials.store import CredentialStore, default_credential_store
from synapse.llm.omnirouter import OmniRouter, get_omnirouter
from synapse.llm.transports import TenantTransportManager
from synapse.llm.providers.registry import ProviderRegistry
from synapse.memory.vault import MemoryVault, get_memory_vault
from synapse.runtime.worker_backend import IsolatedWorkerBackend
from synapse.security.capability_manager import CapabilityManager
from synapse.security.execution_guard import ExecutionGuard
from synapse.skills.dynamic.registry import SkillRegistry
from synapse.skills.library import SkillLibrary, get_skill_library
from synapse.work.engine import WorkEngine

PROTOCOL_VERSION: str = "1.0"
logger = logging.getLogger("synapse.runtime.container")


@dataclass
class SubsystemHealth:
    name: str
    status: str  # healthy, degraded, unhealthy, disabled
    details: dict[str, Any] = field(default_factory=dict)
    error: Optional[str] = None
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "details": self.details,
            "error": self.error,
            "protocol_version": self.protocol_version,
        }


class RuntimeContainer:
    """Central Dependency Injection and Service Lifecycle Container."""

    protocol_version: str = PROTOCOL_VERSION
    # Re-scan for expired leases periodically so a task that crashed less than
    # one lease duration before startup is still reconciled without a restart.
    WORK_RECOVERY_INTERVAL_SECONDS: float = 30.0
    INVOCATION_RECOVERY_INTERVAL_SECONDS: float = 60.0

    def __init__(
        self,
        workspace_root: Optional[str | Path] = None,
        workspace_store: Optional[WorkspaceStore] = None,
        credential_store: Optional[CredentialStore] = None,
        provider_registry: Optional[ProviderRegistry] = None,
        omnirouter: Optional[OmniRouter] = None,
        capability_manager: Optional[CapabilityManager] = None,
        execution_guard: Optional[ExecutionGuard] = None,
        invocation_service: Optional[InvocationService] = None,
        skill_library: Optional[SkillLibrary] = None,
        dynamic_skill_registry: Optional[SkillRegistry] = None,
        memory_vault: Optional[MemoryVault] = None,
        benchmark_harness: Optional[HallmarkHarness] = None,
        codex_engine: Optional[CodexEngine] = None,
        browser_controller: Optional[SecureBrowserController] = None,
        worker_backend: Optional[IsolatedWorkerBackend] = None,
        work_engine: Optional[WorkEngine] = None,
    ):
        self.workspace_root = Path(workspace_root or os.getenv("SYNAPSE_WORKSPACE_ROOT", os.getcwd())).resolve()

        # Core Security & Governance --------------------------------------
        # Capabilities are seeded once, explicitly. Nothing is granted at
        # check time; an injected manager is left exactly as the caller built
        # it so tests and deployments can prove denial.
        injected_manager = capability_manager is not None
        self.capability_manager = capability_manager or CapabilityManager()
        if not injected_manager:
            for capability in DEFAULT_OPERATOR_CAPABILITIES:
                self.capability_manager.grant(capability)
        self.execution_guard = execution_guard or ExecutionGuard(capability_manager=self.capability_manager)

        # Workspaces & stores are needed before the invocation service, which
        # owns the durable idempotency ledger and parameter-bound approvals.
        self.workspace_store = workspace_store or default_workspace_store()
        self.agent_lifecycle = AgentLifecycleController(self.workspace_store)

        if invocation_service is not None:
            self.invocation_service = invocation_service
        else:
            self.invocation_service = InvocationService(
                capability_manager=self.capability_manager,
                workspace_root=self.workspace_root,
                store=SqliteInvocationStore(
                    self.workspace_root / ".synapse" / "invocations.sqlite3"
                ),
                approvals=ApprovalAuthority(self.workspace_store),
            )

        # LLM, Credentials & Routing
        self.credential_store = credential_store or default_credential_store()
        if provider_registry is not None:
            self.provider_registry = provider_registry
        else:
            from synapse.api.routes.providers import provider_service
            self.provider_registry = provider_service.registry

        self.omnirouter = omnirouter or get_omnirouter()
        self.transport_manager = TenantTransportManager()
        self.omnirouter.transport_manager = self.transport_manager
        # The LLM action handler resolves the router from the service so the
        # real application router (not a second singleton) is used.
        if getattr(self.invocation_service, "omnirouter", None) is None:
            self.invocation_service.omnirouter = self.omnirouter
        self.invocation_service.agent_lifecycle = self.agent_lifecycle
        self.invocation_service.credential_store = self.credential_store

        # Budget control is part of the same gate, not a parallel accounting
        # path. A conservative default keeps local deployments bounded until an
        # operator configures SYNAPSE_TENANT_BUDGET_USD.
        self.budget_ledger = BudgetLedger(
            self.workspace_root / ".synapse" / "budget.sqlite3"
        )
        try:
            self.budget_ledger.ensure_budget(
                "local",
                float(os.getenv("SYNAPSE_TENANT_BUDGET_USD", "1.0")),
                workspace_id=str(self.workspace_root),
            )
        except Exception as exc:  # pragma: no cover - operator misconfiguration
            logger.warning("Budget ledger could not seed the local budget: %s", exc)
        self.invocation_service.budget_ledger = self.budget_ledger

        # Workspaces, Skills & Execution
        self.skill_library = skill_library or get_skill_library()
        self.dynamic_skill_registry = dynamic_skill_registry or SkillRegistry(capability_manager=self.capability_manager)
        self.memory_vault = memory_vault or get_memory_vault(
            self.workspace_root / ".synapse" / "memory_vault.json"
        )
        self.benchmark_harness = benchmark_harness or get_hallmark_harness()
        self.codex_engine = codex_engine or get_codex_engine(self.workspace_root)
        self.browser_controller = browser_controller or get_browser_controller()
        self.worker_backend = worker_backend or IsolatedWorkerBackend()
        work_db = self.workspace_root / ".synapse" / "work.sqlite3"
        self.work_engine = work_engine or WorkEngine(work_db)
        self.invocation_service.work_engine = self.work_engine
        self.experience_store = ExperienceStore(self.workspace_root / ".synapse" / "experience.sqlite3")

        # The allow-list is registered on the one container-owned service.
        if invocation_service is None:
            from synapse.api.platform_actions import register_platform_actions

            register_platform_actions(self.invocation_service)

        # Lifecycle State
        self._is_started = False
        self._background_tasks: Set[asyncio.Task] = set()
        self._orchestrator: Any = None
        self._checkpoint_manager: Any = None

    @property
    def is_started(self) -> bool:
        return self._is_started

    @property
    def orchestrator(self) -> Any:
        return self._orchestrator

    @orchestrator.setter
    def orchestrator(self, orch: Any) -> None:
        self._orchestrator = orch
        if orch is not None and hasattr(orch, "checkpoint_manager"):
            self.set_checkpoint_manager(orch.checkpoint_manager)
        if orch is not None and hasattr(self, "agent_lifecycle"):
            self.agent_lifecycle.bind_orchestrator(orch)
        if orch is not None and getattr(self, "invocation_service", None) is not None:
            memory = getattr(orch, "memory_store", None)
            if memory is not None:
                self.invocation_service.memory_store = memory

    def set_checkpoint_manager(self, manager: Any) -> None:
        """Bind the orchestrator-owned checkpoint store to the invocation gate."""
        self._checkpoint_manager = manager
        if getattr(self, "invocation_service", None) is not None:
            self.invocation_service.checkpoint_manager = manager

    @property
    def checkpoint_manager(self) -> Any:
        return self._checkpoint_manager

    async def start(self) -> None:
        """Initialize all subsystems and prepare for traffic."""
        if self._is_started:
            return

        logger.info("Initializing Synapse RuntimeContainer (root: %s)", self.workspace_root)

        # 1. Ensure provider registry loaded
        try:
            if hasattr(self.provider_registry, "reload"):
                await self.provider_registry.reload()
        except Exception as e:
            logger.warning("Failed to warm-load provider registry: %s", e)

        # 2. Check router availability (discover Ollama if running)
        try:
            if hasattr(self.omnirouter, "check_availability_async"):
                await self.omnirouter.check_availability_async()
        except Exception as e:
            logger.warning("Failed to warm-probe omnirouter: %s", e)

        # 3. Reconcile work left behind by a previous process. Expired leases
        # return to the queue; a task that was mid-execution is failed with an
        # explicit reason instead of appearing to run forever.
        try:
            recovered = await self.work_engine.recover_after_restart()
            if recovered["requeued"] or recovered["failed"]:
                logger.warning(
                    "Recovered work after restart: %s requeued, %s failed",
                    recovered["requeued"], recovered["failed"],
                )
        except Exception as e:
            logger.error("Failed to reconcile interrupted work: %s", e)

        # 4. Reconcile invocations left in `running` by a previous process.
        # Stale leases become `interrupted` (reconciliation required); they are
        # never retried and never reported as failed, because the external side
        # effect may already have happened.
        await self.recover_invocations()
        self.register_background_task(self._recover_interrupted_invocations())

        self._is_started = True
        logger.info("Synapse RuntimeContainer started successfully")

    async def recover_invocations(self) -> list[dict[str, Any]]:
        """Mark expired invocation claims interrupted; return what changed."""
        service = getattr(self, "invocation_service", None)
        store = getattr(service, "store", None) if service is not None else None
        recover = getattr(store, "recover_stale", None)
        if not callable(recover):
            return []
        try:
            recovered = await asyncio.to_thread(recover)
        except Exception as exc:
            logger.error("Failed to reconcile interrupted invocations: %s", exc)
            return []
        for record in recovered:
            logger.warning(
                "Invocation %s (%s) interrupted; manual reconciliation required",
                record.invocation_id,
                record.action_key,
            )
        return [
            {
                "invocation_id": record.invocation_id,
                "action_key": record.action_key,
                "owner_id": record.owner_id,
                "status": record.status,
                "error": record.error,
                "reconciliation_required": True,
            }
            for record in recovered
        ]

    async def _recover_interrupted_invocations(self) -> None:
        """Periodically re-scan for invocation owners that stopped heartbeating."""
        while True:
            await asyncio.sleep(self.INVOCATION_RECOVERY_INTERVAL_SECONDS)
            try:
                await self.recover_invocations()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # pragma: no cover - defensive loop guard
                logger.error("Periodic invocation recovery failed: %s", exc)

    async def _recover_interrupted_work(self) -> None:
        """Periodically reconcile expired leases and interrupted tasks."""
        while True:
            await asyncio.sleep(self.WORK_RECOVERY_INTERVAL_SECONDS)
            try:
                recovered = await self.work_engine.recover_after_restart()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Periodic work recovery failed: %s", e)
                continue
            if recovered["requeued"] or recovered["failed"]:
                logger.warning(
                    "Recovered expired work: %s requeued, %s failed",
                    recovered["requeued"], recovered["failed"],
                )

    async def stop(self) -> None:
        """Gracefully terminate background workers and release database handles."""
        if not self._is_started:
            return

        logger.info("Stopping Synapse RuntimeContainer...")

        # 1. Cancel and await background tasks
        if self._background_tasks:
            for task in list(self._background_tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
            self._background_tasks.clear()

        # 2. Close orchestrator & memory stores if present
        if self._orchestrator:
            try:
                mem = getattr(self._orchestrator, "memory_store", None)
                if mem and hasattr(mem, "close"):
                    res = mem.close()
                    if asyncio.iscoroutine(res):
                        await res
            except Exception as e:
                logger.error("Error closing orchestrator memory: %s", e)
            self._orchestrator = None
            self._checkpoint_manager = None

        # 2b. Close tenant-scoped LLM transports before dropping stores.
        if getattr(self, "transport_manager", None) is not None:
            await self.transport_manager.close()

        # 3. Close workspace store
        if self.workspace_store and hasattr(self.workspace_store, "close"):
            try:
                self.workspace_store.close()
            except Exception as e:
                logger.error("Error closing workspace store: %s", e)

        if self.work_engine:
            try:
                await self.work_engine.close()
            except Exception as e:
                logger.error("Error closing work engine: %s", e)
        if self.experience_store:
            try:
                self.experience_store.close()
            except Exception as e:
                logger.error("Error closing experience store: %s", e)

        self._is_started = False
        logger.info("Synapse RuntimeContainer stopped")

    def register_background_task(self, coro) -> asyncio.Task:
        """Track an asynchronous task within the container lifecycle."""
        task = asyncio.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(lambda t: self._background_tasks.discard(t))
        return task

    async def health(self) -> dict[str, Any]:
        """Perform honest readiness probe across all subsystems."""
        subsystems: dict[str, dict[str, Any]] = {}
        all_healthy = True

        # 1. Database / Workspace Store
        try:
            sessions = self.workspace_store.list_sessions()
            subsystems["workspace_store"] = SubsystemHealth(
                name="workspace_store",
                status="healthy",
                details={"sessions_accessible": True, "count": len(sessions)},
            ).to_dict()
        except Exception as e:
            all_healthy = False
            subsystems["workspace_store"] = SubsystemHealth(
                name="workspace_store",
                status="unhealthy",
                error=str(e),
            ).to_dict()

        # 2. Credential Store
        try:
            cred_health = await self.credential_store.health() if hasattr(self.credential_store, "health") else {"status": "ok"}
            subsystems["credentials"] = SubsystemHealth(
                name="credentials",
                status="healthy",
                details=cred_health,
            ).to_dict()
        except Exception as e:
            all_healthy = False
            subsystems["credentials"] = SubsystemHealth(
                name="credentials",
                status="degraded",
                error=str(e),
            ).to_dict()

        # 3. Provider Registry & OmniRouter
        try:
            providers = await self.provider_registry.list() if hasattr(self.provider_registry, "list") else []
            router_stats = self.omnirouter.get_stats() if hasattr(self.omnirouter, "get_stats") else {}
            subsystems["router"] = SubsystemHealth(
                name="router",
                status="healthy",
                details={
                    "registered_providers_count": len(providers),
                    "default_model": getattr(self.omnirouter, "default_model", "unknown"),
                    "stats": router_stats,
                },
            ).to_dict()
        except Exception as e:
            all_healthy = False
            subsystems["router"] = SubsystemHealth(
                name="router",
                status="degraded",
                error=str(e),
            ).to_dict()

        # 4. Isolated Worker Backend
        try:
            from synapse.runtime.worker_backend import is_docker_available
            docker_ok = is_docker_available()
            subsystems["worker_backend"] = SubsystemHealth(
                name="worker_backend",
                status="healthy",
                details={
                    "subprocess_isolation": True,
                    "container_isolation": docker_ok,
                },
            ).to_dict()
        except Exception as e:
            subsystems["worker_backend"] = SubsystemHealth(
                name="worker_backend",
                status="degraded",
                error=str(e),
            ).to_dict()

        overall_status = "healthy" if all_healthy else "degraded"

        return {
            "status": overall_status,
            "version": "3.4.1",
            "protocol_version": self.protocol_version,
            "timestamp": datetime.now(UTC).isoformat(),
            "subsystems": subsystems,
            "active_background_tasks": len(self._background_tasks),
        }


_GLOBAL_CONTAINER: Optional[RuntimeContainer] = None


def get_runtime_container() -> RuntimeContainer:
    """Retrieve application runtime container singleton."""
    global _GLOBAL_CONTAINER
    if _GLOBAL_CONTAINER is None:
        _GLOBAL_CONTAINER = RuntimeContainer()
    return _GLOBAL_CONTAINER


def set_runtime_container(container: RuntimeContainer) -> None:
    """Explicitly set application runtime container."""
    global _GLOBAL_CONTAINER
    _GLOBAL_CONTAINER = container


def reset_runtime_container() -> None:
    """Reset global container instance for testing."""
    global _GLOBAL_CONTAINER
    _GLOBAL_CONTAINER = None

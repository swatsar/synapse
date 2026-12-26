"""Synapse local workspace and HTTP API.

Task execution uses the real cognitive cycle. The workspace API persists
sessions, messages, approvals and progress independently of agent memory.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from synapse.api.gated_action import invoke_gated_action
from synapse.api.middleware import (
    make_rate_limit_middleware,
    make_request_logging_middleware,
    make_security_headers_middleware,
)
from synapse.api.workspace_store import WorkspaceStore, default_workspace_store, utc_now
from synapse.config.settings import load_env, selected_opencode_model
from synapse.core.exceptions import SynapseError, generic_error_handler, synapse_error_handler

# Load a local .env once, without overriding explicit process configuration.
load_env()

PROTOCOL_VERSION = "1.0"
WEB_ROOT = Path(__file__).resolve().parent.parent / "ui" / "web"
TEMPLATES = WEB_ROOT / "templates"


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


async def _close_orchestrator(orchestrator: Any) -> None:
    if orchestrator is None:
        return
    memory = getattr(orchestrator, "memory_store", None)
    if memory is not None and hasattr(memory, "close"):
        await _maybe_await(memory.close())
    vector = getattr(memory, "vector_store", None)
    if vector is not None and hasattr(vector, "close"):
        await _maybe_await(vector.close())


def _store(application: FastAPI) -> WorkspaceStore:
    store = getattr(application.state, "workspace_store", None)
    if store is None:
        store = default_workspace_store()
        application.state.workspace_store = store
    return store


def _session(application: FastAPI, session_id: str) -> dict[str, Any]:
    session = _store(application).get_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


@asynccontextmanager
async def lifespan(application: FastAPI):
    """Own runtime resources and await outstanding work during graceful shutdown."""
    from synapse.core.orchestrator import build_orchestrator
    from synapse.runtime.container import (
        RuntimeContainer,
        get_runtime_container,
        set_runtime_container,
    )

    workspace = Path(os.getenv("SYNAPSE_WORKSPACE_ROOT") or os.getcwd()).expanduser().resolve()
    try:
        from synapse.restore import apply_pending

        apply_pending(workspace)
    except Exception:
        pass
    container = get_runtime_container()
    if container.workspace_root != workspace:
        # The runtime container owns workspace-scoped stores and a durable work
        # database. An embedded run (tests, another workspace, a second app in
        # the same process) must never reuse a container bound to a different
        # — possibly already deleted — workspace.
        container = RuntimeContainer(workspace_root=workspace)
        set_runtime_container(container)
    application.state.container = container
    await container.start()

    # A new application lifespan starts a fresh rate-limit window. In-flight
    # limits stay unchanged; this prevents separate embedded runs sharing state.
    application.state.rate_limiter.reset()
    owns_runtime = getattr(application.state, "orchestrator", None) is None
    owns_store = getattr(application.state, "workspace_store", None) is None
    if owns_runtime:
        application.state.orchestrator = build_orchestrator(
            db_path=os.getenv("SYNAPSE_DB_PATH") or None,
            vector_persist_dir=os.getenv("SYNAPSE_VECTOR_DIR") or None,
            workspace_root=os.getenv("SYNAPSE_WORKSPACE_ROOT") or None,
        )
        application.state.checkpoint_manager = application.state.orchestrator.checkpoint_manager
        container.orchestrator = application.state.orchestrator
    if owns_store:
        application.state.workspace_store = container.workspace_store
    application.state.omnirouter = container.omnirouter
    try:
        # Warm the model catalog before the first request: OpenCode/registered
        # providers are discovered once at startup instead of only when a
        # client happens to pass ?refresh=true.
        await application.state.omnirouter.refresh_providers()
    except Exception:
        pass
    autonomy_loop = None
    if owns_runtime:
        from synapse.growth import get_autonomy_loop

        workspace = os.getenv("SYNAPSE_WORKSPACE_ROOT") or os.getcwd()
        autonomy_loop = get_autonomy_loop(
            workspace,
            growth_network=getattr(application.state.orchestrator, "growth_network", None),
        )
        application.state.autonomy_loop = autonomy_loop
        autonomy_loop.start()
    jobs: set[asyncio.Task] = set()
    application.state.background_jobs = jobs
    from synapse.api.agent_runs import ManagedAgentRuns

    agent_runs = ManagedAgentRuns(
        application.state.workspace_store, container.experience_store, workspace
    )
    application.state.managed_agent_runs = agent_runs
    if getattr(container, "invocation_service", None) is not None:
        container.invocation_service.managed_agent_runs = agent_runs
    agent_runs.recover_expired()
    try:
        yield
    finally:
        await agent_runs.close()
        application.state.managed_agent_runs = None
        if getattr(container, "invocation_service", None) is not None:
            container.invocation_service.managed_agent_runs = None
        if autonomy_loop is not None:
            # Stop the maintenance cadence before closing the orchestrator so it
            # never touches a closed memory/growth store.
            await autonomy_loop.stop()
            application.state.autonomy_loop = None
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        if owns_runtime:
            await _close_orchestrator(application.state.orchestrator)
            application.state.orchestrator = None
            application.state.checkpoint_manager = None
        if owns_store:
            application.state.workspace_store.close()
            application.state.workspace_store = None
        await container.stop()


app = FastAPI(title="Synapse Agent Platform", version="3.4.1", lifespan=lifespan)
app.state.orchestrator = None
app.state.checkpoint_manager = None
app.state.rollback_manager = None
app.state.workspace_store = None
app.state.omnirouter = None
app.state.logs = []

app.middleware("http")(make_request_logging_middleware())
app.middleware("http")(make_security_headers_middleware())
app.state.rate_limiter = make_rate_limit_middleware(requests_per_minute=60)
app.middleware("http")(app.state.rate_limiter)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:8080",
        "http://127.0.0.1:8080",
    ],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key", "X-Correlation-ID", "X-Trace-ID"],
)


@app.middleware("http")
async def api_key_auth(request: Request, call_next):
    """Require an API key for API operations; local HTML and health stay readable."""
    if getattr(request.state, "synapse_local_access", False):
        return await call_next(request)
    path = request.url.path
    if path == "/health" or not path.startswith(("/api/", "/task", "/checkpoint", "/rollback")):
        return await call_next(request)
    expected_api_key = os.getenv("SYNAPSE_API_KEY")
    if not expected_api_key:
        return await call_next(request)
    supplied_key = request.headers.get("X-API-Key")
    if not supplied_key or not secrets.compare_digest(supplied_key, expected_api_key):
        return JSONResponse(
            status_code=401,
            content={
                "error": "Unauthorized",
                "message": "Invalid or missing X-API-Key header",
                "protocol_version": PROTOCOL_VERSION,
            },
        )
    return await call_next(request)


app.add_exception_handler(SynapseError, synapse_error_handler)
app.add_exception_handler(Exception, generic_error_handler)
from synapse.api.routes import api_router
from synapse.api.agent_runs import TASK_PREFIX, router as agent_runs_router

app.include_router(api_router, prefix="/api/v1")
app.include_router(agent_runs_router, prefix="/api/v1")
if (WEB_ROOT / "static").exists():
    app.mount("/static", StaticFiles(directory=WEB_ROOT / "static"), name="static")


class TaskRequest(BaseModel):
    task: str = Field(min_length=1, max_length=20_000)
    payload: dict[str, Any] | None = None
    session_id: str | None = None
    protocol_version: Literal["1.0"] = PROTOCOL_VERSION
    model_config = {"extra": "forbid"}


class TaskFeedback(BaseModel):
    """Explicit human judgement about one completed task."""

    passed: bool
    note: str | None = Field(default=None, max_length=2_000)
    protocol_version: Literal["1.0"] = PROTOCOL_VERSION
    model_config = {"extra": "forbid"}


class ApprovalRequest(BaseModel):
    action: str = Field(min_length=1, max_length=500)
    risk_level: int = Field(ge=1, le=5)
    details: dict[str, Any] | None = None


class SessionCreate(BaseModel):
    title: str = Field(default="Новая задача", min_length=1, max_length=160)


class SessionUpdate(BaseModel):
    title: str = Field(min_length=1, max_length=160)


def _schedule(application: FastAPI, task_id: str) -> None:
    jobs = getattr(application.state, "background_jobs", None)
    if jobs is None:
        raise HTTPException(status_code=503, detail="Background runtime is not initialized")
    container = getattr(application.state, "container", None)
    if container is not None:
        job = container.register_background_task(_execute_task(application, task_id))
    else:
        job = asyncio.create_task(_execute_task(application, task_id), name=f"synapse:{task_id}")
    jobs.add(job)
    job.add_done_callback(jobs.discard)


async def _keep_lease_alive(work_engine: Any, lease: Any, interval: float = 20.0) -> None:
    """Renew a durable task lease until it is lost or the caller cancels.

    The API checks out a task with a 60-second lease. Long model/tool steps can
    exceed that, so without renewal the lease would expire while the task is
    still running and could be reclaimed by another worker.
    """
    logger = logging.getLogger(__name__)
    while True:
        await asyncio.sleep(interval)
        try:
            if not await work_engine.heartbeat(lease):
                logger.warning("Lost the lease for task %s; heartbeat stopped", lease.task_id)
                return
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Lease heartbeat failed for task %s", lease.task_id)
            return


async def _execute_task(application: FastAPI, task_id: str) -> dict[str, Any]:
    store = _store(application)
    task = store.get_task(task_id)
    if task is None:
        raise ValueError("Task not found")
    orchestrator = application.state.orchestrator
    if orchestrator is None:
        raise HTTPException(status_code=503, detail="Task runtime is not initialized")
    started = time.monotonic()
    container = getattr(application.state, "container", None)
    invocation = getattr(container, "invocation_service", None)
    work_engine = getattr(container, "work_engine", None)
    durable_task = None
    lease = None
    durable_run = None
    lease_task: asyncio.Task[None] | None = None
    try:
        if work_engine is not None:
            from synapse.work import Run, Task, WorkStatus

            durable_task = await work_engine.create_task(
                Task(id=task_id, title=task["task"], description=task["task"])
            )
            durable_run = await work_engine.create_run(Run(task_id=task_id))
            lease = await work_engine.checkout(task_id, "api-worker")
            if lease is None:
                raise RuntimeError("Task could not acquire a durable execution lease")
            await work_engine.transition_task(task_id, WorkStatus.RUNNING)
            await work_engine.transition_run(durable_run.id, WorkStatus.RUNNING)
    except Exception as exc:
        error = f"Не удалось запустить durable execution: {exc}"
        record = store.update_task(
            task_id,
            status="failed",
            success=False,
            error=error,
            completed_at=utc_now(),
            duration_ms=round((time.monotonic() - started) * 1000),
        )
        store.add_message(task["session_id"], "assistant", error, task_id)
        store.add_event(task["session_id"], task_id, "task", {"status": "failed", "error": error})
        return record

    async def _stop_lease_heartbeat() -> None:
        """Stop renewal before the lease is released or the job ends.

        Otherwise the next heartbeat finds a completed/released task and logs a
        misleading "lost the lease" warning after a successful execution.
        """
        nonlocal lease_task
        if lease_task is not None:
            lease_task.cancel()
            with suppress(asyncio.CancelledError):
                await lease_task
            lease_task = None

    async def _fail(exc: Exception) -> dict[str, Any]:
        """Persist a truthful failure and release the durable lease."""
        await _stop_lease_heartbeat()
        if work_engine is not None and durable_run is not None:
            from synapse.work import WorkStatus

            try:
                await work_engine.transition_run(durable_run.id, WorkStatus.FAILED)
            except Exception:
                import logging

                logging.getLogger(__name__).exception(
                    "Failed to persist durable run failure", extra={"run_id": durable_run.id}
                )
            if lease is not None:
                try:
                    await work_engine.release(lease, WorkStatus.FAILED)
                except Exception:
                    import logging

                    logging.getLogger(__name__).exception(
                        "Failed to release durable task lease", extra={"task_id": task_id}
                    )
        record = store.update_task(
            task_id,
            status="failed",
            success=False,
            error=str(exc),
            completed_at=utc_now(),
            duration_ms=round((time.monotonic() - started) * 1000),
        )
        store.add_message(
            task["session_id"], "assistant", f"Не удалось выполнить задачу: {exc}", task_id
        )
        store.add_event(
            task["session_id"], task_id, "task", {"status": "failed", "error": str(exc)}
        )
        return record

    store.update_task(task_id, status="running", started_at=utc_now())
    store.add_event(task["session_id"], task_id, "task", {"status": "running"})
    if work_engine is not None and lease is not None:
        # Renew from the moment execution starts, not only around the model
        # call: routing and approval verification also consume the lease.
        lease_task = asyncio.create_task(
            _keep_lease_alive(work_engine, lease),
            name=f"synapse-lease:{task_id}",
        )

    # OmniRouter dynamic model and provider selection
    router = getattr(application.state, "omnirouter", None)
    if router is None:
        from synapse.llm.omnirouter import get_omnirouter

        router = get_omnirouter()
    try:
        payload = task.get("payload") or {}
        selected_model = selected_opencode_model(payload)
        if selected_model:
            route_decision = await router.route_selected_opencode(task["task"], selected_model)
        else:
            route_decision = await router.route_async(task["task"], payload)
    except Exception as exc:
        # Routing failures (for example an explicit cloud model under local-only
        # policy) must fail the task instead of leaving a background job broken.
        return await _fail(exc)
    store.add_event(task["session_id"], task_id, "router", route_decision.to_dict())

    async def progress(step: str, data: dict[str, Any]) -> None:
        await asyncio.to_thread(store.add_event, task["session_id"], task_id, step, data)

    request = {
        "task": task["task"],
        "payload": task["payload"],
        "_progress_callback": progress,
        "_route_decision": route_decision.to_dict(),
        # Durable identities let a high-risk checkpoint name its task and run
        # instead of becoming an orphaned state blob.
        "_task_id": task_id,
        "_run_id": durable_run.id if durable_run is not None else task_id,
    }
    approved_plan = None
    approved_plan_hash = None
    if task.get("approval_id"):
        # This private field is added only after the persisted approval
        # decision is verified against the exact plan the human reviewed.
        from synapse.core.plan_integrity import PlanIntegrityError, verify_plan_hash

        try:
            approval = store.get_approval(task["approval_id"])
            if approval is None or approval.get("status") != "approved":
                raise RuntimeError("Execution requires an approved, server-side approval record")
            if approval.get("execution_task_id") not in (None, task_id):
                raise RuntimeError("Approval was already consumed by another execution")
            original = store.get_task(approval.get("task_id") or "")
            original_plan = (original.get("result") or {}).get("plan") if original else None
            try:
                approved_plan_hash = verify_plan_hash(original_plan, approval.get("plan_hash"))
            except PlanIntegrityError as exc:
                raise RuntimeError(f"Approved plan is not executable: {exc}") from exc
        except RuntimeError as exc:
            # A rejected approval must terminate the task durably, not escape
            # from the background job or leave it stuck in "running".
            return await _fail(exc)
        approved_plan = original_plan
        request["_approval_granted"] = True
        request["_approval_id"] = task["approval_id"]
        request["_approved_plan"] = approved_plan
        request["_approved_plan_hash"] = approved_plan_hash
    try:

        async def invoke_orchestrator(invocation_request: Any) -> dict[str, Any]:
            return await orchestrator.handle(invocation_request.params["request"])

        if invocation is None:
            # There is no direct orchestrator fallback: without the gate, the
            # task must fail truthfully rather than execute unmediated.
            return await _fail(
                RuntimeError("Invocation service is unavailable; execution is blocked")
            )
        from synapse.core.invocation import InvocationRequest
        from synapse.security.principal import operator_principal

        principal = operator_principal(
            invocation.capability_manager,
            workspace_root=invocation.workspace_root,
            principal_id="orchestrator/service",
            role="service",
            session_id=task["session_id"],
        )
        invocation_result = await invocation.invoke(
            InvocationRequest(
                principal=principal,
                action_type="task",
                action_name="orchestrator.handle",
                params={"request": request},
                task_id=task_id,
                session_id=task["session_id"],
                run_id=durable_run.id if durable_run else task_id,
                trace_id=request.get("_trace_id"),
            ),
            handler=invoke_orchestrator,
        )
        outcome = invocation_result.result or {"success": False, "error": invocation_result.error}
        if isinstance(outcome.get("result"), dict):
            outcome["result"]["invocation_receipt"] = invocation_result.receipt
        else:
            outcome["invocation_receipt"] = invocation_result.receipt
        if not invocation_result.success and not outcome.get("error"):
            outcome["error"] = invocation_result.error
        status = outcome.get("status", "failed")
        if work_engine is not None and durable_run is not None:
            from synapse.work import WorkStatus

            if status == "approval_required":
                await work_engine.transition_run(durable_run.id, WorkStatus.WAITING_APPROVAL)
                if lease is not None:
                    await work_engine.release(lease, WorkStatus.WAITING_APPROVAL)
            else:
                final_status = (
                    WorkStatus.COMPLETED
                    if bool(outcome.get("success", False))
                    else WorkStatus.FAILED
                )
                await work_engine.transition_run(durable_run.id, final_status)
                if lease is not None:
                    await work_engine.release(lease, final_status)
            await _stop_lease_heartbeat()
        status = outcome.get("status", "failed")
        result = outcome.get("result", outcome)
        checkpoint_id = (
            result.get("checkpoint_id") if isinstance(result, dict) else None
        ) or outcome.get("checkpoint_id")
        if work_engine is not None and checkpoint_id:
            # The checkpoint itself is already durable; linking it to the task
            # makes it discoverable from the ledger after a restart.
            try:
                await work_engine.attach_checkpoint(task_id, checkpoint_id)
            except Exception:
                logging.getLogger(__name__).exception(
                    "Failed to attach checkpoint %s to task %s",
                    checkpoint_id,
                    task_id,
                )
        # Independent verification is computed before persistence so the task
        # record and the training evidence agree on the same verdict.
        from synapse.experience import verify_task_outcome

        workspace_root = Path(
            getattr(container, "workspace_root", Path.cwd())
            if container is not None
            else Path.cwd()
        )
        verification = verify_task_outcome(
            task.get("payload") or {},
            result if isinstance(result, dict) else {},
            workspace_root=workspace_root,
        )
        if isinstance(result, dict):
            result["verification"] = verification
        record = store.update_task(
            task_id,
            status=status,
            success=bool(outcome.get("success", False)),
            error=outcome.get("error"),
            result=result,
            completed_at=utc_now(),
            duration_ms=round((time.monotonic() - started) * 1000),
        )
        if container is not None and getattr(container, "experience_store", None) is not None:
            from synapse.experience import ExperienceRecord
            from synapse.experience.verification import build_training_feedback

            receipt = result.get("invocation_receipt", {}) if isinstance(result, dict) else {}
            verified = bool(outcome.get("success", False)) and verification["passed"] is True
            # Only a model-backed answer can become training text. A verified
            # deterministic tool step (for example read_file) is real evidence,
            # but it must not be attributed to the router's tentative provider.
            training = build_training_feedback(
                task["task"],
                result if isinstance(result, dict) else {},
            )
            trainable = bool(verified and training["training_ready"])
            feedback: dict[str, Any] = {
                "verification": verification,
                "model_backed": training["model_backed"],
                "training_ready": trainable,
            }
            if training["training_text"]:
                # Keep the candidate even before verification so explicit human
                # approval can promote it later without re-running the task.
                feedback["candidate_training_text"] = training["training_text"]
            if trainable:
                feedback["training_text"] = training["training_text"]
            eligibility = "eligible" if trainable else "ineligible"
            criteria = task.get("payload") or {}
            raw_criteria = criteria.get("acceptance_criteria") or criteria.get("verification")
            if isinstance(raw_criteria, str):
                acceptance = [raw_criteria]
            elif isinstance(raw_criteria, (list, tuple)):
                acceptance = [str(item) for item in raw_criteria]
            elif isinstance(raw_criteria, dict):
                acceptance = [json.dumps(raw_criteria, ensure_ascii=False, sort_keys=True)]
            else:
                acceptance = []
            container.experience_store.append(
                ExperienceRecord(
                    task_id=task_id,
                    run_id=receipt.get("run_id", durable_run.id if durable_run else task_id),
                    session_id=task["session_id"],
                    objective=task["task"],
                    inputs=task.get("payload") or {},
                    acceptance_criteria=acceptance,
                    executor="orchestrator.handle",
                    provider=training["provider"],
                    model=training["model"],
                    execution_success=bool(outcome.get("success", False)),
                    verifier_passed=verification["passed"],
                    verifier_status=verification["status"],
                    eligibility=eligibility,
                    feedback=feedback,
                    error=outcome.get("error"),
                    latency_ms=record.get("duration_ms"),
                    provenance={
                        "source": "http_task",
                        "invocation_receipt": receipt,
                        "verification": {
                            "status": verification["status"],
                            "criteria_count": verification.get("criteria_count", 0),
                        },
                        "training_ready": trainable,
                        "route_decision": (route_decision.to_dict() if route_decision else None),
                    },
                )
            )
            try:
                from synapse.development.integration import record_task_outcome

                record_task_outcome(
                    workspace_root,
                    task=str(task.get("task", "")),
                    success=bool(outcome.get("success", False)),
                    confidence=1.0 if verification.get("passed") else 0.2,
                )
            except Exception:
                pass
        if status == "approval_required":
            risk_level = (result or {}).get("plan", {}).get("risk_level", 3)
            approval = store.create_approval(record, risk_level)
            record = store.get_task(task_id)
            store.add_event(task["session_id"], task_id, "approval", approval)
        content = result_message(record)
        store.add_message(task["session_id"], "assistant", content, task_id)
        store.add_event(
            task["session_id"],
            task_id,
            "task",
            {
                "status": status,
                "success": record["success"],
                "error": record["error"],
                "duration_ms": record["duration_ms"],
            },
        )
        application.state.logs.append(
            {
                "timestamp": record["completed_at"],
                "message": f"Task {task_id}: {status}",
                "task_id": task_id,
                "protocol_version": PROTOCOL_VERSION,
            }
        )
        return record
    except Exception as exc:
        return await _fail(exc)
    finally:
        await _stop_lease_heartbeat()


def result_message(task: dict[str, Any]) -> str:
    """Return the complete assistant text without replacing it by a summary."""
    status = task.get("status")
    if status == "approval_required":
        return "Действие требует вашего подтверждения. Оно ещё не выполнялось."
    if status != "completed":
        return task.get("error") or "Задача завершилась с ошибкой."
    result = task.get("result") or {}
    outputs = (result.get("action_result") or {}).get("outputs") or []
    contents = [
        item.get("content", "")
        for item in outputs
        if isinstance(item, dict) and isinstance(item.get("content"), str) and item.get("content")
    ]
    if contents:
        return "\n\n".join(contents)
    if outputs:
        return f"Выполнено шагов: {len(outputs)}. Структурированный результат доступен в деталях."
    return "Задача выполнена."


async def _run_task(
    application: FastAPI,
    task: str,
    payload: dict[str, Any] | None,
    approval_id: str | None = None,
    session_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Synchronous compatibility endpoint; new UI submits through a session."""
    if session_id:
        _session(application, session_id)
    else:
        session_id = _store(application).create_session(task.strip()[:160])["id"]
    if idempotency_key:
        existing = _store(application).find_task_by_idempotency(session_id, idempotency_key)
        if existing is not None:
            if existing.get("task") != task or existing.get("payload") != (payload or {}):
                raise HTTPException(
                    status_code=409, detail="Idempotency-Key reused with different request"
                )
            return existing
    record = _store(application).create_task(
        session_id, task, payload or {}, approval_id=approval_id, idempotency_key=idempotency_key
    )
    _store(application).add_message(session_id, "user", task, record["id"])
    return await _execute_task(application, record["id"])


@app.get("/favicon.ico")
@app.get("/favicon.svg")
async def favicon() -> Any:
    """Serve a small inline SVG favicon so browsers don't request a missing file."""
    path = WEB_ROOT / "static" / "favicon.svg"
    if path.exists():
        return HTMLResponse(path.read_text(encoding="utf-8"), media_type="image/svg+xml")
    raise HTTPException(status_code=404, detail="favicon not found")


@app.get("/runtime-info")
@app.get("/api/v1/runtime-info")
async def runtime_info(request: Request):
    """Expose non-secret UI capability information for clear onboarding."""
    configured = not getattr(request.state, "synapse_local_access", False) and bool(
        os.getenv("SYNAPSE_API_KEY")
    )
    return {
        "api_auth_required": configured,
        "api_auth_description": (
            "Защита HTTP API включена. Используйте значение SYNAPSE_API_KEY; "
            "это не ключ провайдера модели."
            if configured
            else "Защита HTTP API отключена для локального режима. Ключ не требуется."
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


@app.get("/health")
async def health_check(request: Request):
    from synapse.runtime.container import get_runtime_container

    container = getattr(request.app.state, "container", None) or get_runtime_container()
    return await container.health()


@app.get("/api/v1/perf/stats")
async def perf_stats(request: Request):
    container = getattr(request.app.state, "container", None)
    router = getattr(container, "omnirouter", None) if container else None
    stats = router.get_stats() if router is not None and hasattr(router, "get_stats") else {}
    tasks = _store(request.app).list_all_tasks()
    return {
        "tasks_total": len(tasks),
        "tasks_completed": sum(t.get("status") == "completed" for t in tasks),
        "router": stats,
        "protocol_version": PROTOCOL_VERSION,
    }


@app.get("/api/v1/ha/status")
async def ha_status(request: Request):
    container = getattr(request.app.state, "container", None)
    health = await container.health() if container is not None else {"status": "unknown"}
    manager = None
    try:
        from synapse.ha.failover import get_ha_manager

        manager = get_ha_manager()
        await manager.check_all()
    except Exception:
        manager = None
    return {
        "mode": "health_based_routing",
        "node_id": os.getenv("SYNAPSE_NODE_ID", "local-node"),
        "region": os.getenv("SYNAPSE_REGION", "local"),
        "health": health.get("status", "unknown"),
        "failover": "automatic",
        "nodes": manager.nodes() if manager is not None else [],
        "protocol_version": PROTOCOL_VERSION,
    }


@app.get("/api/v1/ha/nodes")
async def ha_nodes() -> dict[str, Any]:
    from synapse.ha.failover import get_ha_manager

    manager = get_ha_manager()
    await manager.check_all()
    return {"nodes": manager.nodes(), "protocol_version": PROTOCOL_VERSION}


@app.post("/api/v1/ha/route")
async def ha_route() -> dict[str, Any]:
    from synapse.ha.failover import get_ha_manager

    manager = get_ha_manager()
    node = await manager.route()
    if node is None:
        raise HTTPException(status_code=503, detail="No healthy node available")
    return {
        "node_id": node.node_id,
        "endpoint": node.endpoint,
        "protocol_version": PROTOCOL_VERSION,
    }


@app.post("/api/v1/ha/quorum")
async def ha_quorum(
    http_request: Request,
    key: str,
    value: str,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    from synapse.api.gated_action import invoke_gated_action

    return await invoke_gated_action(
        "ha",
        "quorum",
        {"key": key, "value": value},
        idempotency_key=http_request.headers.get("Idempotency-Key") or idempotency_key,
        approval_id=approval_id,
    )


@app.post("/api/v1/ha/drain/{node_id}")
async def ha_drain(
    node_id: str,
    http_request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    from synapse.api.gated_action import invoke_gated_action

    return await invoke_gated_action(
        "ha",
        "drain",
        {"node_id": node_id},
        idempotency_key=http_request.headers.get("Idempotency-Key") or idempotency_key,
        approval_id=approval_id,
    )


@app.post("/api/v1/ha/activate/{node_id}")
async def ha_activate(
    node_id: str,
    http_request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    from synapse.api.gated_action import invoke_gated_action

    return await invoke_gated_action(
        "ha",
        "activate",
        {"node_id": node_id},
        idempotency_key=http_request.headers.get("Idempotency-Key") or idempotency_key,
        approval_id=approval_id,
    )


@app.get("/api/v1/audit/export")
async def audit_export(
    request: Request,
    format: str = "json",
    event: str | None = None,
    session_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 1000,
    retention_days: int | None = None,
):
    limit = max(1, min(limit, 100000))
    store = _store(request.app)
    events = []
    try:
        for session in store.list_sessions():
            sid = session.get("id") if isinstance(session, dict) else None
            if session_id and sid != session_id:
                continue
            for ev in store.list_events(sid, 0) if sid else []:
                ev = dict(ev)
                ev.setdefault("session_id", sid)
                if event and ev.get("event_type") != event and ev.get("event") != event:
                    continue
                if since and str(ev.get("timestamp", "")) < since:
                    continue
                if until and str(ev.get("timestamp", "")) > until:
                    continue
                # GDPR/SOC2 control mapping for common audit events.
                name = str(ev.get("event_type") or ev.get("event") or "")
                controls = {
                    "approval_required": ["SOC2-CC6.1", "GDPR-32"],
                    "invocation_finished": ["SOC2-CC7.2", "GDPR-30"],
                    "checkpoint_created": ["SOC2-CC8.1", "GDPR-32"],
                    "capability_granted": ["SOC2-CC6.1", "GDPR-25"],
                }.get(name, ["SOC2-CC7.2"])
                ev["compliance_controls"] = controls
                events.append(ev)
    except Exception:
        events = []
    # Retention: drop events older than retention_days (default 90).
    days = retention_days or int(os.getenv("SYNAPSE_AUDIT_RETENTION_DAYS", "90"))
    cutoff = None
    try:
        from datetime import datetime, timedelta, timezone

        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    except Exception:
        cutoff = None
    if cutoff:
        events = [e for e in events if str(e.get("timestamp", "")) >= cutoff]
    events = events[:limit]
    if format.lower() == "csv":
        import csv
        import io

        buf = io.StringIO()
        fieldnames = sorted({k for e in events for k in e.keys()})
        writer = csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        for e in events:
            writer.writerow({k: e.get(k) for k in fieldnames})
        from fastapi.responses import Response

        return Response(content=buf.getvalue(), media_type="text/csv")
    return {
        "events": events,
        "count": len(events),
        "retention_days": days,
        "protocol_version": PROTOCOL_VERSION,
    }


@app.get("/api/v1/status")
async def get_status(request: Request):
    from synapse.runtime.container import get_runtime_container

    container = getattr(request.app.state, "container", None) or get_runtime_container()
    health_data = await container.health()
    tasks = _store(request.app).list_all_tasks()
    approvals = _store(request.app).list_approvals()
    router = container.omnirouter
    stats = router.get_stats()
    return {
        "status": health_data.get("status", "operational"),
        "subsystems": health_data.get("subsystems", {}),
        "agents_count": sum(
            getattr(request.app.state.orchestrator, name, None) is not None
            for name in ("planner", "critic", "learning_engine", "skill_registry")
        ),
        "pending_approvals": sum(a["status"] == "pending" for a in approvals),
        "tasks_completed": sum(t["status"] == "completed" for t in tasks),
        "tasks_failed": sum(t["status"] == "failed" for t in tasks),
        "router": {
            "default_model": router.default_model,
            "total_models": len(router.catalog),
            "routed_total": stats.get("routed_total", 0),
        },
        "protocol_version": PROTOCOL_VERSION,
    }


@app.post("/api/v1/tasks")
async def create_task(data: TaskRequest, request: Request):
    task = data.task.strip()
    if not task:
        raise HTTPException(status_code=422, detail="Task must contain non-whitespace characters")
    idempotency_key = request.headers.get("Idempotency-Key")
    if idempotency_key is not None and (not idempotency_key or len(idempotency_key) > 128):
        raise HTTPException(status_code=400, detail="Invalid Idempotency-Key")
    return await _run_task(
        request.app, task, data.payload, session_id=data.session_id, idempotency_key=idempotency_key
    )


@app.get("/api/v1/tasks")
async def list_tasks(request: Request):
    return {"tasks": _store(request.app).list_all_tasks(), "protocol_version": PROTOCOL_VERSION}


@app.get("/api/v1/tasks/{task_id}")
async def get_task(task_id: str, request: Request):
    manager = getattr(request.app.state, "managed_agent_runs", None)
    if manager is not None and task_id.startswith(TASK_PREFIX):
        manager.recover_expired()
    task = _store(request.app).get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@app.post("/api/v1/tasks/{task_id}/feedback")
async def task_feedback(task_id: str, data: TaskFeedback, request: Request):
    """Accept or reject a finished answer as independent training evidence.

    Human judgement is a verifier, not a hidden self-report; the mutation goes
    through the unified invocation gate (capability, audit, optional
    idempotency) before training provenance is changed.
    """
    return await invoke_gated_action(
        "task",
        "feedback",
        {
            "task_id": task_id,
            "passed": data.passed,
            "note": data.note,
        },
        idempotency_key=request.headers.get("Idempotency-Key"),
    )


@app.post("/api/v1/tasks/{task_id}/retry", status_code=202)
async def retry_task(task_id: str, request: Request):
    original = _store(request.app).get_task(task_id)
    if original is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if task_id.startswith(TASK_PREFIX):
        raise HTTPException(status_code=409, detail="Submit the retry through the agent task route")
    if original.get("approval_id"):
        approval = _store(request.app).get_approval(original["approval_id"])
        if not approval or approval["status"] != "approved":
            raise HTTPException(
                status_code=409, detail="Approve the original action before retrying"
            )
    record = _store(request.app).create_task(
        original["session_id"],
        original["task"],
        original["payload"],
        parent_task_id=task_id,
    )
    _store(request.app).add_message(original["session_id"], "user", original["task"], record["id"])
    _schedule(request.app, record["id"])
    return record


@app.get("/api/v1/sessions")
async def list_sessions(request: Request):
    return {"sessions": _store(request.app).list_sessions(), "protocol_version": PROTOCOL_VERSION}


@app.post("/api/v1/sessions", status_code=201)
async def create_session(request: Request, data: SessionCreate | None = None):
    title = (data.title.strip() if data else None) or "Новая задача"
    return _store(request.app).create_session(title)


@app.get("/api/v1/sessions/{session_id}")
async def get_session(session_id: str, request: Request):
    return {
        **_session(request.app, session_id),
        "messages": _store(request.app).list_messages(session_id),
        "tasks": _store(request.app).list_tasks(session_id),
        "protocol_version": PROTOCOL_VERSION,
    }


@app.patch("/api/v1/sessions/{session_id}")
async def update_session(session_id: str, data: SessionUpdate, request: Request):
    updated = _store(request.app).update_session(session_id, data.title.strip())
    if updated is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return updated


@app.delete("/api/v1/sessions/{session_id}")
async def archive_session(session_id: str, request: Request):
    if any(
        t["status"] in {"queued", "running", "cancelling"}
        for t in _store(request.app).list_tasks(session_id)
    ):
        raise HTTPException(
            status_code=409, detail="Wait for active tasks to finish before archiving"
        )
    if not _store(request.app).archive_session(session_id):
        raise HTTPException(status_code=404, detail="Session not found")
    return {"status": "archived", "id": session_id, "protocol_version": PROTOCOL_VERSION}


@app.post("/api/v1/sessions/{session_id}/tasks", status_code=202)
async def submit_session_task(session_id: str, data: TaskRequest, request: Request):
    task = data.task.strip()
    if not task:
        raise HTTPException(status_code=422, detail="Task must contain non-whitespace characters")
    _session(request.app, session_id)
    idempotency_key = request.headers.get("Idempotency-Key")
    if idempotency_key is not None and (not idempotency_key or len(idempotency_key) > 128):
        raise HTTPException(status_code=400, detail="Invalid Idempotency-Key")
    if idempotency_key:
        existing = _store(request.app).find_task_by_idempotency(session_id, idempotency_key)
        if existing is not None:
            if existing.get("task") != task or existing.get("payload") != (data.payload or {}):
                raise HTTPException(
                    status_code=409, detail="Idempotency-Key reused with different request"
                )
            return existing
    record = _store(request.app).create_task(
        session_id, task, data.payload or {}, idempotency_key=idempotency_key
    )
    _store(request.app).add_message(session_id, "user", task, record["id"])
    _schedule(request.app, record["id"])
    return record


@app.get("/api/v1/sessions/{session_id}/events")
async def get_session_events(session_id: str, request: Request, after: int = 0):
    _session(request.app, session_id)
    manager = getattr(request.app.state, "managed_agent_runs", None)
    if manager is not None:
        manager.recover_expired()
    return {
        "events": _store(request.app).list_events(session_id, max(after, 0)),
        "protocol_version": PROTOCOL_VERSION,
    }


def _workspace_root(application: FastAPI) -> Path:
    registry = getattr(application.state.orchestrator, "skill_registry", None)
    for record in getattr(registry, "_registry", {}).values():
        handler = getattr(record, "handler", None)
        root = getattr(handler, "workspace_root", None)
        if root is not None:
            return Path(root).resolve()
    return Path.cwd().resolve()


@app.get("/api/v1/workspace")
async def workspace_info(request: Request):
    root = _workspace_root(request.app)
    return {"root": str(root), "read_only": True, "protocol_version": PROTOCOL_VERSION}


@app.get("/api/v1/workspace/files")
async def list_workspace_files(request: Request, path: str = ""):
    root = _workspace_root(request.app)
    target = Path(path).expanduser()
    if not target.is_absolute():
        target = root / target
    try:
        target = target.resolve(strict=True)
    except OSError as exc:
        raise HTTPException(status_code=404, detail="Folder not found") from exc
    if not target.is_relative_to(root) or not target.is_dir():
        raise HTTPException(status_code=403, detail="Folder is outside the workspace")
    directories, files = [], []
    try:
        for item in sorted(target.iterdir(), key=lambda value: value.name.lower()):
            if item.name.startswith(".") or item.name == "__pycache__":
                continue
            resolved = item.resolve()
            if not resolved.is_relative_to(root):
                continue
            record = {
                "name": item.name,
                "path": str(item.relative_to(root)).replace("\\", "/"),
                "is_directory": item.is_dir(),
            }
            (directories if item.is_dir() else files).append(record)
    except OSError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {
        "path": "" if target == root else str(target.relative_to(root)).replace("\\", "/"),
        "directories": directories[:100],
        "files": files[:250],
        "protocol_version": PROTOCOL_VERSION,
    }


@app.get("/api/v1/approvals")
async def list_approvals(request: Request):
    return {"approvals": _store(request.app).list_approvals(), "protocol_version": PROTOCOL_VERSION}


@app.get("/api/v1/approvals/pending")
async def list_pending_approvals(request: Request):
    pending = [a for a in _store(request.app).list_approvals() if a["status"] == "pending"]
    return {"approvals": pending, "protocol_version": PROTOCOL_VERSION}


@app.post("/api/v1/approvals")
async def create_approval(data: ApprovalRequest, request: Request):
    session_id = _store(request.app).create_session(data.action[:160])["id"]
    task = _store(request.app).create_task(session_id, data.action, data.details or {})
    _store(request.app).update_task(
        task["id"],
        status="approval_required",
        success=False,
        error="Human approval required",
        completed_at=utc_now(),
    )
    return _store(request.app).create_approval(
        _store(request.app).get_task(task["id"]), data.risk_level
    )


async def _decide_approval(approval_id: str, request: Request, approved: bool) -> dict[str, Any]:
    approval = _store(request.app).get_approval(approval_id)
    if approval is None:
        raise HTTPException(status_code=404, detail="Approval not found")
    if approval["status"] != "pending":
        raise HTTPException(status_code=409, detail="Approval has already been decided")
    if approved:
        original = _store(request.app).get_task(approval["task_id"])
        if original is None:
            raise HTTPException(status_code=409, detail="Associated task no longer exists")
        # The decision must be bound to the exact plan the human reviewed.
        # Reject a changed plan before claiming the one-time approval.
        from synapse.core.plan_integrity import PlanIntegrityError, verify_plan_hash

        original_plan = (original.get("result") or {}).get("plan")
        try:
            verify_plan_hash(original_plan, approval.get("plan_hash"))
        except PlanIntegrityError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        # Claim the decision before execution: concurrent requests must not run
        # a privileged action twice.
        if not _store(request.app).decide_approval(approval_id, "approved"):
            raise HTTPException(status_code=409, detail="Approval has already been decided")
        result = await _run_task(
            request.app,
            original["task"],
            original.get("payload"),
            approval_id=approval_id,
            session_id=original["session_id"],
        )
        _store(request.app).link_approval_execution(approval_id, result["id"])
    else:
        if not _store(request.app).decide_approval(approval_id, "rejected"):
            raise HTTPException(status_code=409, detail="Approval has already been decided")
        task = _store(request.app).get_task(approval["task_id"])
        if task:
            _store(request.app).add_message(
                task["session_id"],
                "assistant",
                "Действие отклонено и не будет выполнено.",
                task["id"],
            )
    return _store(request.app).get_approval(approval_id)


@app.post("/api/v1/approvals/{approval_id}/approve")
async def approve_request(approval_id: str, request: Request):
    return await _decide_approval(approval_id, request, True)


@app.post("/api/v1/approvals/{approval_id}/reject")
async def reject_request(approval_id: str, request: Request):
    return await _decide_approval(approval_id, request, False)


@app.get("/api/v1/logs")
async def get_logs(request: Request, limit: int = 100):
    limit = max(1, min(limit, 1000))
    return {"logs": request.app.state.logs[-limit:], "protocol_version": PROTOCOL_VERSION}


@app.post("/api/v1/logs")
async def add_log(log: dict[str, Any], request: Request):
    entry = dict(log)
    entry.update(timestamp=utc_now(), protocol_version=PROTOCOL_VERSION)
    request.app.state.logs.append(entry)
    return entry


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    expected_token = os.getenv("SYNAPSE_API_KEY")
    token = websocket.query_params.get("token")
    if not getattr(websocket.state, "synapse_local_access", False):
        if not expected_token or not token or not secrets.compare_digest(token, expected_token):
            await websocket.close(code=1008, reason="Unauthorized")
            return
    await websocket.accept()
    try:
        while True:
            raw_message = await websocket.receive_text()
            try:
                message = json.loads(raw_message)
            except json.JSONDecodeError:
                await websocket.send_json(
                    {"type": "error", "error": "Invalid JSON", "protocol_version": PROTOCOL_VERSION}
                )
                continue
            await websocket.send_json(
                {"type": "echo", "data": message, "protocol_version": PROTOCOL_VERSION}
            )
    except WebSocketDisconnect:
        return


@app.post("/api/v1/checkpoints/{checkpoint_id}/restore")
async def restore_checkpoint(
    checkpoint_id: str,
    request: Request,
    approval_id: str | None = None,
    idempotency_key: str | None = None,
):
    from synapse.api.gated_action import invoke_gated_action

    return await invoke_gated_action(
        "checkpoint",
        "restore",
        {"checkpoint_id": checkpoint_id},
        idempotency_key=request.headers.get("Idempotency-Key") or idempotency_key,
        approval_id=approval_id,
    )


@app.get("/", response_class=HTMLResponse)
@app.get("/dashboard", response_class=HTMLResponse)
@app.get("/dashboard.html", response_class=HTMLResponse)
async def dashboard():
    return HTMLResponse((TEMPLATES / "dashboard.html").read_text(encoding="utf-8"))


_PAGE_FILES = {"providers", "agents", "settings"}


def _render_page(page_name: str) -> HTMLResponse:
    return HTMLResponse((TEMPLATES / f"{page_name}.html").read_text(encoding="utf-8"))


@app.get("/providers", response_class=HTMLResponse)
async def providers_page():
    return _render_page("providers")


@app.get("/agents", response_class=HTMLResponse)
async def agents_page():
    return _render_page("agents")


@app.get("/settings", response_class=HTMLResponse)
async def settings_page():
    return _render_page("settings")


@app.get("/{page_name}.html", response_class=HTMLResponse)
async def html_page(page_name: str):
    # Legacy URLs stay readable, but navigation now uses the clean paths above.
    if page_name not in _PAGE_FILES:
        raise HTTPException(status_code=404, detail="Page not found")
    return _render_page(page_name)


def create_app(
    orchestrator=None,
    checkpoint_manager=None,
    rollback_manager=None,
    operator_capabilities: list[str] | tuple[str, ...] | None = None,
):
    """Create an isolated API instance for tests and embedded use."""
    from synapse.api.invocation_service import InvocationService
    from synapse.core.invocation import ActionManifest, InvocationRequest
    from synapse.security.capability_manager import CapabilityManager
    from synapse.security.principal import operator_principal

    application = FastAPI(title="Synapse API", version="3.4.1")
    application.state.orchestrator = orchestrator
    application.state.checkpoint_manager = checkpoint_manager
    application.state.rollback_manager = rollback_manager
    application.state.tasks = []
    application.state.approvals = []
    application.state.logs = []

    # The legacy /task route goes through the same gate as the modern one.
    # Capabilities are explicit grants; an empty list means deny, not default.
    legacy_manager = CapabilityManager()
    for capability in (
        ("fs:read", "llm:route") if operator_capabilities is None else operator_capabilities
    ):
        legacy_manager.grant(capability)
    legacy_service = InvocationService(
        capability_manager=legacy_manager,
        workspace_root=Path.cwd(),
        checkpoint_manager=checkpoint_manager,
    )
    legacy_service.register(
        ActionManifest(
            action_type="task",
            action_name="orchestrator.handle",
            required_capabilities=("fs:read", "llm:route"),
            risk_level=1,
            requires_approval=False,
        ),
        lambda request: orchestrator.handle(request.params["request"]),
    )
    application.state.invocation_service = legacy_service

    @application.get("/health")
    async def health():
        return {"status": "healthy", "version": "3.4.1", "protocol_version": PROTOCOL_VERSION}

    @application.get("/metrics")
    async def metrics():
        return {"metrics": {}, "protocol_version": PROTOCOL_VERSION}

    @application.post("/task")
    async def execute_task(data: TaskRequest):
        if orchestrator is None:
            raise HTTPException(status_code=503, detail="No orchestrator configured")
        principal = operator_principal(
            legacy_manager,
            workspace_root=Path.cwd(),
            principal_id="legacy-api",
        )
        result = await legacy_service.invoke(
            InvocationRequest(
                principal=principal,
                action_type="task",
                action_name="orchestrator.handle",
                params={"request": {"task": data.task, "payload": data.payload or {}}},
            )
        )
        if not result.success:
            raise HTTPException(
                status_code=403 if result.status.value in {"denied", "approval_required"} else 400,
                detail={
                    "status": result.status.value,
                    "error": result.error,
                    "invocation_id": result.invocation_id,
                },
            )
        outcome = result.result or {}
        return {
            "status": outcome.get("status", "completed"),
            "success": True,
            "error": outcome.get("error"),
            "result": outcome.get("result", outcome),
            "invocation_receipt": result.receipt,
            "protocol_version": PROTOCOL_VERSION,
        }

    @application.get("/agents")
    async def list_agents():
        return {"agents": [], "protocol_version": PROTOCOL_VERSION}

    @application.post("/checkpoint")
    async def create_checkpoint(data: dict[str, Any]):
        if checkpoint_manager is None:
            raise HTTPException(status_code=503, detail="No checkpoint manager configured")
        # `CheckpointManager.create_checkpoint(state, agent_id, session_id)`
        # requires the state argument. The route used to omit it, so the real
        # manager raised TypeError while a MagicMock hid the defect.
        checkpoint = await _maybe_await(
            checkpoint_manager.create_checkpoint(
                state=data.get("state", {}),
                agent_id=data.get("agent_id", "default"),
                session_id=data.get("session_id", "default"),
            )
        )
        return {
            "checkpoint_id": checkpoint.id if hasattr(checkpoint, "id") else str(checkpoint),
            "protocol_version": PROTOCOL_VERSION,
        }

    @application.post("/rollback")
    async def execute_rollback(data: dict[str, Any]):
        if rollback_manager is None:
            raise HTTPException(status_code=503, detail="No rollback manager configured")
        await _maybe_await(rollback_manager.rollback_to(data.get("checkpoint_id")))
        return {"status": "rolled_back", "protocol_version": PROTOCOL_VERSION}

    @application.get("/cluster/status")
    async def cluster_status():
        return {"status": "operational", "nodes": 1, "protocol_version": PROTOCOL_VERSION}

    return application

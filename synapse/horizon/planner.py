"""Deterministic plan descriptors for gated coding and computer-use actions.

The catalog maps allowed (action_type, action_name) pairs to their existing
execution contract (capabilities/risk/approval metadata). Steps never run here:
the coordinator only stores and advances the plan; actual execution must use
the existing InvocationService manifests.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from synapse.cognition.models import CognitionValidationError
from synapse.cognition.validation import clean_text, validate_json_mapping

PROTOCOL_VERSION = "1.0"

_ACTION_CATALOG: dict[tuple[str, str], dict[str, Any]] = {
    ("computer", "inspect"): {
        "title": "Inspect local computer",
        "capabilities": ("computer:inspect",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("browser", "navigate"): {
        "title": "Navigate browser URL",
        "capabilities": ("browser:navigate",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("browser", "screenshot"): {
        "title": "Capture browser screenshot",
        "capabilities": ("browser:navigate",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("browser", "scrape"): {
        "title": "Scrape browser page text",
        "capabilities": ("browser:navigate",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("browser", "wait"): {
        "title": "Wait for browser page",
        "capabilities": ("browser:navigate",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("browser", "scroll"): {
        "title": "Scroll browser page",
        "capabilities": ("browser:navigate",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("browser", "click"): {
        "title": "Click browser element",
        "capabilities": ("browser:navigate", "browser:automation"),
        "risk_level": 3,
        "requires_approval": True,
    },
    ("browser", "fill"): {
        "title": "Fill browser input",
        "capabilities": ("browser:navigate", "browser:automation"),
        "risk_level": 3,
        "requires_approval": True,
    },
    ("browser", "evaluate"): {
        "title": "Evaluate browser JavaScript",
        "capabilities": ("browser:navigate", "browser:automation"),
        "risk_level": 3,
        "requires_approval": True,
    },
    ("code", "plan_fix"): {
        "title": "Plan coding fix",
        "capabilities": ("code:analyze", "goal:manage"),
        "risk_level": 2,
        "requires_approval": False,
    },
    ("code", "propose_patch"): {
        "title": "Propose coding patch",
        "capabilities": ("code:analyze",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("code", "propose_model_patch"): {
        "title": "Propose model-assisted patch",
        "capabilities": ("code:analyze",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("code", "prepare_disposable"): {
        "title": "Prepare disposable workspace",
        "capabilities": ("code:analyze",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("code", "prepare_transfer"): {
        "title": "Prepare verified transfer",
        "capabilities": ("code:analyze",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("code", "resume"): {
        "title": "Resume approved coding action",
        "capabilities": ("code:analyze",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("code", "run_tests"): {
        "title": "Run verification tests",
        "capabilities": ("code:analyze", "fs:read"),
        "risk_level": 3,
        "requires_approval": True,
    },
    ("code", "verify_fix"): {
        "title": "Verify coding fix and evidence",
        "capabilities": ("code:analyze", "memory:write", "goal:manage"),
        "risk_level": 2,
        "requires_approval": False,
    },
    ("code", "status"): {
        "title": "Check coding task status",
        "capabilities": ("code:analyze",),
        "risk_level": 1,
        "requires_approval": False,
    },
    ("code", "status_list"): {
        "title": "List coding tasks",
        "capabilities": ("code:analyze",),
        "risk_level": 1,
        "requires_approval": False,
    },
}
_STEP_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_ACTION_RE = re.compile(r"^[a-z][a-z0-9_]{1,48}$")
_CAP_RE = re.compile(r"^[a-z][a-z0-9_:.-]{1,80}$")
_URL_RE = re.compile(r"https?://[^\s\"'<>]+")


def action_catalog() -> list[dict[str, Any]]:
    return [
        {
            "action_type": action_type,
            "action_name": action_name,
            "title": spec["title"],
            "required_capabilities": list(spec["capabilities"]),
            "risk_level": spec["risk_level"],
            "requires_approval": spec["requires_approval"],
            "protocol_version": PROTOCOL_VERSION,
        }
        for (action_type, action_name), spec in sorted(_ACTION_CATALOG.items())
    ]


def normalize_step(raw: Mapping[str, Any], index: int) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise CognitionValidationError("each step must be an object")
    action_type = str(raw.get("action_type") or "").strip().lower()
    action_name = str(raw.get("action_name") or "").strip().lower()
    if not _ACTION_RE.fullmatch(action_type) or not _ACTION_RE.fullmatch(action_name):
        raise CognitionValidationError("invalid action_type/action_name")
    spec = _ACTION_CATALOG.get((action_type, action_name))
    if spec is None:
        raise CognitionValidationError(f"unsupported horizon action: {action_type}/{action_name}")
    step_id = clean_text(
        raw.get("step_id") or f"stp_{index + 1:02d}",
        "step_id",
        64,
        required=True,
    )
    if not _STEP_ID_RE.fullmatch(step_id):
        raise CognitionValidationError("invalid step_id")
    title = clean_text(
        raw.get("title") or spec["title"],
        "title",
        200,
        required=True,
    )
    params = validate_json_mapping(
        raw.get("params") or {},
        field=f"steps[{index}].params",
        max_bytes=8 * 1024,
    )
    raw_caps = raw.get("required_capabilities")
    if raw_caps is None:
        caps = list(spec["capabilities"])
    else:
        if isinstance(raw_caps, (str, bytes)) or not isinstance(raw_caps, (list, tuple)):
            raise CognitionValidationError("required_capabilities must be a list")
        caps = []
        for item in raw_caps:
            capability = clean_text(item, "required_capabilities", 80, required=True)
            if not _CAP_RE.fullmatch(capability):
                raise CognitionValidationError("invalid capability name")
            if capability not in caps:
                caps.append(capability)
        if not caps or len(caps) > 16:
            raise CognitionValidationError("required_capabilities must contain 1..16 items")
    risk_raw = raw.get("risk_level")
    if risk_raw is None:
        risk_raw = spec["risk_level"]
    if isinstance(risk_raw, bool) or not isinstance(risk_raw, int):
        raise CognitionValidationError("risk_level must be an integer")
    if not 1 <= risk_raw <= 5:
        raise CognitionValidationError("risk_level must be between 1 and 5")
    risk_level = max(int(spec["risk_level"]), risk_raw)
    requested_approval = raw.get("requires_approval")
    requires_approval = bool(
        spec["requires_approval"] or risk_level >= 3 or bool(requested_approval)
    )
    return {
        "step_id": step_id,
        "title": title,
        "action_type": action_type,
        "action_name": action_name,
        "params": params,
        "required_capabilities": tuple(caps),
        "risk_level": risk_level,
        "requires_approval": requires_approval,
    }


def suggest_steps(
    objective: str,
    *,
    url: str | None = None,
    analysis_id: str | None = None,
    task_id: str | None = None,
    project_id: str | None = None,
) -> list[dict[str, Any]]:
    """Build a safe starter plan (read-only inspect + provided computer/code hints)."""
    objective_text = str(objective or "")
    resolved_url = str(url or "").strip()
    if not resolved_url:
        match = _URL_RE.search(objective_text)
        resolved_url = match.group(0).rstrip(".,);") if match else ""
    steps: list[dict[str, Any]] = [
        {
            "step_id": "inspect",
            "title": "Inspect local computer",
            "action_type": "computer",
            "action_name": "inspect",
            "params": {},
        }
    ]
    if resolved_url:
        steps.extend(
            [
                {
                    "step_id": "browser_navigate",
                    "title": "Open target URL in secure browser",
                    "action_type": "browser",
                    "action_name": "navigate",
                    "params": {"action": "navigate", "url": resolved_url},
                },
                {
                    "step_id": "browser_screenshot",
                    "title": "Capture target page screenshot",
                    "action_type": "browser",
                    "action_name": "screenshot",
                    "params": {"action": "screenshot"},
                },
                {
                    "step_id": "browser_scrape",
                    "title": "Scrape target page text",
                    "action_type": "browser",
                    "action_name": "scrape",
                    "params": {"action": "scrape"},
                },
            ]
        )
    if analysis_id:
        steps.append(
            {
                "step_id": "plan_fix",
                "title": "Plan coding fix from project analysis",
                "action_type": "code",
                "action_name": "plan_fix",
                "params": {"analysis_id": str(analysis_id)},
            }
        )
    if task_id:
        steps.append(
            {
                "step_id": "code_status",
                "title": "Check coding task status",
                "action_type": "code",
                "action_name": "status",
                "params": {"task_id": str(task_id)},
            }
        )
    if project_id:
        steps.append(
            {
                "step_id": "code_status_list",
                "title": "List coding tasks for project",
                "action_type": "code",
                "action_name": "status_list",
                "params": {"project_id": str(project_id)},
            }
        )
    return steps


__all__ = [
    "PROTOCOL_VERSION",
    "action_catalog",
    "normalize_step",
    "suggest_steps",
]

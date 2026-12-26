"""Bridge from Interactive Teaching Sessions to verified Experience records.

Only explanations/materials that carry explicit training usage rights and an
independent verification signal may become experience. Teacher output alone is
never training data.
"""
from __future__ import annotations

from typing import Any

from synapse.experience.store import ExperienceRecord

PROTOCOL_VERSION: str = "1.0"

ALLOWED_RIGHTS = {"synthetic_training_data", "distillation", "training_other_model"}


def session_to_experience_records(
    session: Any,
    *,
    verifier_passed: bool = False,
    verifier_status: str = "inconclusive",
    examination: Any | None = None,
) -> list[ExperienceRecord]:
    """Convert a teaching session into experience records.

    Returns an empty list unless the session explicitly grants training usage
    rights and an independent verifier has passed. When an independent
    examination is supplied it must also pass: assisted performance alone is
    never evidence of an acquired capability.
    """
    rights = getattr(session, "training_usage_rights", "none")
    if rights not in ALLOWED_RIGHTS:
        return []
    if not verifier_passed or verifier_status != "passed":
        return []
    if examination is not None and getattr(examination, "passed", False) is not True:
        return []
    records: list[ExperienceRecord] = []
    for idx, expl in enumerate(getattr(session, "teacher_explanations", []) or []):
        text = expl.get("text") if isinstance(expl, dict) else str(expl)
        if not isinstance(text, str) or not text.strip():
            continue
        objective = ""
        if isinstance(expl, dict):
            objective = str(expl.get("objective") or "").strip()
        if not objective:
            objective = (
                getattr(session, "learning_objective", "")
                or getattr(session, "target_capability", "")
            )
        record = ExperienceRecord(
            task_id=f"teaching:{getattr(session, 'session_id', '')}:{idx}",
            run_id=getattr(session, "session_id", ""),
            session_id=getattr(session, "session_id", ""),
            objective=objective,
            # Keep the task in the training text: two different questions with
            # the same short answer are two different examples. The trainer's
            # assistant-target helper strips the envelope before supervision.
            feedback={
                "training_text": f"User: {objective}\nAssistant: {text.strip()}",
                "teacher_id": getattr(session, "teacher_id", ""),
            },
            execution_success=True,
            verifier_passed=True,
            verifier_status="passed",
            eligibility="eligible",
            provenance={
                "source": "teaching_session",
                "session_id": getattr(session, "session_id", ""),
                "training_usage_rights": rights,
                "privacy_status": getattr(session, "privacy_status", "restricted"),
                "examination_id": getattr(examination, "examination_id", "") if examination else "",
            },
        )
        records.append(record)
    return records
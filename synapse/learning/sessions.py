"""Interactive Teacher-Student learning sessions (Pillar II).

A TeachingSession is the auditable record of one interactive learning
episode: student attempts, teacher explanations, demonstrations, practice
results and independent evidence. It is the provenance boundary between
external teacher output and any training data derived from it.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: str = "1.0"


def _now() -> str:
    return datetime.now(UTC).isoformat()


class SessionStatus(str):
    OPEN = "open"
    COMPLETED = "completed"
    REJECTED = "rejected"
    ABANDONED = "abandoned"


@dataclass
class TeachingSession:
    session_id: str = field(default_factory=lambda: f"ts_{uuid.uuid4().hex}")
    student_model: str = ""
    teacher_id: str = ""
    target_capability: str = ""
    user_development_objective: str = ""
    learning_objective: str = ""
    initial_competence: float | None = None
    student_questions: list[dict[str, Any]] = field(default_factory=list)
    teacher_explanations: list[dict[str, Any]] = field(default_factory=list)
    demonstrations: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    independent_evidence: list[dict[str, Any]] = field(default_factory=list)
    practice_results: list[dict[str, Any]] = field(default_factory=list)
    independent_examination: dict[str, Any] | None = None
    misconceptions: list[str] = field(default_factory=list)
    dataset_candidates: list[str] = field(default_factory=list)
    privacy_status: str = "restricted"
    training_usage_rights: str = "none"
    resource_usage: dict[str, Any] = field(default_factory=dict)
    completion_status: str = SessionStatus.OPEN
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    def add_question(self, question: str, *, author: str = "student") -> None:
        self.student_questions.append({"author": author, "text": question, "at": _now()})
        self.updated_at = _now()

    def add_explanation(self, text: str, *, source: str = "teacher", objective: str = "") -> None:
        entry = {"source": source, "text": text, "at": _now()}
        if objective:
            entry["objective"] = objective
        self.teacher_explanations.append(entry)
        self.updated_at = _now()

    def add_demonstration(
        self, description: str, *, source: str = "teacher", artifacts: list[dict[str, Any]] | None = None
    ) -> None:
        """Record an observed teacher demonstration (actions + artefacts)."""
        self.demonstrations.append({
            "source": source,
            "description": description,
            "artifacts": list(artifacts or []),
            "at": _now(),
        })
        self.updated_at = _now()

    def add_artifact(
        self, name: str, *, path: str = "", content_hash: str = "", kind: str = "artifact"
    ) -> None:
        """Attach a verifiable artefact captured during the session."""
        self.artifacts.append({
            "name": name,
            "path": path,
            "content_hash": content_hash,
            "kind": kind,
            "at": _now(),
        })
        self.updated_at = _now()

    def add_independent_evidence(
        self,
        description: str,
        *,
        source: str,
        passed: bool | None = None,
        status: str = "inconclusive",
    ) -> None:
        """Record evidence produced outside the teacher/student dialogue."""
        self.independent_evidence.append({
            "source": source,
            "description": description,
            "passed": passed,
            "status": status,
            "at": _now(),
        })
        self.updated_at = _now()

    def add_practice_result(
        self,
        task: str,
        *,
        passed: bool,
        score: float | None = None,
        teacher_assisted: bool = False,
        with_tools: bool = False,
        model_only_score: float | None = None,
    ) -> None:
        """Record one practice attempt with its assistance conditions.

        Model-only and assisted results are kept apart so ecosystem gains are
        never attributed to the internal model.
        """
        self.practice_results.append({
            "task": task,
            "passed": bool(passed),
            "score": score,
            "model_only_score": model_only_score,
            "teacher_assisted": bool(teacher_assisted),
            "with_tools": bool(with_tools),
            "at": _now(),
        })
        self.updated_at = _now()

    def note_misconception(self, text: str) -> None:
        if text not in self.misconceptions:
            self.misconceptions.append(text)
        self.updated_at = _now()

    def verification_summary(self) -> dict[str, Any]:
        """Summarise what the session actually demonstrates.

        Teacher explanations are deliberately excluded from the evidence
        count: they are provenance material, not proof of competence.
        """
        independent = [e for e in self.independent_evidence if e.get("passed") is True]
        practice = [r for r in self.practice_results if r.get("passed") is True]
        independent_practice = [
            r for r in practice
            if not r.get("teacher_assisted") and not r.get("with_tools")
        ]
        questions_from_student = [
            q for q in self.student_questions if q.get("author") == "student"
        ]
        return {
            "session_id": self.session_id,
            "explanations": len(self.teacher_explanations),
            "demonstrations": len(self.demonstrations),
            "artifacts": len(self.artifacts),
            "independent_evidence_passed": len(independent),
            "practice_passed": len(practice),
            "independent_practice_passed": len(independent_practice),
            "student_authored_questions": len(questions_from_student),
            "verified": bool(independent) and bool(independent_practice),
        }

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["protocol_version"] = PROTOCOL_VERSION
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TeachingSession":
        payload = dict(data)
        payload.pop("protocol_version", None)
        return cls(**{k: v for k, v in payload.items() if k in cls.__dataclass_fields__})


class TeachingSessionStore:
    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._db: sqlite3.Connection | None = None
        self._lock = threading.RLock()

    def _connect(self) -> sqlite3.Connection:
        if self._db is None:
            if self.db_path != ":memory:":
                Path(self.db_path).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(self.db_path, check_same_thread=False, timeout=30.0)
            self._db.row_factory = sqlite3.Row
            self._db.execute(
                """CREATE TABLE IF NOT EXISTS teaching_sessions (
                    session_id TEXT PRIMARY KEY,
                    student_model TEXT NOT NULL DEFAULT '',
                    teacher_id TEXT NOT NULL DEFAULT '',
                    target_capability TEXT NOT NULL DEFAULT '',
                    completion_status TEXT NOT NULL DEFAULT 'open',
                    updated_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )"""
            )
            self._db.commit()
        return self._db

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None
        import gc
        gc.collect()

    def save(self, session: TeachingSession) -> TeachingSession:
        session.updated_at = _now()
        with self._lock:
            db = self._connect()
            payload = json.dumps(session.to_dict(), ensure_ascii=False, sort_keys=True)
            db.execute(
                """INSERT INTO teaching_sessions(session_id, student_model, teacher_id, target_capability, completion_status, updated_at, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(session_id) DO UPDATE SET
                     student_model=excluded.student_model,
                     teacher_id=excluded.teacher_id,
                     target_capability=excluded.target_capability,
                     completion_status=excluded.completion_status,
                     updated_at=excluded.updated_at,
                     payload_json=excluded.payload_json""",
                (
                    session.session_id,
                    session.student_model,
                    session.teacher_id,
                    session.target_capability,
                    session.completion_status,
                    session.updated_at,
                    payload,
                ),
            )
            db.commit()
            return session

    def get(self, session_id: str) -> TeachingSession | None:
        with self._lock:
            db = self._connect()
            row = db.execute(
                "SELECT payload_json FROM teaching_sessions WHERE session_id=?", (session_id,)
            ).fetchone()
            if row is None:
                return None
            return TeachingSession.from_dict(json.loads(row["payload_json"]))

    def list_sessions(self, limit: int = 100, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            db = self._connect()
            if status:
                rows = db.execute(
                    "SELECT payload_json FROM teaching_sessions WHERE completion_status=? ORDER BY updated_at DESC LIMIT ?",
                    (status, max(1, min(limit, 1000))),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT payload_json FROM teaching_sessions ORDER BY updated_at DESC LIMIT ?",
                    (max(1, min(limit, 1000)),),
                ).fetchall()
            return [json.loads(r["payload_json"]) for r in rows]

    def delete(self, session_id: str) -> bool:
        with self._lock:
            db = self._connect()
            cur = db.execute("DELETE FROM teaching_sessions WHERE session_id=?", (session_id,))
            db.commit()
            return cur.rowcount > 0
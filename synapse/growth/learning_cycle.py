"""Comprehensive learning cycle for user tasks, external teachers and local model.

The cycle reads the existing immutable ``ExperienceStore`` (the single source of
truth for task evidence) and gives the agent one coherent, auditable view of how
it grows:

* every user task answer is classified by origin (external provider teacher,
  local model, grounded self-study), verification source and status;
* verified examples are deduplicated by training identity and turned into a
  deterministic curriculum snapshot that references existing experience
  records instead of copying raw user data;
* the local model can *participate* by attempting unpractised verified examples
  (local practice). Practice outputs are unverified diagnostics only and are
  never auto-promoted to training data;
* a cycle mirrors its summary into durable cognitive memory (stage-0 ACA) and
  reports the existing autonomy training readiness.

Nothing in this module trains weights, activates adapters, bypasses the
promotion gate, or grants capabilities. Real LoRA training remains owned by
``synapse.training.train_lora`` through the existing gated ``AutonomyLoop``.
All writes happen only through gated ``growth/learning_*`` InvocationService
actions; read helpers are side-effect free.
"""

from __future__ import annotations

import inspect
import json
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from synapse.cognition import CognitionScope, CognitiveMemoryStore
from synapse.cognition.validation import (
    canonical_json,
    contains_secret_text,
    sha256_text,
)
from synapse.experience import ExperienceRecord, ExperienceStore
from synapse.experience.store import training_identity, training_text_of

PROTOCOL_VERSION = "1.0"

EXTERNAL_TEACHER = "external_teacher"
LOCAL_MODEL = "local_model"
GROUNDED_SELF_STUDY = "grounded_self_study"
OTHER_ORIGIN = "other"
ORIGINS: tuple[str, ...] = (
    EXTERNAL_TEACHER,
    LOCAL_MODEL,
    GROUNDED_SELF_STUDY,
    OTHER_ORIGIN,
)
STATUSES: tuple[str, ...] = (
    "verified",
    "candidate",
    "rejected",
    "ineligible",
    "privacy_blocked",
)
_LOCAL_PROVIDERS = frozenset({"local_transformers", "ollama"})
_ORIGIN_PRIORITY = {
    EXTERNAL_TEACHER: 0,
    LOCAL_MODEL: 1,
    GROUNDED_SELF_STUDY: 2,
    OTHER_ORIGIN: 3,
}
_STATUS_PRECEDENCE = {
    "ineligible": 0,
    "candidate": 1,
    "verified": 2,
    "privacy_blocked": 3,
    "rejected": 4,
}
_WORD_RE = re.compile(r"[\w-]+", re.UNICODE)
_MAX_CURRICULUM_ITEMS = 500
_MAX_PRACTICE_LIMIT = 10
_MAX_PRACTICE_TOKENS = 2_048
_PRACTICE_EXCERPT = 500


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _preview(text: Any, limit: int = 240) -> str:
    words = " ".join(str(text or "").split())
    if not words:
        return ""
    if contains_secret_text(words):
        return "[redacted: secret-like content]"
    return words[:limit]


def _tokens(text: str) -> set[str]:
    return {token.lower() for token in _WORD_RE.findall(str(text or "")) if len(token) >= 2}


def _reference_response(record: ExperienceRecord) -> str:
    text = training_text_of(record)
    if not text:
        return ""
    marker = "\nAssistant: "
    response = text
    if text.startswith("User: ") and marker in text:
        response = text.split(marker, 1)[1]
    # Managed-agent records append observed action categories after the answer.
    response = response.split("\n\nObserved agent actions: ", 1)[0]
    return response.strip()


def classify_origin(record: ExperienceRecord) -> str:
    """Classify where a task answer came from without trusting the router."""
    provider = str(record.provider or "").strip().lower()
    source = str((record.provenance or {}).get("source") or "").strip().lower()
    if source == "grounded_self_study" or provider == "documentation":
        return GROUNDED_SELF_STUDY
    if provider in _LOCAL_PROVIDERS:
        return LOCAL_MODEL
    if provider:
        return EXTERNAL_TEACHER
    return OTHER_ORIGIN


def verify_status(record: ExperienceRecord) -> str:
    """Return the effective learning status of one experience record."""
    feedback = record.feedback or {}
    human = feedback.get("human_feedback") or {}
    if (
        human.get("passed") is False
        or record.verifier_passed is False
        or record.verifier_status == "failed"
    ):
        return "rejected"
    if record.verified_for_training:
        if (record.privacy or {}).get("allow_training") is False:
            return "privacy_blocked"
        return "verified"
    if record.execution_success and training_text_of(record):
        return "candidate"
    return "ineligible"


def verification_source(record: ExperienceRecord) -> str:
    feedback = record.feedback or {}
    human = feedback.get("human_feedback") or {}
    if human.get("passed") is True:
        return "human_feedback"
    if record.verifier_passed is True and record.verifier_status == "passed":
        return "acceptance_criteria"
    if human.get("passed") is False:
        return "human_rejected"
    if record.verifier_passed is False:
        return "criteria_failed"
    return "none"


def classify_experience(record: ExperienceRecord) -> dict[str, Any]:
    """Return a safe, bounded classification for one experience record."""
    text = training_text_of(record).strip()
    return {
        "example_key": training_identity(record),
        "experience_id": record.experience_id,
        "task_id": record.task_id,
        "objective_preview": _preview(record.objective),
        "origin": classify_origin(record),
        "provider": record.provider,
        "model": record.model,
        "status": verify_status(record),
        "verification_source": verification_source(record),
        "has_training_text": bool(text),
        "training_text_hash": sha256_text(text) if text else None,
        "source": str((record.provenance or {}).get("source") or ""),
        "created_at": record.created_at,
        "verified_for_training": bool(record.verified_for_training),
        "protocol_version": PROTOCOL_VERSION,
    }


def aggregate_examples(records: Iterable[ExperienceRecord]) -> dict[str, dict[str, Any]]:
    """Merge records sharing one training identity; rejected dominates."""
    entries: dict[str, dict[str, Any]] = {}
    for record in records:
        classified = classify_experience(record)
        key = classified["example_key"]
        source = {
            "experience_id": classified["experience_id"],
            "provider": classified["provider"],
            "model": classified["model"],
            "origin": classified["origin"],
            "status": classified["status"],
            "verification_source": classified["verification_source"],
            "task_id": classified["task_id"],
            "objective_preview": classified["objective_preview"],
            "has_training_text": classified["has_training_text"],
            "training_text_hash": classified["training_text_hash"],
            "created_at": classified["created_at"],
        }
        entry = entries.get(key)
        if entry is None:
            entries[key] = {
                "example_key": key,
                "sources": [source],
                "status": classified["status"],
                "origin": classified["origin"],
                "origins": [classified["origin"]],
                "provider": classified["provider"],
                "model": classified["model"],
                "experience_id": classified["experience_id"],
                "reference_experience_id": (
                    classified["experience_id"] if classified["status"] == "verified" else None
                ),
                "task_id": classified["task_id"],
                "objective_preview": classified["objective_preview"],
                "verification_source": classified["verification_source"],
                "has_training_text": classified["has_training_text"],
                "training_text_hash": classified["training_text_hash"],
                "source": classified["source"],
                "created_at": classified["created_at"],
                "updated_at": classified["created_at"],
                "protocol_version": PROTOCOL_VERSION,
            }
            continue
        entry["sources"].append(source)
        if _STATUS_PRECEDENCE[classified["status"]] > _STATUS_PRECEDENCE[entry["status"]]:
            entry["status"] = classified["status"]
        origins = set(entry["origins"])
        origins.add(classified["origin"])
        entry["origins"] = sorted(origins, key=lambda item: (_ORIGIN_PRIORITY.get(item, 99), item))
        entry["origin"] = entry["origins"][0]
        if classified["created_at"] < entry["created_at"]:
            entry["created_at"] = classified["created_at"]
        if classified["created_at"] > entry["updated_at"]:
            entry["updated_at"] = classified["created_at"]
        if not entry["objective_preview"] and classified["objective_preview"]:
            entry["objective_preview"] = classified["objective_preview"]
    for entry in entries.values():
        sources = sorted(
            entry["sources"],
            key=lambda item: (
                0 if item["status"] == "verified" else 1,
                _ORIGIN_PRIORITY.get(item["origin"], 99),
                item["created_at"],
                item["experience_id"],
            ),
        )
        entry["sources"] = sources
        primary = sources[0]
        entry["origin"] = primary["origin"]
        entry["provider"] = primary["provider"]
        entry["model"] = primary["model"]
        entry["experience_id"] = primary["experience_id"]
        entry["task_id"] = primary["task_id"]
        entry["objective_preview"] = primary["objective_preview"] or entry["objective_preview"]
        entry["verification_source"] = next(
            (item["verification_source"] for item in sources if item["status"] == "verified"),
            primary["verification_source"],
        )
        entry["verified_for_training"] = entry["status"] == "verified"
        entry["reference_experience_id"] = next(
            (item["experience_id"] for item in sources if item["status"] == "verified"),
            None,
        )
        entry["origins"] = sorted(
            {item["origin"] for item in sources},
            key=lambda item: (_ORIGIN_PRIORITY.get(item, 99), item),
        )
        entry["origin"] = primary["origin"]
    return entries


def summarize_experiences(records: Iterable[ExperienceRecord]) -> dict[str, Any]:
    """Build a comprehensive, provenance-aware growth scorecard."""
    record_list = list(records)
    entries = aggregate_examples(record_list)
    status_counts = Counter(entry["status"] for entry in entries.values())
    verified = [entry for entry in entries.values() if entry["status"] == "verified"]
    verified_by_origin = Counter(entry["origin"] for entry in verified)
    verification_sources: Counter[str] = Counter()
    providers: dict[str, dict[str, int]] = {}
    models: dict[str, dict[str, int]] = {}
    for record in record_list:
        status = verify_status(record)
        provider = str(record.provider or "unknown")
        provider_row = providers.setdefault(provider, {"records": 0, "verified_records": 0})
        provider_row["records"] += 1
        if status == "verified":
            provider_row["verified_records"] += 1
        model = str(record.model or "unknown")
        model_row = models.setdefault(model, {"records": 0, "verified_records": 0})
        model_row["records"] += 1
        if status == "verified":
            model_row["verified_records"] += 1
        source = verification_source(record)
        if source != "none":
            verification_sources[source] += 1
    latest = max(
        (record.created_at for record in record_list if record.created_at),
        default=None,
    )
    return {
        "records_total": len(record_list),
        "unique_examples": len(entries),
        "verified_examples": len(verified),
        "verified_records": sum(1 for record in record_list if verify_status(record) == "verified"),
        "candidate_examples": status_counts.get("candidate", 0),
        "rejected_examples": status_counts.get("rejected", 0),
        "ineligible_examples": status_counts.get("ineligible", 0),
        "privacy_blocked_examples": status_counts.get("privacy_blocked", 0),
        "verified_by_origin": {origin: verified_by_origin.get(origin, 0) for origin in ORIGINS},
        "external_teacher_verified": verified_by_origin.get(EXTERNAL_TEACHER, 0),
        "local_model_verified": verified_by_origin.get(LOCAL_MODEL, 0),
        "grounded_self_study_verified": verified_by_origin.get(GROUNDED_SELF_STUDY, 0),
        "providers": {key: providers[key] for key in sorted(providers)},
        "models": {key: models[key] for key in sorted(models)},
        "verification_sources": {
            key: verification_sources[key] for key in sorted(verification_sources)
        },
        "latest_record_at": latest,
        "protocol_version": PROTOCOL_VERSION,
    }


def _local_model_resolver(
    preferred_id: str | None = None,
) -> tuple[str | None, Callable[..., Any] | None, str | None]:
    """Return (model_id, runner, error) for an actually downloaded local model."""
    try:
        from synapse.models import get_model_registry

        manifests = [
            manifest
            for manifest in get_model_registry().list()
            if manifest.status == "downloaded"
            and manifest.local_path
            and Path(manifest.local_path).is_dir()
        ]
    except Exception as exc:
        return None, None, f"local_model_registry_error: {exc}"
    if preferred_id:
        manifests = [manifest for manifest in manifests if manifest.model_id == preferred_id]
        if not manifests:
            return None, None, "requested_local_model_not_downloaded"
    if not manifests:
        return None, None, "no_downloaded_local_model"
    manifest = manifests[0]

    def runner(prompt: str, max_new_tokens: int) -> Any:
        from synapse.llm.local_model import get_local_provider

        provider = get_local_provider(manifest.local_path)
        return provider.generate(prompt, max_new_tokens=max_new_tokens)

    return manifest.model_id, runner, None


# Kept under a stable name so tests can inject a local runner without weights.
resolve_local_model = _local_model_resolver


class LearningCycle:
    """Durable learning ledger, curriculum builder and local practice runner."""

    protocol_version: str = PROTOCOL_VERSION

    def __init__(
        self,
        workspace_root: str | Path,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).expanduser().resolve()
        self.db_path = self.workspace_root / ".synapse" / "learning_cycle.sqlite3"
        self._clock = clock or (lambda: datetime.now(UTC))
        self._db: sqlite3.Connection | None = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------
    # Connection / helpers
    # ------------------------------------------------------------------
    def _now_iso(self) -> str:
        value = self._clock()
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()

    def _connect(self) -> sqlite3.Connection:
        if self._db is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._db = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA busy_timeout=30000")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.executescript("""
                CREATE TABLE IF NOT EXISTS learning_examples(
                    example_key TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    provider TEXT,
                    model TEXT,
                    verified INTEGER NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    entry_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_learning_examples_status
                    ON learning_examples(status, origin, last_seen_at);
                CREATE TABLE IF NOT EXISTS learning_curricula(
                    curriculum_id TEXT PRIMARY KEY,
                    content_hash TEXT NOT NULL,
                    item_count INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_learning_curricula_created
                    ON learning_curricula(created_at DESC);
                CREATE TABLE IF NOT EXISTS learning_practice(
                    practice_id TEXT PRIMARY KEY,
                    example_key TEXT NOT NULL,
                    source_experience_id TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    objective_preview TEXT NOT NULL,
                    local_provider TEXT NOT NULL,
                    local_model TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output_excerpt TEXT NOT NULL,
                    output_hash TEXT,
                    output_chars INTEGER NOT NULL,
                    reference_hash TEXT,
                    exact_match INTEGER,
                    token_overlap REAL,
                    verification_status TEXT NOT NULL DEFAULT 'not_evaluated',
                    verification_passed INTEGER,
                    verification_checks_json TEXT NOT NULL DEFAULT '[]',
                    error TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_learning_practice_example
                    ON learning_practice(example_key, created_at DESC);
                CREATE TABLE IF NOT EXISTS learning_cycles(
                    cycle_id TEXT PRIMARY KEY,
                    curriculum_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_learning_cycles_created
                    ON learning_cycles(created_at DESC);
                CREATE TABLE IF NOT EXISTS learning_events(
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_learning_events_created
                    ON learning_events(event_id);
                """)
            practice_columns = {
                row["name"]
                for row in self._db.execute("PRAGMA table_info(learning_practice)").fetchall()
            }
            for column_name, ddl in (
                (
                    "verification_status",
                    "TEXT NOT NULL DEFAULT 'not_evaluated'",
                ),
                ("verification_passed", "INTEGER"),
                (
                    "verification_checks_json",
                    "TEXT NOT NULL DEFAULT '[]'",
                ),
            ):
                if column_name not in practice_columns:
                    self._db.execute(
                        f"ALTER TABLE learning_practice ADD COLUMN " f"{column_name} {ddl}"
                    )
            self._db.commit()
        return self._db

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                self._db.close()
                self._db = None

    def _event(
        self, db: sqlite3.Connection, event_type: str, data: Mapping[str, Any], at: str
    ) -> None:
        db.execute(
            "INSERT INTO learning_events(event_type, data_json, created_at) " "VALUES(?,?,?)",
            (event_type, canonical_json(dict(data)), at),
        )

    # ------------------------------------------------------------------
    # Ledger sync / reads
    # ------------------------------------------------------------------
    def sync(
        self,
        experience_store: ExperienceStore,
        *,
        actor_kind: str = "operator",
        actor_id: str = "",
    ) -> dict[str, Any]:
        records = experience_store.list_records(limit=10000)
        entries = aggregate_examples(records)
        at = self._now_iso()
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                existing_keys = {
                    row["example_key"]
                    for row in db.execute("SELECT example_key FROM learning_examples").fetchall()
                }
                for key, entry in entries.items():
                    db.execute(
                        "INSERT INTO learning_examples("
                        "example_key, status, origin, provider, model, verified, "
                        "last_seen_at, entry_json"
                        ") VALUES(?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(example_key) DO UPDATE SET "
                        "status=excluded.status, origin=excluded.origin, "
                        "provider=excluded.provider, model=excluded.model, "
                        "verified=excluded.verified, last_seen_at=excluded.last_seen_at, "
                        "entry_json=excluded.entry_json",
                        (
                            key,
                            entry["status"],
                            entry["origin"],
                            entry["provider"],
                            entry["model"],
                            int(entry["status"] == "verified"),
                            at,
                            canonical_json(entry),
                        ),
                    )
                summary = summarize_experiences(records)
                summary.update(
                    {
                        "synced_at": at,
                        "example_rows": len(entries),
                        "new_examples": len(set(entries) - existing_keys),
                        "updated_examples": len(set(entries) & existing_keys),
                        "ledger_examples": int(
                            db.execute("SELECT COUNT(*) FROM learning_examples").fetchone()[0]
                        ),
                        "actor_kind": actor_kind,
                        "actor_id": actor_id,
                        "protocol_version": PROTOCOL_VERSION,
                    }
                )
                self._event(db, "examples_synced", summary, at)
                db.commit()
            except Exception:
                db.rollback()
                raise
        return summary

    def list_examples(
        self,
        *,
        status: str | None = None,
        origin: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        if not self.db_path.exists():
            return [], 0
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            status_value = str(status).strip().lower()
            if status_value not in STATUSES:
                raise ValueError(f"unsupported status: {status}")
            clauses.append("status=?")
            params.append(status_value)
        if origin is not None:
            origin_value = str(origin).strip().lower()
            if origin_value not in ORIGINS:
                raise ValueError(f"unsupported origin: {origin}")
            clauses.append("origin=?")
            params.append(origin_value)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._lock:
            db = self._connect()
            total = int(
                # Only fixed predicates are joined. All values are bound.
                db.execute(
                    f"SELECT COUNT(*) FROM learning_examples{where}",  # nosec B608
                    params,
                ).fetchone()[0]
            )
            rows = db.execute(
                # Only fixed predicates are joined. All values are bound.
                f"SELECT entry_json FROM learning_examples{where} "  # nosec B608
                "ORDER BY verified DESC, origin ASC, last_seen_at DESC "
                "LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()
        return [dict(json.loads(row["entry_json"])) for row in rows], total

    def list_curricula(self, *, limit: int = 20) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        if not self.db_path.exists():
            return []
        with self._lock:
            rows = (
                self._connect()
                .execute(
                    "SELECT payload_json FROM learning_curricula "
                    "ORDER BY created_at DESC, curriculum_id DESC LIMIT ?",
                    (limit,),
                )
                .fetchall()
            )
        return [dict(json.loads(row["payload_json"])) for row in rows]

    def list_practice(self, *, limit: int = 20) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 100))
        if not self.db_path.exists():
            return []
        with self._lock:
            rows = (
                self._connect()
                .execute(
                    "SELECT * FROM learning_practice "
                    "ORDER BY created_at DESC, practice_id DESC LIMIT ?",
                    (limit,),
                )
                .fetchall()
            )
        return [self._practice_row(row) for row in rows]

    def list_cycles(self, *, limit: int = 10) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 50))
        if not self.db_path.exists():
            return []
        with self._lock:
            rows = (
                self._connect()
                .execute(
                    "SELECT payload_json FROM learning_cycles "
                    "ORDER BY created_at DESC, cycle_id DESC LIMIT ?",
                    (limit,),
                )
                .fetchall()
            )
        return [dict(json.loads(row["payload_json"])) for row in rows]

    def list_events(self, *, limit: int = 50, after: int = 0) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        after = max(0, int(after))
        if not self.db_path.exists():
            return []
        with self._lock:
            rows = (
                self._connect()
                .execute(
                    "SELECT * FROM learning_events WHERE event_id>? "
                    "ORDER BY event_id ASC LIMIT ?",
                    (after, limit),
                )
                .fetchall()
            )
        return [
            {
                "event_id": row["event_id"],
                "event_type": row["event_type"],
                "data": dict(json.loads(row["data_json"] or "{}")),
                "created_at": row["created_at"],
                "protocol_version": PROTOCOL_VERSION,
            }
            for row in rows
        ]

    def ledger_snapshot(self) -> dict[str, Any]:
        if not self.db_path.exists():
            return {
                "examples": 0,
                "verified_examples": 0,
                "curricula": 0,
                "practice_attempts": 0,
                "cycles": 0,
                "recent_events": [],
                "latest_curriculum": None,
                "latest_cycle": None,
                "recent_practice": [],
                "protocol_version": PROTOCOL_VERSION,
            }
        with self._lock:
            db = self._connect()
            examples = int(db.execute("SELECT COUNT(*) FROM learning_examples").fetchone()[0])
            verified = int(
                db.execute(
                    "SELECT COUNT(*) FROM learning_examples WHERE status='verified'"
                ).fetchone()[0]
            )
            curricula = int(db.execute("SELECT COUNT(*) FROM learning_curricula").fetchone()[0])
            practice = int(db.execute("SELECT COUNT(*) FROM learning_practice").fetchone()[0])
            cycles = int(db.execute("SELECT COUNT(*) FROM learning_cycles").fetchone()[0])
        return {
            "examples": examples,
            "verified_examples": verified,
            "curricula": curricula,
            "practice_attempts": practice,
            "cycles": cycles,
            "recent_events": self.list_events(limit=20),
            "latest_curriculum": next(iter(self.list_curricula(limit=1)), None),
            "latest_cycle": next(iter(self.list_cycles(limit=1)), None),
            "recent_practice": self.list_practice(limit=10),
            "protocol_version": PROTOCOL_VERSION,
        }

    @staticmethod
    def _practice_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "practice_id": row["practice_id"],
            "example_key": row["example_key"],
            "source_experience_id": row["source_experience_id"],
            "origin": row["origin"],
            "objective_preview": row["objective_preview"],
            "local_provider": row["local_provider"],
            "local_model": row["local_model"],
            "status": row["status"],
            "output_excerpt": row["output_excerpt"],
            "output_hash": row["output_hash"],
            "output_chars": int(row["output_chars"]),
            "reference_hash": row["reference_hash"],
            "exact_match": (None if row["exact_match"] is None else bool(row["exact_match"])),
            "token_overlap": row["token_overlap"],
            "verification_status": row["verification_status"],
            "verification_passed": (
                None if row["verification_passed"] is None else bool(row["verification_passed"])
            ),
            "verification_checks": list(json.loads(row["verification_checks_json"] or "[]")),
            "error": row["error"],
            "created_at": row["created_at"],
            "protocol_version": PROTOCOL_VERSION,
        }

    # ------------------------------------------------------------------
    # Curriculum and local practice
    # ------------------------------------------------------------------
    def build_curriculum(
        self,
        experience_store: ExperienceStore,
        *,
        max_items: int = 200,
        actor_kind: str = "operator",
        actor_id: str = "",
    ) -> dict[str, Any]:
        if not isinstance(max_items, int) or isinstance(max_items, bool):
            raise ValueError("max_items must be an integer")
        if not 1 <= max_items <= _MAX_CURRICULUM_ITEMS:
            raise ValueError(f"max_items must be between 1 and {_MAX_CURRICULUM_ITEMS}")
        self.sync(
            experience_store,
            actor_kind=actor_kind,
            actor_id=actor_id,
        )
        records = experience_store.list_records(limit=10000)
        entries = aggregate_examples(records)
        status_counts = Counter(entry["status"] for entry in entries.values())
        eligible = [
            entry
            for entry in entries.values()
            if entry["status"] == "verified"
            and entry.get("reference_experience_id")
            and entry.get("has_training_text")
        ]
        eligible.sort(
            key=lambda entry: (
                _ORIGIN_PRIORITY.get(entry["origin"], 99),
                entry["example_key"],
            )
        )
        selected = eligible[:max_items]
        items = [
            {
                "example_key": entry["example_key"],
                "experience_id": entry["reference_experience_id"],
                "origin": entry["origin"],
                "origins": entry["origins"],
                "provider": entry["provider"],
                "model": entry["model"],
                "objective_preview": entry["objective_preview"],
                "training_text_hash": entry["training_text_hash"],
                "verification_source": entry["verification_source"],
            }
            for entry in selected
        ]
        by_origin = Counter(item["origin"] for item in items)
        excluded = {
            "rejected": status_counts.get("rejected", 0),
            "privacy_blocked": status_counts.get("privacy_blocked", 0),
            "candidate": status_counts.get("candidate", 0),
            "ineligible": status_counts.get("ineligible", 0),
            "over_limit": max(0, len(eligible) - len(selected)),
        }
        content_hash = sha256_text(canonical_json(items))
        curriculum_id = f"cur_{content_hash[:16]}"
        at = self._now_iso()
        payload = {
            "curriculum_id": curriculum_id,
            "content_hash": content_hash,
            "created_at": at,
            "item_count": len(items),
            "eligible_total": len(eligible),
            "by_origin": {origin: by_origin.get(origin, 0) for origin in ORIGINS},
            "excluded": excluded,
            "items": items,
            "trained": False,
            "changes_weights": False,
            "note": (
                "curriculum references verified experience records only; "
                "training still requires the existing gated LoRA/autonomy pipeline"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                existing = db.execute(
                    "SELECT payload_json FROM learning_curricula WHERE curriculum_id=?",
                    (curriculum_id,),
                ).fetchone()
                if existing is not None:
                    stored = dict(json.loads(existing["payload_json"]))
                    stored["created"] = False
                    db.commit()
                    return stored
                db.execute(
                    "INSERT INTO learning_curricula("
                    "curriculum_id, content_hash, item_count, created_at, payload_json"
                    ") VALUES(?,?,?,?,?)",
                    (
                        curriculum_id,
                        content_hash,
                        len(items),
                        at,
                        canonical_json(payload),
                    ),
                )
                self._event(
                    db,
                    "curriculum_built",
                    {
                        "curriculum_id": curriculum_id,
                        "item_count": len(items),
                        "by_origin": payload["by_origin"],
                        "excluded": excluded,
                        "actor_kind": actor_kind,
                        "actor_id": actor_id,
                    },
                    at,
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        payload["created"] = True
        return payload

    async def practice_local(
        self,
        experience_store: ExperienceStore,
        *,
        limit: int = 3,
        max_new_tokens: int = 256,
        source_origin: str = EXTERNAL_TEACHER,
        actor_kind: str = "operator",
        actor_id: str = "",
        runner: Callable[[str], Any] | None = None,
        local_model: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(limit, int) or isinstance(limit, bool):
            raise ValueError("limit must be an integer")
        if not 1 <= limit <= _MAX_PRACTICE_LIMIT:
            raise ValueError(f"limit must be between 1 and {_MAX_PRACTICE_LIMIT}")
        if not isinstance(max_new_tokens, int) or isinstance(max_new_tokens, bool):
            raise ValueError("max_new_tokens must be an integer")
        if not 64 <= max_new_tokens <= _MAX_PRACTICE_TOKENS:
            raise ValueError(f"max_new_tokens must be between 64 and {_MAX_PRACTICE_TOKENS}")
        origin_filter = str(source_origin or "any").strip().lower()
        allowed_filters = (*ORIGINS, "any")
        if origin_filter not in allowed_filters:
            raise ValueError(f"unsupported source_origin: {source_origin}")
        if runner is None:
            model_id, resolved_runner, error = resolve_local_model(local_model)
            if resolved_runner is None:
                at = self._now_iso()
                with self._lock:
                    db = self._connect()
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        self._event(
                            db,
                            "local_practice_blocked",
                            {
                                "reason": error or "no_downloaded_local_model",
                                "actor_kind": actor_kind,
                                "actor_id": actor_id,
                            },
                            at,
                        )
                        db.commit()
                    except Exception:
                        db.rollback()
                        raise
                return {
                    "status": "blocked",
                    "reason": error or "no_downloaded_local_model",
                    "attempted": 0,
                    "completed": 0,
                    "empty": 0,
                    "errors": 0,
                    "practice": [],
                    "local_provider": "local_transformers",
                    "local_model": model_id,
                    "source_origin": origin_filter,
                    "changes_weights": False,
                    "note": (
                        "no local weights were touched; local practice requires "
                        "a downloaded checkpoint or an explicitly injected runner"
                    ),
                    "protocol_version": PROTOCOL_VERSION,
                }
            runner = resolved_runner
            provider_label = "local_transformers"
            model_label = model_id or "local"
        else:
            provider_label = "injected_local_runner"
            model_label = local_model or "injected-local-runner"

        records = experience_store.list_records(limit=10000)
        entries = aggregate_examples(records)
        if origin_filter == "any":
            candidates = [
                entry
                for entry in entries.values()
                if entry["status"] == "verified"
                and entry.get("reference_experience_id")
                and entry.get("has_training_text")
            ]
        else:
            candidates = [
                entry
                for entry in entries.values()
                if entry["status"] == "verified"
                and origin_filter in entry.get("origins", [])
                and entry.get("reference_experience_id")
                and entry.get("has_training_text")
            ]
        candidates.sort(
            key=lambda entry: (
                _ORIGIN_PRIORITY.get(entry["origin"], 99),
                entry["created_at"],
                entry["example_key"],
            )
        )
        with self._lock:
            practiced = {
                row["example_key"]
                for row in self._connect()
                .execute(
                    "SELECT DISTINCT example_key FROM learning_practice " "WHERE status='completed'"
                )
                .fetchall()
            }
        selected = [entry for entry in candidates if entry["example_key"] not in practiced]
        selected = selected[:limit]
        if not selected:
            return {
                "status": "no_candidates",
                "reason": "no_unpracticed_verified_examples",
                "attempted": 0,
                "completed": 0,
                "empty": 0,
                "errors": 0,
                "practice": [],
                "local_provider": provider_label,
                "local_model": model_label,
                "source_origin": origin_filter,
                "changes_weights": False,
                "note": (
                    "all matching verified examples were already practised; "
                    "no training data was changed"
                ),
                "protocol_version": PROTOCOL_VERSION,
            }

        by_id = {record.experience_id: record for record in records}
        attempts: list[dict[str, Any]] = []
        started = time.monotonic()
        for entry in selected:
            reference_id = str(entry["reference_experience_id"])
            record = by_id.get(reference_id)
            at = self._now_iso()
            practice_id = f"prac_{uuid.uuid4().hex[:16]}"
            if record is None:
                attempt = {
                    "practice_id": practice_id,
                    "example_key": entry["example_key"],
                    "source_experience_id": reference_id,
                    "origin": entry["origin"],
                    "objective_preview": entry["objective_preview"],
                    "local_provider": provider_label,
                    "local_model": model_label,
                    "status": "error",
                    "output_excerpt": "",
                    "output_hash": None,
                    "output_chars": 0,
                    "reference_hash": None,
                    "exact_match": None,
                    "token_overlap": None,
                    "verification_status": "not_evaluated",
                    "verification_passed": None,
                    "verification_checks": [],
                    "error": "reference experience record is missing",
                    "created_at": at,
                }
            else:
                objective = str(record.objective or "")
                reference = _reference_response(record)
                reference_hash = sha256_text(reference) if reference else None
                error_text: str | None = None
                output = ""
                try:
                    result = runner(objective, max_new_tokens)
                    if inspect.isawaitable(result):
                        result = await result
                    if isinstance(result, Mapping):
                        if result.get("error") and not result.get("content"):
                            error_text = str(result.get("error"))[:500]
                        output = str(result.get("content") or "")
                    elif isinstance(result, str):
                        output = result
                    else:
                        error_text = "local runner returned an unsupported result"
                except Exception as exc:  # noqa: BLE001 - recorded honestly per item
                    error_text = str(exc)[:500]
                output_text = output.strip()
                if error_text is not None:
                    status = "error"
                elif not output_text:
                    status = "empty"
                else:
                    status = "completed"
                if status == "completed":
                    normalized_output = " ".join(output_text.lower().split())
                    normalized_reference = " ".join(reference.lower().split())
                    exact_match: bool | None = (
                        normalized_output == normalized_reference if reference else None
                    )
                    overlap: float | None = None
                    if reference:
                        out_tokens = _tokens(output_text)
                        ref_tokens = _tokens(reference)
                        union = out_tokens | ref_tokens
                        overlap = (
                            round(len(out_tokens & ref_tokens) / len(union), 4) if union else None
                        )
                    from synapse.experience import verify_task_outcome

                    criteria_payload = dict(record.inputs or {})
                    if (
                        not criteria_payload.get("acceptance_criteria")
                        and not criteria_payload.get("verification")
                        and record.acceptance_criteria
                    ):
                        criteria_payload["acceptance_criteria"] = list(record.acceptance_criteria)
                    verification_status = "no_criteria"
                    verification_passed: bool | None = None
                    verification_checks: list[dict[str, Any]] = []
                    if criteria_payload.get("acceptance_criteria") or criteria_payload.get(
                        "verification"
                    ):
                        verification = verify_task_outcome(
                            criteria_payload,
                            {
                                "action_result": {
                                    "outputs": [
                                        {
                                            "content": output_text,
                                            "provider": provider_label,
                                            "model": model_label,
                                        }
                                    ]
                                }
                            },
                            workspace_root=self.workspace_root,
                        )
                        verification_status = str(verification.get("status") or "not_evaluated")
                        verification_passed = (
                            None
                            if verification.get("passed") is None
                            else bool(verification.get("passed"))
                        )
                        verification_checks = list(verification.get("checks") or [])[:32]
                    attempt = {
                        "practice_id": practice_id,
                        "example_key": entry["example_key"],
                        "source_experience_id": reference_id,
                        "origin": entry["origin"],
                        "objective_preview": entry["objective_preview"],
                        "local_provider": provider_label,
                        "local_model": model_label,
                        "status": "completed",
                        "output_excerpt": _preview(output_text, _PRACTICE_EXCERPT),
                        "output_hash": sha256_text(output_text),
                        "output_chars": len(output_text),
                        "reference_hash": reference_hash,
                        "exact_match": exact_match,
                        "token_overlap": overlap,
                        "verification_status": verification_status,
                        "verification_passed": verification_passed,
                        "verification_checks": verification_checks,
                        "error": None,
                        "created_at": at,
                    }
                else:
                    attempt = {
                        "practice_id": practice_id,
                        "example_key": entry["example_key"],
                        "source_experience_id": reference_id,
                        "origin": entry["origin"],
                        "objective_preview": entry["objective_preview"],
                        "local_provider": provider_label,
                        "local_model": model_label,
                        "status": status,
                        "output_excerpt": "",
                        "output_hash": None,
                        "output_chars": 0,
                        "reference_hash": reference_hash,
                        "exact_match": None,
                        "token_overlap": None,
                        "verification_status": "not_evaluated",
                        "verification_passed": None,
                        "verification_checks": [],
                        "error": error_text
                        or ("local model returned an empty answer" if status == "empty" else None),
                        "created_at": at,
                    }
            attempts.append(attempt)
            with self._lock:
                db = self._connect()
                db.execute("BEGIN IMMEDIATE")
                try:
                    db.execute(
                        "INSERT INTO learning_practice("
                        "practice_id, example_key, source_experience_id, origin, "
                        "objective_preview, local_provider, local_model, status, "
                        "output_excerpt, output_hash, output_chars, reference_hash, "
                        "exact_match, token_overlap, verification_status, "
                        "verification_passed, verification_checks_json, error, "
                        "created_at"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            attempt["practice_id"],
                            attempt["example_key"],
                            attempt["source_experience_id"],
                            attempt["origin"],
                            attempt["objective_preview"],
                            attempt["local_provider"],
                            attempt["local_model"],
                            attempt["status"],
                            attempt["output_excerpt"],
                            attempt["output_hash"],
                            attempt["output_chars"],
                            attempt["reference_hash"],
                            (
                                None
                                if attempt["exact_match"] is None
                                else int(attempt["exact_match"])
                            ),
                            attempt["token_overlap"],
                            attempt["verification_status"],
                            (
                                None
                                if attempt["verification_passed"] is None
                                else int(attempt["verification_passed"])
                            ),
                            canonical_json(attempt["verification_checks"]),
                            attempt["error"],
                            attempt["created_at"],
                        ),
                    )
                    self._event(
                        db,
                        "local_practice_completed",
                        {
                            "practice_id": attempt["practice_id"],
                            "example_key": attempt["example_key"],
                            "status": attempt["status"],
                            "local_model": attempt["local_model"],
                            "exact_match": attempt["exact_match"],
                            "token_overlap": attempt["token_overlap"],
                            "verification_status": attempt["verification_status"],
                            "verification_passed": attempt["verification_passed"],
                            "actor_kind": actor_kind,
                            "actor_id": actor_id,
                        },
                        attempt["created_at"],
                    )
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
        completed = sum(1 for item in attempts if item["status"] == "completed")
        empty = sum(1 for item in attempts if item["status"] == "empty")
        errors = sum(1 for item in attempts if item["status"] == "error")
        criteria_checked = sum(
            1 for item in attempts if item.get("verification_status") in {"passed", "failed"}
        )
        criteria_passed = sum(1 for item in attempts if item.get("verification_passed") is True)
        criteria_failed = sum(1 for item in attempts if item.get("verification_passed") is False)
        return {
            "status": "completed" if completed else ("error" if errors else "empty"),
            "attempted": len(attempts),
            "completed": completed,
            "empty": empty,
            "errors": errors,
            "criteria_checked": criteria_checked,
            "criteria_passed": criteria_passed,
            "criteria_failed": criteria_failed,
            "practice": attempts,
            "local_provider": provider_label,
            "local_model": model_label,
            "source_origin": origin_filter,
            "changes_weights": False,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "note": (
                "local practice uses the source record's acceptance criteria when "
                "present as an independent check, while exact_match/token_overlap "
                "remain secondary diagnostics; outputs are never auto-added to "
                "training data or used to activate an adapter"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }

    # ------------------------------------------------------------------
    # Full cycle and overview
    # ------------------------------------------------------------------
    def run_cycle(
        self,
        experience_store: ExperienceStore,
        *,
        autonomy: Any | None = None,
        memory_store: CognitiveMemoryStore | None = None,
        max_items: int = 200,
        tenant_id: str = "local",
        actor_kind: str = "operator",
        actor_id: str = "",
    ) -> dict[str, Any]:
        sync_report = self.sync(
            experience_store,
            actor_kind=actor_kind,
            actor_id=actor_id,
        )
        curriculum = self.build_curriculum(
            experience_store,
            max_items=max_items,
            actor_kind=actor_kind,
            actor_id=actor_id,
        )
        readiness: dict[str, Any] | None = None
        if autonomy is not None:
            try:
                readiness = dict(autonomy.training_readiness())
            except Exception as exc:  # pragma: no cover - defensive adapter
                readiness = {"ready": False, "blockers": [f"readiness_error:{exc}"]}
        memory_result: dict[str, Any] | None = None
        if memory_store is not None:
            scope = CognitionScope(
                tenant_id=str(tenant_id or "local"),
                workspace_id=str(self.workspace_root),
                user_id=str(actor_id or actor_kind or "local-operator"),
            )
            summary = {
                "curriculum_id": curriculum["curriculum_id"],
                "items": curriculum["item_count"],
                "by_origin": curriculum["by_origin"],
                "excluded": curriculum["excluded"],
                "readiness_ready": (
                    bool(readiness.get("ready")) if readiness is not None else None
                ),
                "blockers": list((readiness or {}).get("blockers") or []),
            }
            content = (
                "Learning cycle summary: "
                f"{curriculum['item_count']} verified examples "
                f"(external={curriculum['by_origin'].get(EXTERNAL_TEACHER, 0)}, "
                f"local={curriculum['by_origin'].get(LOCAL_MODEL, 0)}, "
                f"self_study={curriculum['by_origin'].get(GROUNDED_SELF_STUDY, 0)}). "
                "No weights were trained or activated by this cycle."
            )
            record, created = memory_store.remember(
                scope,
                "episodic",
                content,
                summary="ACA/growth learning cycle summary",
                provenance="growth:learning_cycle",
                source_kind="system",
                source_id=curriculum["curriculum_id"],
                tags=["learning_cycle", "growth", "curriculum"],
                confidence=0.9,
                verification="unverified",
                dedupe_key=f"learning-cycle:{curriculum['curriculum_id']}",
                metadata=summary,
                actor_kind=actor_kind,
                actor_id=actor_id or "learning_cycle",
            )
            memory_result = {
                "memory_id": record.memory_id,
                "created": created,
                "kind": record.kind.value,
            }
        at = self._now_iso()
        cycle_id = f"cyc_{uuid.uuid4().hex[:16]}"
        payload = {
            "cycle_id": cycle_id,
            "created_at": at,
            "sync": sync_report,
            "curriculum_id": curriculum["curriculum_id"],
            "curriculum": curriculum,
            "readiness": readiness,
            "memory": memory_result,
            "trained": False,
            "changes_weights": False,
            "activated": False,
            "note": (
                "cycle prepares verified curriculum data and observability only; "
                "actual LoRA training stays behind the existing gated pipeline"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }
        with self._lock:
            db = self._connect()
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    "INSERT INTO learning_cycles("
                    "cycle_id, curriculum_id, created_at, payload_json"
                    ") VALUES(?,?,?,?)",
                    (
                        cycle_id,
                        curriculum["curriculum_id"],
                        at,
                        canonical_json(payload),
                    ),
                )
                self._event(
                    db,
                    "learning_cycle_completed",
                    {
                        "cycle_id": cycle_id,
                        "curriculum_id": curriculum["curriculum_id"],
                        "items": curriculum["item_count"],
                        "by_origin": curriculum["by_origin"],
                        "trained": False,
                        "actor_kind": actor_kind,
                        "actor_id": actor_id,
                    },
                    at,
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
        return payload

    def overview(
        self,
        experience_store: ExperienceStore,
        *,
        autonomy: Any | None = None,
    ) -> dict[str, Any]:
        records = experience_store.list_records(limit=10000)
        summary = summarize_experiences(records)
        readiness: dict[str, Any] | None = None
        if autonomy is not None:
            try:
                readiness = dict(autonomy.training_readiness())
            except Exception as exc:  # pragma: no cover - defensive adapter
                readiness = {"ready": False, "blockers": [f"readiness_error:{exc}"]}
        return {
            "learning": summary,
            "readiness": readiness,
            "ledger": self.ledger_snapshot(),
            "trained_here": False,
            "changes_weights_here": False,
            "note": (
                "read-only overview of verified task experience from external "
                "providers, the local model and grounded self-study; weights are "
                "changed only by the existing gated training pipeline"
            ),
            "protocol_version": PROTOCOL_VERSION,
        }


__all__ = [
    "EXTERNAL_TEACHER",
    "GROUNDED_SELF_STUDY",
    "LOCAL_MODEL",
    "LearningCycle",
    "ORIGINS",
    "OTHER_ORIGIN",
    "PROTOCOL_VERSION",
    "STATUSES",
    "aggregate_examples",
    "classify_experience",
    "classify_origin",
    "resolve_local_model",
    "summarize_experiences",
    "verification_source",
    "verify_status",
]

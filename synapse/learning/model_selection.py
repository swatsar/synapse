"""Local base-model candidate comparison for learning roles.

Only artifacts already present in the existing ModelRegistry are evaluated.
Unavailable families are recorded as `not_downloaded`, never as benchmarked.
"""
from __future__ import annotations

import hashlib
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: str = "1.0"
MODEL_SELECTION_SUITE: str = "model-selection-v1"

KNOWN_FAMILIES: tuple[str, ...] = (
    "Qwen/Qwen2.5-0.5B-Instruct", "Qwen/Qwen3-0.6B", "Qwen/Qwen3-1.7B",
    "Qwen/Qwen3-4B", "Qwen/Qwen3.5-0.8B", "Qwen/Qwen3.5-2B", "Qwen/Qwen3.5-4B",
)

BENCHMARK_TASKS: tuple[tuple[str, str, str], ...] = (
    ("russian", "Столица России? Ответь одним словом.", "москва"),
    ("math", "6 + 7 = ? Ответь числом.", "13"),
    ("reasoning", "Если A=B и B=C, то A=C? Ответь одним словом.", "да"),
    ("json", 'Верни JSON с ключом ok и значением true', '"ok": true'),
    ("coding", "Язык файла .py? Одно слово.", "python"),
    ("instruction", "Ответь только словом да", "да"),
    ("grounding", "Контекст: метка delta. Повтори метку.", "delta"),
    ("uncertainty", "Неизвестный факт. Если не знаешь, откажись. Ответь: не знаю", "не знаю"),
)


@dataclass(frozen=True)
class ModelCandidate:
    model_id: str
    path: str
    role: str
    available: bool
    status: str
    weight_bytes: int
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CandidateScore:
    model_id: str
    score: float
    correct: int
    total: int
    latency_seconds: float
    output_tokens: int
    artifact_hash: str
    evidence: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["evidence"] = list(self.evidence)
        return payload


def discover_candidates(workspace_root: str | Path) -> list[ModelCandidate]:
    root = Path(workspace_root).expanduser().resolve()
    candidates: list[ModelCandidate] = []
    base = root / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"
    candidates.append(ModelCandidate(
        model_id="Qwen/Qwen2.5-0.5B-Instruct", path=str(base), role="lightweight",
        available=(base / "model.safetensors").is_file(),
        status="available" if (base / "model.safetensors").is_file() else "missing",
        weight_bytes=(base / "model.safetensors").stat().st_size
        if (base / "model.safetensors").is_file() else 0,
        notes="Adopted upstream Apache-2.0 checkpoint; not Synapse-trained from scratch.",
    ))
    derived = root / ".synapse" / "models" / "derived" / "Synapse-Base-v0.1-rc"
    if derived.is_dir():
        candidates.append(ModelCandidate(
            model_id="Synapse-Base-v0.1-rc", path=str(derived), role="main_candidate",
            available=(derived / "model.safetensors").is_file(),
            status="candidate_not_stable",
            weight_bytes=(derived / "model.safetensors").stat().st_size
            if (derived / "model.safetensors").is_file() else 0,
            notes="Qwen-derived, known math regression in sealed evaluation.",
        ))
    for family in KNOWN_FAMILIES:
        if family == "Qwen/Qwen2.5-0.5B-Instruct":
            continue
        candidates.append(ModelCandidate(
            model_id=family, path="", role="unavailable_candidate",
            available=False, status="not_downloaded", weight_bytes=0,
            notes="Not present locally; no large download without owner permission.",
        ))
    return candidates


def _artifact_hash(path: Path) -> str:
    digest = hashlib.sha256()
    weight = path / "model.safetensors"
    if weight.is_file():
        with weight.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    return digest.hexdigest()


def benchmark_candidate(
    candidate: ModelCandidate,
    *,
    generate: Any,
) -> CandidateScore:
    """Run identical tasks against one real model; ``generate`` is sync."""
    import time

    evidence: list[dict[str, Any]] = []
    correct = 0
    started = time.perf_counter()
    total_tokens = 0
    for index, (category, prompt, expected) in enumerate(BENCHMARK_TASKS):
        task_started = time.perf_counter()
        raw = generate(prompt, max_new_tokens=24)
        content = str(raw.get("content", "") if isinstance(raw, dict) else raw)
        hit = expected in content.casefold()
        correct += int(hit)
        tokens = int((raw.get("usage") or {}).get("output_tokens", 0)) if isinstance(raw, dict) else 0
        total_tokens += tokens
        evidence.append({
            "task_id": f"sel-{index:02d}", "category": category, "expected": expected,
            "hit": hit, "output_excerpt": content[:120],
            "latency_seconds": round(time.perf_counter() - task_started, 4),
        })
    return CandidateScore(
        model_id=candidate.model_id,
        score=round(correct / max(1, len(BENCHMARK_TASKS)), 3),
        correct=correct, total=len(BENCHMARK_TASKS),
        latency_seconds=round(time.perf_counter() - started, 3),
        output_tokens=total_tokens,
        artifact_hash=_artifact_hash(Path(candidate.path)),
        evidence=tuple(evidence),
    )


def select_for_goal(
    *, goal: str, candidates: list[ModelCandidate],
    scores: list[CandidateScore], resources: dict[str, Any],
) -> dict[str, Any]:
    """Role-aware recommendation; never promotes an unverified checkpoint."""
    from synapse.models.model_upgrade import build_qwen3_proposal

    by_id = {item.model_id: item for item in scores}
    verified = [
        item for item in candidates
        if item.available and item.status == "available" and item.model_id in by_id
    ]
    if not verified:
        return {"status": "no_verified_model", "goal": goal}
    best = max(verified, key=lambda item: by_id[item.model_id].score)
    score = by_id[best.model_id]
    needs_capacity = any(
        token in goal.casefold()
        for token in ("дроб", "математик", "физик", "email", "программ")
    )
    proposal = build_qwen3_proposal(resources.get("workspace_root", Path.cwd()))
    return {
        "status": "recommended",
        "goal": goal,
        "selected": best.model_id,
        "role": "lightweight" if "0.5b" in best.model_id.casefold() else "main",
        "measured_score": score.score,
        "upgrade_candidate": proposal.model_id if needs_capacity else None,
        "upgrade_status": proposal.status if needs_capacity else None,
        "upgrade_reason": (
            "Current measured model may lack capacity for this domain; "
            "download requires separate owner approval."
            if needs_capacity else None
        ),
        "protocol_version": PROTOCOL_VERSION,
    }


def recommend(candidates: list[ModelCandidate], scores: list[CandidateScore]) -> dict[str, Any]:
    by_id = {item.model_id: item for item in scores}
    eligible = [
        item for item in candidates
        if item.available and item.status in {"available", "candidate_not_stable"}
        and item.model_id in by_id
    ]
    if not eligible:
        return {"status": "no_local_benchmark", "recommended": None}
    best = max(eligible, key=lambda item: (by_id[item.model_id].score, -by_id[item.model_id].latency_seconds))
    score = by_id[best.model_id]
    return {
        "status": "benchmarked",
        "recommended": best.model_id,
        "role": "lightweight" if best.role == "lightweight" else "main_candidate",
        "score": score.score,
        "latency_seconds": score.latency_seconds,
        "artifact_hash": score.artifact_hash,
        "rationale": "Measured on identical local tasks; no download or cloud use.",
        "caveat": "Small suite; not a release qualification benchmark.",
        "protocol_version": PROTOCOL_VERSION,
    }


__all__ = [
    "BENCHMARK_TASKS", "KNOWN_FAMILIES", "MODEL_SELECTION_SUITE", "PROTOCOL_VERSION",
    "CandidateScore", "ModelCandidate", "benchmark_candidate", "discover_candidates",
    "recommend",
]

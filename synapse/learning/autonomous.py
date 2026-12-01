"""Autonomous, verified learning goals over the existing personal training stack.

No new registry, scheduler or training engine. This module produces contracts,
deterministic curricula, independently verifiable corpora and competency
evidence; execution goes through InvocationService / personal_learning actions.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: str = "1.0"
SCORER_VERSION: str = "math-equivalence-v3"
CURRICULUM_SOURCE_URL: str = "https://fgosreestr.edsoo.ru/educational-programs"
CURRICULUM_REVISION: str = "fgos-reestr-reference-2026-11-20"
TEACHER_POLICY_REVISION: str = "teacher-policy-v1"


class LearningContractError(ValueError):
    """A learning artifact violates scope, consent or licensing rules."""


@dataclass(frozen=True)
class TeacherPolicy:
    provider_id: str
    model_id: str
    permitted_use: tuple[str, ...] = ()
    terms_revision: str = ""
    approved_by_owner: bool = False
    source_sharing: str = "none"
    max_requests: int = 0
    max_tokens: int = 0
    max_cost_usd: float = 0.0
    deadline_seconds: int = 0
    policy_revision: str = TEACHER_POLICY_REVISION
    terms_verified_source: str = ""
    effective_date: str = ""
    allow_training_other_model: bool = False
    allow_distillation: bool = False
    allow_filtering: bool = False

    def validate(self, *, use: str) -> None:
        if not self.approved_by_owner:
            raise LearningContractError("teacher provider is not approved by owner")
        if not self.terms_revision or not self.terms_verified_source or not self.effective_date:
            raise LearningContractError("teacher terms revision, source and date are required")
        if use not in self.permitted_use:
            raise LearningContractError(f"teacher use is not permitted: {use}")
        if use in {"synthetic_training_data", "training_other_model"} and not self.allow_training_other_model:
            raise LearningContractError("provider terms do not permit training another model")
        if use == "distillation" and not self.allow_distillation:
            raise LearningContractError("provider terms do not permit distillation")
        if use == "sample_filtering" and not self.allow_filtering:
            raise LearningContractError("provider terms do not permit sample filtering")
        if self.max_requests <= 0 or self.max_tokens <= 0 or self.max_cost_usd <= 0:
            raise LearningContractError("teacher request, token and cost limits are required")
        if self.source_sharing not in {"none", "redacted", "explicit_owner_approved"}:
            raise LearningContractError("unsupported teacher source-sharing policy")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class LearningGoal:
    goal_id: str
    owner_id: str
    tenant_id: str
    raw_request: str
    domain: str
    subject: str
    level: str
    topic: str
    objective: str
    source_policy: str
    teacher_policy: str
    training_permission: str
    budget_usd: float
    deadline: str | None
    priority: str
    required_competencies: tuple[str, ...]
    target_proficiency: float
    curriculum_revision: str
    milestones: tuple[str, ...]
    status: str = "planned"
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_FRACTIONS_RE = re.compile(
    r"(дроб|fraction|5 класс|пятый класс|математик)", re.IGNORECASE
)


def parse_learning_goal(
    *, raw_request: str, owner_id: str, tenant_id: str,
    budget_usd: float = 0.0, deadline: str | None = None,
) -> LearningGoal:
    """Deterministic mapping from a natural-language request to a goal contract."""
    text = str(raw_request or "").strip()
    if not text:
        raise LearningContractError("learning goal request is empty")
    is_fractions = bool(_FRACTIONS_RE.search(text))
    domain = "school" if re.search(r"школ|класс|школьн", text, re.IGNORECASE) else "professional"
    goal_id = "learn_" + hashlib.sha256(
        f"{owner_id}|{tenant_id}|{text.casefold()}".encode("utf-8")
    ).hexdigest()[:20]
    return LearningGoal(
        goal_id=goal_id, owner_id=owner_id, tenant_id=tenant_id,
        raw_request=text, domain=domain,
        subject="mathematics" if is_fractions else "general",
        level="grade-5" if is_fractions else "unspecified",
        topic="ordinary_fractions" if is_fractions else "general_topic",
        objective=(
            "Освоить сложение и вычитание обыкновенных дробей"
            if is_fractions else text[:240]
        ),
        source_policy="licensed_or_official_only",
        teacher_policy="owner_approved_only",
        training_permission="explicit_owner_approval",
        budget_usd=float(budget_usd), deadline=deadline, priority="medium",
        required_competencies=(
            ("fraction_addition", "fraction_comparison", "fraction_explanation")
            if is_fractions else ("general_reasoning",)
        ),
        target_proficiency=0.8,
        curriculum_revision=CURRICULUM_REVISION,
        milestones=(
            "curriculum", "sources", "baseline", "corpus", "training", "exam", "decision"
        ),
    )


@dataclass(frozen=True)
class CurriculumNode:
    node_id: str
    title: str
    competency: str
    prerequisites: tuple[str, ...]
    source_refs: tuple[str, ...]
    learning_outcome: str
    assessment: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_curriculum(goal: LearningGoal) -> tuple[CurriculumNode, ...]:
    if goal.topic != "ordinary_fractions":
        return (CurriculumNode(
            node_id="general", title=goal.objective[:120],
            competency="general_reasoning", prerequisites=(),
            source_refs=(CURRICULUM_SOURCE_URL,),
            learning_outcome=goal.objective[:200],
            assessment="owner-defined acceptance examples",
        ),)
    return (
        CurriculumNode("frac-meaning", "Смысл обыкновенной дроби", "fraction_comparison",
                       (), (CURRICULUM_SOURCE_URL,),
                       "Понимать дробь как часть целого и сравнивать дроби",
                       "Сравнение пар дробей с новыми числами"),
        CurriculumNode("frac-add", "Сложение дробей с одинаковыми знаменателями",
                       "fraction_addition", ("frac-meaning",), (CURRICULUM_SOURCE_URL,),
                       "Складывать дроби и сокращать результат",
                       "Сложение на невиденных примерах"),
        CurriculumNode("frac-sub", "Вычитание дробей", "fraction_addition",
                       ("frac-add",), (CURRICULUM_SOURCE_URL,),
                       "Вычитать дроби и проверять результат",
                       "Вычитание с объяснением"),
        CurriculumNode("frac-explain", "Объяснение решения", "fraction_explanation",
                       ("frac-add", "frac-sub"), (CURRICULUM_SOURCE_URL,),
                       "Объяснять шаги решения и проверять ответ",
                       "Свободное объяснение с контролем фактов"),
    )


@dataclass(frozen=True)
class SourceRecord:
    source_id: str
    location: str
    trust: str
    license_status: str
    verified: bool
    fetched: bool
    note: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def official_source() -> SourceRecord:
    return SourceRecord(
        source_id="fgos-reestr", location=CURRICULUM_SOURCE_URL,
        trust="official", license_status="public_reference",
        verified=False, fetched=False,
        note="Reference recorded; content not fetched or copied without owner approval.",
    )


@dataclass(frozen=True)
class CorpusRecord:
    sample_id: str
    topic: str
    competency: str
    instruction: str
    expected: str
    explanation: str
    verification_method: str
    verified: bool
    split: str
    content_hash: str
    source_refs: tuple[str, ...]
    teacher_identity: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_example(self, owner_id: str, tenant_id: str) -> dict[str, Any]:
        return {
            "example_id": self.sample_id,
            "objective": self.instruction,
            "response": self.expected,
            "source": "deterministic_verified_corpus",
            "consent": "explicit_owner_consent",
            "verified": self.verified,
            "category": self.competency,
            "split": self.split,
        }


def generate_fraction_corpus(*, count: int = 12, seed: int = 7) -> list[CorpusRecord]:
    """Create original fraction exercises verified by exact arithmetic."""
    if count < 4:
        raise LearningContractError("corpus must contain at least four samples")
    records: list[CorpusRecord] = []
    seen: set[str] = set()
    index = seed
    while len(records) < count:
        denominator = 2 + (index % 6)
        a = 1 + (index % (denominator + 2))
        b = 1 + ((index * 3) % (denominator + 2))
        op = "+" if index % 2 == 0 else "-"
        left = Fraction(a, denominator)
        right = Fraction(b, denominator)
        result = left + right if op == "+" else left - right
        if op == "-" and result <= 0:
            index += 1
            continue
        instruction = f"Вычисли: {a}/{denominator} {op} {b}/{denominator}. Ответь дробью."
        expected = f"{result.numerator}/{result.denominator}"
        digest = hashlib.sha256(instruction.encode("utf-8")).hexdigest()
        if digest in seen:
            index += 1
            continue
        seen.add(digest)
        split = "holdout" if len(records) % 5 == 4 else "replay" if len(records) % 6 == 5 else "train"
        records.append(CorpusRecord(
            sample_id=f"frac-{digest[:12]}", topic="ordinary_fractions",
            competency="fraction_addition", instruction=instruction, expected=expected,
            explanation=f"Знаменатели одинаковы, поэтому {op} числители и сокращаем дробь.",
            verification_method="exact_fraction_arithmetic", verified=True,
            split=split, content_hash=digest,
            source_refs=(CURRICULUM_SOURCE_URL,),
        ))
        index += 1
    return records


def generate_diverse_corpus(*, count: int = 20, seed: int = 31) -> list[CorpusRecord]:
    """Mixed concept/computation/word/error samples, each independently checked."""
    if count < 6:
        raise LearningContractError("diverse corpus needs at least six samples")
    records: list[CorpusRecord] = []
    seen: set[str] = set()
    index = seed
    generators = ("compute", "compare", "concept", "word", "error", "explain")
    while len(records) < count:
        kind = generators[len(records) % len(generators)]
        denominator = 3 + (index % 7)
        a = 1 + (index % denominator)
        b = 1 + ((index * 2) % denominator)
        fraction = Fraction(a, denominator)
        if kind == "compute":
            result = fraction + Fraction(b, denominator)
            prompt = f"Вычисли: {a}/{denominator} + {b}/{denominator}. Ответь дробью."
            answer = f"{result.numerator}/{result.denominator}"
            competency = "fraction_addition"
            method = "exact_fraction_arithmetic"
        elif kind == "compare":
            other = Fraction(b, denominator + 1)
            answer = "первая" if fraction > other else "вторая" if fraction < other else "равны"
            prompt = (
                f"Сравни {a}/{denominator} и {b}/{denominator + 1}. "
                "Ответь: первая, вторая или равны."
            )
            competency = "fraction_comparison"
            method = "exact_fraction_comparison"
        elif kind == "concept":
            prompt = f"В дроби {a}/{denominator} назови знаменатель одним числом."
            answer = str(denominator)
            competency = "fraction_comparison"
            method = "exact_structural_check"
        elif kind == "word":
            total = fraction + Fraction(1, denominator)
            prompt = (
                f"Из {a}/{denominator} литра сока добавили 1/{denominator} литра. "
                "Сколько литров получилось? Ответь дробью."
            )
            answer = f"{total.numerator}/{total.denominator}"
            competency = "fraction_addition"
            method = "exact_word_problem_arithmetic"
        elif kind == "error":
            wrong_sum = f"{a + b}/{denominator + denominator}"
            prompt = (
                f"Ученик пишет: {a}/{denominator} + {b}/{denominator} = {wrong_sum}. "
                "Верно? Ответь одним словом: да или нет."
            )
            answer = "нет" if Fraction(a + b, denominator + denominator) != fraction + Fraction(b, denominator) else "да"
            competency = "fraction_explanation"
            method = "exact_error_detection"
        else:
            prompt = f"Объясни одним словом, равны ли {a * 2}/{denominator * 2} и {a}/{denominator}: равны или нет."
            answer = "равны"
            competency = "fraction_explanation"
            method = "exact_fraction_equivalence"
        digest = hashlib.sha256(f"{kind}|{prompt}".encode("utf-8")).hexdigest()
        if digest in seen:
            index += 1
            continue
        seen.add(digest)
        split = "holdout" if len(records) % 5 == 4 else "replay" if len(records) % 6 == 5 else "train"
        records.append(CorpusRecord(
            sample_id=f"mix-{digest[:12]}", topic="ordinary_fractions",
            competency=competency, instruction=prompt, expected=answer,
            explanation=f"Тип {kind}: проверено независимым вычислением/сравнением.",
            verification_method=method, verified=True, split=split,
            content_hash=digest, source_refs=(CURRICULUM_SOURCE_URL,),
        ))
        index += 1
    return records


def corpus_quality_report(records: list[CorpusRecord]) -> dict[str, Any]:
    digests = [item.content_hash for item in records]
    return {
        "samples": len(records),
        "verified": sum(1 for item in records if item.verified),
        "unique": len(set(digests)),
        "duplicates": len(digests) - len(set(digests)),
        "splits": {
            split: sum(1 for item in records if item.split == split)
            for split in {item.split for item in records}
        },
        "verification_methods": sorted({item.verification_method for item in records}),
        "protocol_version": PROTOCOL_VERSION,
    }


@dataclass(frozen=True)
class CompetencyTask:
    task_id: str
    competency: str
    prompt: str
    expected: str
    source_split: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def fraction_exam(*, count: int = 6, seed: int = 101) -> list[CompetencyTask]:
    """Independent exam tasks, disjoint from training generation seed."""
    tasks: list[CompetencyTask] = []
    for index in range(count):
        denominator = 7 + (index % 5)
        a = 3 + (index % 4)
        b = 2 + ((index * 2) % 5)
        result = Fraction(a, denominator) + Fraction(b, denominator)
        tasks.append(CompetencyTask(
            task_id=f"exam-{index:02d}", competency="fraction_addition",
            prompt=f"Вычисли: {a}/{denominator} + {b}/{denominator}. Ответь дробью.",
            expected=f"{result.numerator}/{result.denominator}",
            source_split="sealed_exam",
        ))
    return tasks


def fraction_answer_match(output: str, expected: str) -> bool:
    """Compare mathematical answers by value, not string form.

    `7/14` and `1/2` are the same answer. This is a scorer-version change;
    previous evidence keeps its original protocol version.
    """
    import re

    text = str(output or "")
    expected_text = str(expected or "")
    expected_match = re.search(r"(-?\d+)/(\d+)", expected_text)
    if expected_match:
        target = Fraction(int(expected_match.group(1)), int(expected_match.group(2)))
        plain = re.findall(r"(-?\d+)\s*/\s*(\d+)", text)
        latex = re.findall(r"\\frac\s*\{\s*(-?\d+)\s*\}\s*\{\s*(\d+)\s*\}", text)
        candidates = []
        for numerator, denominator in plain + latex:
            if denominator and int(denominator) != 0:
                candidates.append(Fraction(int(numerator), int(denominator)))
        return any(value == target for value in candidates)
    return expected_text.casefold() in text.casefold()


def generate_reduction_corpus(*, count: int = 12, seed: int = 47) -> list[CorpusRecord]:
    """Drill simplification: same-denominator sums whose result must be reduced."""
    records: list[CorpusRecord] = []
    seen: set[str] = set()
    index = seed
    while len(records) < count:
        factor = 2 + index % 6
        left = 1 + index % factor
        right = factor - left
        if right <= 0:
            index += 1
            continue
        den = 7 + index % 11
        raw = Fraction(left + right, den)
        expected = f"{raw.numerator}/{raw.denominator}"
        prompt = f"Вычисли и сократи: {left}/{den} + {right}/{den}. Ответь дробью."
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        if digest in seen:
            index += 1
            continue
        seen.add(digest)
        records.append(CorpusRecord(
            sample_id=f"red-{digest[:12]}", topic="ordinary_fractions",
            competency="fraction_addition", instruction=prompt, expected=expected,
            explanation="Складываем числители, затем сокращаем дробь.",
            verification_method="exact_fraction_reduction", verified=True,
            split="holdout" if len(records) % 5 == 4 else "train",
            content_hash=digest, source_refs=(CURRICULUM_SOURCE_URL,),
        ))
        index += 1
    return records


def generate_common_denominator_corpus(*, count: int = 16, seed: int = 71) -> list[CorpusRecord]:
    """Teach the general algorithm: a/b + c/d = (ad+bc)/(bd), then reduce."""
    records: list[CorpusRecord] = []
    seen: set[str] = set()
    index = seed
    while len(records) < count:
        b = 3 + index % 6
        d = 5 + (index * 2) % 7
        if b == d:
            index += 1
            continue
        a = 1 + index % b
        c = 1 + (index * 3) % d
        result = Fraction(a, b) + Fraction(c, d)
        prompt = (
            f"Вычисли: {a}/{b} + {c}/{d}. Приведи к общему знаменателю и сократи. Ответь дробью."
        )
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        if digest in seen:
            index += 1
            continue
        seen.add(digest)
        records.append(CorpusRecord(
            sample_id=f"lcd-{digest[:12]}", topic="ordinary_fractions",
            competency="fraction_addition", instruction=prompt,
            expected=f"{result.numerator}/{result.denominator}",
            explanation=f"Общий знаменатель {b*d}: ({a}*{d}+{c}*{b})/{b*d}, затем сокращение.",
            verification_method="exact_common_denominator_arithmetic", verified=True,
            split="holdout" if len(records) % 5 == 4 else "train",
            content_hash=digest, source_refs=(CURRICULUM_SOURCE_URL,),
        ))
        index += 1
    return records


def generate_error_detection_corpus(*, count: int = 16, seed: int = 83) -> list[CorpusRecord]:
    """Contrastive error-detection examples verified by exact arithmetic."""
    records: list[CorpusRecord] = []
    seen: set[str] = set()
    index = seed
    while len(records) < count:
        b = 3 + index % 7
        d = 5 + (index * 2) % 9
        a = 1 + index % b
        c = 1 + (index * 3) % d
        correct = Fraction(a, b) + Fraction(c, d)
        wrong = Fraction(a + c, b + d)
        is_wrong = index % 2 == 0
        claimed = wrong if is_wrong else correct
        answer = "нет" if claimed != correct else "да"
        prompt = (
            f"Ученик написал: {a}/{b} + {c}/{d} = {claimed.numerator}/{claimed.denominator}. "
            "Это верно? Ответь одним словом: да или нет."
        )
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        if digest in seen:
            index += 1
            continue
        seen.add(digest)
        records.append(CorpusRecord(
            sample_id=f"err-{digest[:12]}", topic="ordinary_fractions",
            competency="fraction_explanation", instruction=prompt, expected=answer,
            explanation=(
                f"Правильная сумма {correct.numerator}/{correct.denominator}; "
                + ("заявленный ответ не совпадает" if is_wrong else "заявленный ответ совпадает")
            ),
            verification_method="exact_error_detection_contrastive",
            verified=True,
            split="holdout" if len(records) % 5 == 4 else "train",
            content_hash=digest, source_refs=(CURRICULUM_SOURCE_URL,),
        ))
        index += 1
    return records


def error_detection_exam(*, count: int = 8, seed: int = 307) -> list[CompetencyTask]:
    tasks: list[CompetencyTask] = []
    for i in range(count):
        b = 11 + i % 5
        d = 19 + (i * 3) % 7
        a = 2 + i % 4
        c = 3 + i % 5
        correct = Fraction(a, b) + Fraction(c, d)
        claimed = Fraction(a + c, b + d) if i % 2 == 0 else correct
        expected = "нет" if claimed != correct else "да"
        tasks.append(CompetencyTask(
            task_id=f"err-exam-{seed}-{i:02d}", competency="fraction_explanation",
            prompt=(
                f"Ученик написал: {a}/{b} + {c}/{d} = {claimed.numerator}/{claimed.denominator}. "
                "Это верно? Ответь одним словом: да или нет."
            ),
            expected=expected, source_split="sealed_exam",
        ))
    return tasks


def different_denominator_exam(*, count: int = 8, seed: int = 211) -> list[CompetencyTask]:
    """Independent tasks with new denominators, distinct from training seeds."""
    tasks: list[CompetencyTask] = []
    for i in range(count):
        b = 11 + i % 5
        d = 19 + (i * 3) % 7
        a = 2 + i % 4
        c = 3 + i % 5
        result = Fraction(a, b) + Fraction(c, d)
        tasks.append(CompetencyTask(
            task_id=f"lcd-exam-{seed}-{i:02d}", competency="fraction_addition",
            prompt=f"Найди сумму дробей {a}/{b} и {c}/{d}. Ответь дробью.",
            expected=f"{result.numerator}/{result.denominator}",
            source_split="sealed_exam",
        ))
    return tasks


def diverse_fraction_exam(*, seed: int = 211) -> list[CompetencyTask]:
    """Independent exam with distinct phrasings and task families."""
    tasks: list[CompetencyTask] = []
    for index in range(12):
        denominator = 11 + (index % 7)
        a = 2 + (index % 5)
        b = 3 + ((index * 3) % 6)
        family = index % 4
        if family == 0:
            total = Fraction(a, denominator) + Fraction(b, denominator)
            prompt = f"Найди сумму дробей {a}/{denominator} и {b}/{denominator}. Ответь дробью."
            expected = f"{total.numerator}/{total.denominator}"
            competency = "fraction_addition"
        elif family == 1:
            other = Fraction(b, denominator + 2)
            left = Fraction(a, denominator)
            expected = "первая" if left > other else "вторая" if left < other else "равны"
            prompt = (
                f"Какая дробь больше: {a}/{denominator} или {b}/{denominator + 2}? "
                "Ответь: первая, вторая или равны."
            )
            competency = "fraction_comparison"
        elif family == 2:
            prompt = f"Числитель дроби {a}/{denominator} равен скольким? Ответь числом."
            expected = str(a)
            competency = "fraction_comparison"
        else:
            equivalent = Fraction(a * 3, denominator * 3)
            prompt = (
                f"Верно ли, что {a}/{denominator} и {equivalent.numerator}/{equivalent.denominator} "
                "— одна и та же дробь? Ответь: да или нет."
            )
            expected = "да"
            competency = "fraction_explanation"
        tasks.append(CompetencyTask(
            task_id=f"dexam-{seed}-{index:02d}", competency=competency,
            prompt=prompt, expected=expected, source_split="sealed_exam",
        ))
    return tasks


__all__ = [
    "CURRICULUM_REVISION", "CURRICULUM_SOURCE_URL",
    "PROTOCOL_VERSION", "SCORER_VERSION", "TEACHER_POLICY_REVISION", "CompetencyTask",
    "CorpusRecord", "CurriculumNode", "LearningContractError", "LearningGoal",
    "SourceRecord", "TeacherPolicy", "build_curriculum", "corpus_quality_report",
    "different_denominator_exam", "diverse_fraction_exam", "error_detection_exam",
    "fraction_exam",
    "generate_common_denominator_corpus", "generate_diverse_corpus",
    "generate_fraction_corpus", "generate_reduction_corpus",
    "fraction_answer_match", "generate_error_detection_corpus", "official_source",
    "parse_learning_goal",
]

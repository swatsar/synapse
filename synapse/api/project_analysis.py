"""Grounded, workspace-confined project analysis.

Every claim produced here comes from files that were actually read inside the
caller's workspace. Python is parsed with :mod:`ast` (never executed). The
module keeps deterministic facts and heuristic interpretations separate and
attaches source path, line range, content digest and confidence to each
observation. It is the evidence layer for the gated ``project/analyze`` action.
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROTOCOL_VERSION: str = "1.0"
ANALYSIS_RECIPE_VERSION: str = "1.1.0"

MAX_FILES: int = 400
MAX_DIRECTORIES: int = 200
MAX_FILE_BYTES: int = 256_000
MAX_TOTAL_BYTES: int = 2_000_000
SKIP_DIRECTORIES: frozenset[str] = frozenset({
    ".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache",
    "node_modules", ".synapse", ".idea", ".vscode", "dist", "build",
})
SKIP_FILE_NAMES: frozenset[str] = frozenset({
    ".env", ".env.local", ".env.production", "id_rsa", ".htpasswd",
})
SKIP_FILE_SUFFIXES: frozenset[str] = frozenset({".pem", ".key", ".p12", ".pfx"})
TEXT_SUFFIXES: frozenset[str] = frozenset({
    ".py", ".md", ".txt", ".toml", ".yaml", ".yml", ".json", ".js", ".ts",
    ".tsx", ".jsx", ".rs", ".go", ".java", ".c", ".cpp", ".h", ".sh", ".sql",
    ".html", ".css", ".cfg", ".ini", ".rst",
})
KEY_FILES: tuple[str, ...] = (
    "README.md", "README.rst", "pyproject.toml", "requirements.txt",
    "package.json", "Cargo.toml", "go.mod", "Makefile", "Dockerfile",
)
BUILD_FILES: tuple[str, ...] = (
    "pyproject.toml", "setup.py", "setup.cfg", "requirements.txt",
    "package.json", "Cargo.toml", "go.mod", "Makefile", "Dockerfile",
    "gradlew", "pom.xml",
)
TEST_MARKERS: tuple[str, ...] = ("test_", "tests", "spec_")
CONFIG_SUFFIXES: frozenset[str] = frozenset({".toml", ".yaml", ".yml", ".json", ".ini", ".cfg"})
DOC_SUFFIXES: frozenset[str] = frozenset({".md", ".rst", ".txt"})
CONFIDENCE_FACT: float = 0.95
CONFIDENCE_HEURISTIC: float = 0.65
CONFIDENCE_PARSED: float = 0.90


class ProjectAnalysisDenied(ValueError):
    """Raised when a target escapes the workspace or violates a read limit."""


@dataclass(frozen=True)
class Observation:
    observation_type: str  # fact | parsed | heuristic
    statement: str
    source_path: str
    line_range: str | None = None
    content_digest: str | None = None
    confidence: float = CONFIDENCE_FACT


@dataclass(frozen=True)
class ProjectIssue:
    category: str
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SnapshotFile:
    path: str
    bytes: int
    sha256: str
    suffix: str


def stable_project_id(
    *, tenant_id: str, owner_id: str, workspace_root: str | Path,
    target: str | Path,
) -> str:
    """Portable project identity derived from a workspace-relative path.

    The raw absolute path is never used as a public ID: two machines can host
    the same workspace under different roots and still agree on the identity.
    """
    root = Path(workspace_root).expanduser().resolve()
    relative = Path(target).expanduser().resolve().relative_to(root).as_posix()
    token = hashlib.sha256(
        f"{tenant_id}|{owner_id}|{relative}|{ANALYSIS_RECIPE_VERSION}".encode("utf-8")
    ).hexdigest()[:24]
    return f"proj_{token}"


@dataclass(frozen=True)
class ProjectSnapshot:
    target: str
    digest: str
    files: tuple[SnapshotFile, ...]
    created_at: str
    project_id: str | None = None
    recipe_version: str = ANALYSIS_RECIPE_VERSION
    workspace_path: str = ""
    completeness: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "digest": self.digest,
            "files": [asdict(item) for item in self.files],
            "created_at": self.created_at,
            "project_id": self.project_id,
            "recipe_version": self.recipe_version,
            "workspace_path": self.workspace_path,
            "completeness": self.completeness,
            "protocol_version": PROTOCOL_VERSION,
        }

    @staticmethod
    def from_dict(payload: dict[str, Any]) -> "ProjectSnapshot":
        return ProjectSnapshot(
            target=str(payload["target"]),
            digest=str(payload["digest"]),
            files=tuple(SnapshotFile(**item) for item in payload["files"]),
            created_at=str(payload["created_at"]),
            project_id=payload.get("project_id"),
            recipe_version=str(payload.get("recipe_version") or ANALYSIS_RECIPE_VERSION),
            workspace_path=str(payload.get("workspace_path") or ""),
            completeness=dict(payload.get("completeness") or {}),
        )

    def changes_from(self, previous: "ProjectSnapshot | None") -> dict[str, Any]:
        if previous is None:
            return {"added": [], "removed": [], "modified": [], "first_analysis": True}
        before = {item.path: item.sha256 for item in previous.files}
        after = {item.path: item.sha256 for item in self.files}
        return {
            "added": sorted(set(after) - set(before)),
            "removed": sorted(set(before) - set(after)),
            "modified": sorted(
                name for name in set(before) & set(after) if before[name] != after[name]
            ),
            "first_analysis": False,
        }


@dataclass(frozen=True)
class ProjectSummary:
    root: str
    file_count: int
    directory_count: int
    extensions: dict[str, int]
    files: list[str]
    key_files: list[str]
    test_files: list[str]
    build_system: list[str]
    entry_points: list[dict[str, Any]]
    modules: list[str]
    dependencies: dict[str, list[str]]
    import_edges: list[dict[str, Any]]
    config_files: list[str]
    documentation: list[str]
    observations: list[Observation]
    issues: list[ProjectIssue]
    digest: str
    analysis_confidence: float
    text: str
    completeness: dict[str, Any] = field(default_factory=dict)
    semantic_status: str = "not_requested"
    protocol_version: str = PROTOCOL_VERSION

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["protocol_version"] = PROTOCOL_VERSION
        for item in payload["observations"]:
            item["snapshot_digest"] = self.digest
        return payload

    def entry_points_sources(self) -> list[str]:
        return [str(item["source"]) for item in self.entry_points if item.get("source")]

    def milestones(self) -> list[dict[str, Any]]:
        """Verifiable milestones executed by the gated project/milestone action."""
        return [
            {"id": "structure", "action": "project/milestone", "milestone_kind": "structure",
             "title": "Проверить структуру проекта", "depends_on": [],
             "description": "Подтвердить файлы, каталоги и метафайлы по снимку."},
            {"id": "entry_points", "action": "project/milestone", "milestone_kind": "entry_points",
             "title": "Найти точки входа", "depends_on": ["structure"],
             "description": "Подтвердить точки входа по реальным исходникам."},
            {"id": "tests", "action": "project/milestone", "milestone_kind": "tests",
             "title": "Проверить тесты", "depends_on": ["structure"],
             "description": f"Обнаружено тестовых файлов: {len(self.test_files)}."},
            {"id": "sources", "action": "project/milestone", "milestone_kind": "sources",
             "title": "Проанализировать исходники", "depends_on": ["structure"],
             "description": "Проверить модули и связи по разобранным AST."},
            {"id": "issues", "action": "project/milestone", "milestone_kind": "issues",
             "title": "Проверить найденные проблемы", "depends_on": ["structure"],
             "description": "Подтвердить проблемы, имеющие доказательства в исходниках."},
            {"id": "plan", "action": "project/milestone", "milestone_kind": "plan",
             "title": "Сформировать план улучшений",
             "depends_on": ["structure", "tests", "issues"],
             "description": "Собрать приоритетный план на основе подтверждённых наблюдений."},
        ]


def _inside(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _digest_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _read_bounded(item: Path) -> bytes:
    """Read one file, rejecting symlinks and changes during the read (TOCTOU)."""
    if item.is_symlink():
        raise ProjectAnalysisDenied("refusing to read a symlink")
    before = item.stat()
    if before.st_size > MAX_FILE_BYTES:
        raise ProjectAnalysisDenied("file exceeds the read limit")
    data = item.read_bytes()
    after = item.stat()
    if (
        before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
        or before.st_ino != after.st_ino
    ):
        raise ProjectAnalysisDenied("file changed during analysis")
    return data


def _python_insights(text: str, relative: str) -> tuple[list[dict], list[dict], bool]:
    """Parse Python without executing it. Returns imports, definitions, main guard."""
    tree = ast.parse(text, filename=relative)
    imports: list[dict] = []
    definitions: list[dict] = []
    main_guard = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append({"module": alias.name, "line": node.lineno, "from": None})
        elif isinstance(node, ast.ImportFrom):
            module = "." * int(node.level or 0) + str(node.module or "")
            for alias in node.names:
                imports.append({"module": module, "name": alias.name, "line": node.lineno, "from": relative})
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            end = getattr(node, "end_lineno", node.lineno) or node.lineno
            definitions.append({
                "kind": type(node).__name__.replace("FunctionDef", "function").replace("ClassDef", "class"),
                "name": node.name,
                "lines": f"{node.lineno}-{end}",
            })
        elif isinstance(node, ast.If):
            test = node.test
            if (
                isinstance(test, ast.Compare)
                and isinstance(test.left, ast.Name)
                and test.left.id == "__name__"
            ):
                main_guard = True
    return imports, definitions, main_guard


def _dependencies_for(name: str, target: Path) -> list[str]:
    try:
        if name == "pyproject.toml":
            payload = tomllib.loads((target / name).read_text(encoding="utf-8", errors="replace"))
            project = payload.get("project") or {}
            deps = project.get("dependencies") or []
            scripts = project.get("scripts") or {}
            return [f"script:{key}={value}" for key, value in scripts.items()] + list(deps)
        if name == "package.json":
            payload = json.loads((target / name).read_text(encoding="utf-8", errors="replace"))
            deps = payload.get("dependencies") or {}
            return [f"{key}:{value}" for key, value in deps.items()]
        if name == "requirements.txt":
            return [
                line.strip() for line in (target / name).read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
                if line.strip() and not line.strip().startswith("#")
            ]
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return []
    return []


def analyze_project(
    target: str | Path,
    workspace_root: str | Path,
    *,
    include_git: bool = False,
    project_id: str | None = None,
) -> ProjectSummary:
    """Read a project under ``workspace_root`` and return a grounded summary."""
    root = Path(workspace_root).expanduser().resolve()
    candidate = Path(target).expanduser().resolve()
    if not _inside(candidate, root):
        raise ProjectAnalysisDenied("project target must stay inside the allowed workspace")
    if not candidate.is_dir() or candidate.is_symlink():
        raise ProjectAnalysisDenied("project target is not a real directory")

    files: list[Path] = []
    directories: list[str] = []
    extensions: dict[str, int] = {}
    snapshot_files: list[SnapshotFile] = []
    observations: list[Observation] = []
    todo_hits: list[str] = []
    total_bytes = 0
    imports: list[dict] = []
    definitions: list[dict] = []
    modules: list[str] = []
    entry_points: list[dict] = []
    completeness: dict[str, Any] = {
        "skipped_oversized": 0,
        "skipped_binary": 0,
        "skipped_unreadable": 0,
        "truncated": False,
        "limits": {"max_files": MAX_FILES, "max_file_bytes": MAX_FILE_BYTES,
                   "max_total_bytes": MAX_TOTAL_BYTES},
    }

    for current, dir_names, file_names in os.walk(candidate, followlinks=False):
        base = Path(current)
        dir_names[:] = [
            name for name in dir_names
            if name not in SKIP_DIRECTORIES and not (base / name).is_symlink()
        ]
        relative_dir = base.relative_to(candidate).as_posix()
        if relative_dir != "." and len(directories) < MAX_DIRECTORIES:
            directories.append(relative_dir)
        if (base / "__init__.py").is_file() and relative_dir != ".":
            modules.append(relative_dir.replace("/", "."))
        for name in sorted(file_names):
            if name in SKIP_FILE_NAMES or Path(name).suffix.lower() in SKIP_FILE_SUFFIXES:
                continue
            if len(files) >= MAX_FILES:
                completeness["truncated"] = True
                raise ProjectAnalysisDenied(
                    f"project has more than {MAX_FILES} files; scan is incomplete"
                )
            item = base / name
            if item.is_symlink() or not item.is_file():
                continue
            if not _inside(item, root):
                raise ProjectAnalysisDenied("project contains a path outside the workspace")
            try:
                size = item.stat().st_size
                if size > MAX_FILE_BYTES:
                    completeness["skipped_oversized"] += 1
                    observations.append(Observation(
                        "fact", f"Файл {item.relative_to(candidate).as_posix()} пропущен: слишком большой",
                        item.relative_to(candidate).as_posix(), confidence=CONFIDENCE_FACT,
                    ))
                    continue
                total_bytes += size
                if total_bytes > MAX_TOTAL_BYTES:
                    raise ProjectAnalysisDenied("project text budget exceeded")
                data = _read_bounded(item)
            except OSError as exc:
                completeness["skipped_unreadable"] += 1
                observations.append(Observation(
                    "fact", f"Файл не прочитан: {type(exc).__name__}",
                    item.relative_to(candidate).as_posix(), confidence=CONFIDENCE_FACT,
                ))
                continue
            relative = item.relative_to(candidate).as_posix()
            suffix = item.suffix.lower() or "(no extension)"
            files.append(item)
            extensions[suffix] = extensions.get(suffix, 0) + 1
            snapshot_files.append(SnapshotFile(
                path=relative, bytes=size,
                sha256=hashlib.sha256(data).hexdigest(), suffix=suffix,
            ))
            if suffix not in TEXT_SUFFIXES or b"\x00" in data[:4096]:
                if b"\x00" in data[:4096]:
                    completeness["skipped_binary"] += 1
                continue
            text = data.decode("utf-8", errors="replace")
            if "TODO" in text or "FIXME" in text:
                todo_hits.append(relative)
            if suffix == ".py":
                try:
                    file_imports, file_defs, main_guard = _python_insights(text, relative)
                except SyntaxError as exc:
                    observations.append(Observation(
                        "fact", f"Синтаксическая ошибка Python: {exc.msg}",
                        relative, f"{exc.lineno or 0}", _digest_text(text), CONFIDENCE_PARSED,
                    ))
                    continue
                for record in file_imports:
                    record["source"] = relative
                    imports.append(record)
                for record in file_defs:
                    record["source"] = relative
                    definitions.append(record)
                if main_guard:
                    entry_points.append({"source": relative, "kind": "__main__ guard"})
                    observations.append(Observation(
                        "parsed", f"Точка входа __main__ в {relative}", relative,
                        confidence=CONFIDENCE_PARSED,
                    ))
                if file_defs:
                    observations.append(Observation(
                        "parsed",
                        f"В {relative} определено {len(file_defs)} объектов: "
                        + ", ".join(item["name"] for item in file_defs[:8]),
                        relative,
                        ", ".join(item["lines"] for item in file_defs[:8]),
                        _digest_text(text), CONFIDENCE_PARSED,
                    ))

    relative_files = [item.relative_to(candidate).as_posix() for item in files]
    key_files = [
        name for name in KEY_FILES
        if (candidate / name).is_file() and not (candidate / name).is_symlink()
    ]
    build_system = [
        name for name in BUILD_FILES
        if (candidate / name).is_file() and not (candidate / name).is_symlink()
    ]
    test_files = [
        name for name in relative_files
        if any(marker in Path(name).name for marker in TEST_MARKERS)
    ]
    config_files = [name for name in relative_files if Path(name).suffix.lower() in CONFIG_SUFFIXES]
    documentation = [name for name in relative_files if Path(name).suffix.lower() in DOC_SUFFIXES]
    dependencies = {name: _dependencies_for(name, candidate) for name in key_files}

    local_modules = {module.replace(".", "/") for module in modules}
    import_edges: list[dict] = []
    for record in imports:
        module = str(record.get("module") or "")
        leaf = module.split(".")[0]
        if leaf in local_modules or f"{leaf}/" in {item + "/" for item in local_modules}:
            import_edges.append({
                "source": record["source"],
                "target": module,
                "line": record["line"],
                "confidence": CONFIDENCE_PARSED,
            })

    issues: list[ProjectIssue] = []
    if not key_files:
        issues.append(ProjectIssue(
            "documentation", "Не найден ни один ключевой метафайл проекта (README/pyproject и др.)",
            {"checked": list(KEY_FILES)},
        ))
    if not test_files:
        issues.append(ProjectIssue(
            "testing", "Не найдено тестовых файлов по маркерам test_/tests/spec_",
            {"file_count": len(files)},
        ))
    if todo_hits:
        sample = todo_hits[0]
        issues.append(ProjectIssue(
            "maintenance", f"Найдены маркеры TODO/FIXME в {len(todo_hits)} файлах",
            {"files": todo_hits[:20], "sample_source": sample,
             "observation_type": "heuristic", "confidence": CONFIDENCE_HEURISTIC},
        ))
    for syntax_issue in [item for item in observations if "Синтаксическая ошибка" in item.statement]:
        issues.append(ProjectIssue(
            "correctness", syntax_issue.statement,
            {"source": syntax_issue.source_path, "line_range": syntax_issue.line_range,
             "content_digest": syntax_issue.content_digest, "confidence": CONFIDENCE_PARSED},
        ))

    if include_git:
        head = candidate / ".git" / "HEAD"
        if head.is_file() and not head.is_symlink():
            try:
                ref = head.read_text(encoding="utf-8", errors="replace").strip()
                observations.append(Observation(
                    "fact", f"Git HEAD: {ref[:120]}", ".git/HEAD",
                    _digest_text(ref), CONFIDENCE_FACT,
                ))
            except OSError:
                pass

    workspace_path = candidate.relative_to(root).as_posix()
    digest_payload = {
        "project_id": project_id or workspace_path,
        "workspace_path": workspace_path,
        "recipe_version": ANALYSIS_RECIPE_VERSION,
        "completeness": completeness,
        "files": [asdict(item) for item in snapshot_files],
    }
    snapshot = ProjectSnapshot(
        target=str(candidate),
        digest=hashlib.sha256(
            json.dumps(digest_payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest(),
        files=tuple(snapshot_files),
        created_at=datetime.now(UTC).isoformat(),
        project_id=project_id,
        recipe_version=ANALYSIS_RECIPE_VERSION,
        workspace_path=workspace_path,
        completeness=completeness,
    )
    confidence = min(
        [CONFIDENCE_FACT]
        + [item.confidence for item in observations]
        + [CONFIDENCE_HEURISTIC if issues else CONFIDENCE_FACT]
    )

    lines = [
        f"Проект: {candidate.name}",
        f"Файлов: {len(files)}; каталогов: {len(directories)}.",
        "Типы файлов: " + ", ".join(f"{key}: {value}" for key, value in sorted(extensions.items())),
        "Ключевые файлы: " + (", ".join(key_files) or "не найдены"),
        "Система сборки: " + (", ".join(build_system) or "не определена"),
        "Модули: " + (", ".join(sorted(modules)[:20]) or "не найдены"),
        f"Тестовые файлы: {len(test_files)}.",
        "Точки входа: " + (", ".join(item["source"] for item in entry_points) or "не найдены"),
        f"Снимок: {snapshot.digest[:16]}",
    ]
    if issues:
        lines.append("Потенциальные проблемы (с доказательствами, эвристика):")
        lines.extend(f"- [{item.category}] {item.detail}" for item in issues)
    else:
        lines.append("Потенциальных проблем по базовым эвристикам не обнаружено.")
    lines.append(f"Доверие к анализу: {confidence:.2f} (эвристические выводы не являются доказанными фактами).")

    return ProjectSummary(
        root=str(candidate),
        file_count=len(files),
        directory_count=len(directories),
        extensions=extensions,
        files=relative_files,
        key_files=key_files,
        test_files=test_files,
        build_system=build_system,
        entry_points=entry_points,
        modules=sorted(modules),
        dependencies=dependencies,
        import_edges=import_edges,
        config_files=config_files,
        documentation=documentation,
        observations=observations,
        issues=issues,
        digest=snapshot.digest,
        analysis_confidence=confidence,
        text="\n".join(lines),
        completeness=completeness,
    )


def analyze_with_snapshot(
    target: str | Path, workspace_root: str | Path, *,
    include_git: bool = False, project_id: str | None = None,
) -> tuple[ProjectSummary, ProjectSnapshot]:
    """Return both the semantic summary and its immutable file snapshot."""
    summary = analyze_project(
        target, workspace_root, include_git=include_git, project_id=project_id
    )
    root = Path(workspace_root).expanduser().resolve()
    candidate = Path(target).expanduser().resolve()
    workspace_path = candidate.relative_to(root).as_posix()
    snapshot = ProjectSnapshot(
        target=str(candidate),
        digest=summary.digest,
        files=tuple(
            SnapshotFile(path=name, bytes=0, sha256="", suffix=Path(name).suffix.lower())
            for name in summary.files
        ),
        created_at=datetime.now(UTC).isoformat(),
        project_id=project_id,
        recipe_version=ANALYSIS_RECIPE_VERSION,
        workspace_path=workspace_path,
        completeness=summary.completeness,
    )
    # Recompute real per-file hashes from disk (the summary stores only names).
    for item in snapshot.files:
        path = candidate / item.path
        if path.is_file() and not path.is_symlink():
            data = _read_bounded(path)
            object.__setattr__(item, "sha256", hashlib.sha256(data).hexdigest())
            object.__setattr__(item, "bytes", path.stat().st_size)
    recomputed = hashlib.sha256(
        json.dumps(
            {
                "project_id": project_id or workspace_path,
                "workspace_path": workspace_path,
                "recipe_version": ANALYSIS_RECIPE_VERSION,
                "completeness": summary.completeness,
                "files": [asdict(item) for item in snapshot.files],
            },
            sort_keys=True, ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    if recomputed != snapshot.digest:
        raise ProjectAnalysisDenied("project files changed during analysis")
    return summary, snapshot


__all__ = [
    "CONFIDENCE_FACT",
    "CONFIDENCE_HEURISTIC",
    "MAX_FILES",
    "MAX_FILE_BYTES",
    "PROTOCOL_VERSION",
    "Observation",
    "ProjectAnalysisDenied",
    "ProjectIssue",
    "ProjectSnapshot",
    "ProjectSummary",
    "SnapshotFile",
    "analyze_project",
    "analyze_with_snapshot",
]

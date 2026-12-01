"""Grounded project analysis must read real files and stay confined."""
import pytest

from synapse.api.project_analysis import (
    ProjectAnalysisDenied,
    analyze_project,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def project(tmp_path):
    workspace = tmp_path / "workspace"
    target = workspace / "demo"
    (target / "src").mkdir(parents=True)
    (target / "tests").mkdir()
    (target / "README.md").write_text("# Demo\n", encoding="utf-8")
    (target / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (target / "src" / "main.py").write_text("# TODO: implement\nx = 1\n", encoding="utf-8")
    (target / "tests" / "test_main.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    return workspace, target


def test_summary_is_grounded_in_real_files(project):
    workspace, target = project
    summary = analyze_project(target, workspace)
    assert summary.file_count == 4
    assert summary.key_files == ["README.md", "pyproject.toml"]
    assert any(name.endswith("test_main.py") for name in summary.test_files)
    assert summary.extensions[".py"] == 2
    categories = {issue.category for issue in summary.issues}
    assert categories == {"maintenance"}
    assert "TODO" in summary.text
    assert "Файлов: 4" in summary.text


def test_missing_readme_and_tests_are_reported(project):
    workspace, target = project
    (target / "README.md").unlink()
    (target / "pyproject.toml").unlink()
    (target / "tests" / "test_main.py").unlink()
    summary = analyze_project(target, workspace)
    assert {issue.category for issue in summary.issues} == {"documentation", "testing", "maintenance"}


def test_digest_is_stable_and_milestones_are_verifiable(project):
    workspace, target = project
    first = analyze_project(target, workspace)
    second = analyze_project(target, workspace)
    assert first.digest == second.digest
    milestones = first.milestones()
    ids = [item["id"] for item in milestones]
    assert ids[0] == "structure"
    assert {"entry_points", "tests", "sources", "issues", "plan"} <= set(ids)
    assert len(ids) == len(set(ids))
    assert all(item["action"] == "project/milestone" for item in milestones)
    assert all(item.get("milestone_kind") for item in milestones)
    assert milestones[1]["depends_on"] == ["structure"]


def test_absolute_path_outside_workspace_is_denied(project):
    workspace, _ = project
    outside = workspace.parent / "private"
    outside.mkdir(exist_ok=True)
    with pytest.raises(ProjectAnalysisDenied, match="allowed workspace"):
        analyze_project(outside, workspace)


def test_symlink_escape_is_denied(project):
    workspace, target = project
    outside = workspace.parent / "secret-data"
    outside.mkdir(exist_ok=True)
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    link = target / "linked"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this filesystem")
    summary = analyze_project(target, workspace)
    assert summary.file_count == 4
    assert all("linked" not in name for name in summary.files)
    assert all("secret" not in name for name in summary.files)


def test_path_traversal_is_denied(project):
    workspace, _ = project
    with pytest.raises(ProjectAnalysisDenied):
        analyze_project(workspace.parent, workspace)


def test_binary_and_oversized_files_are_not_parsed(project):
    workspace, target = project
    (target / "blob.bin").write_bytes(b"\x00\x01\x02binary")
    (target / "huge.py").write_bytes(b"x" * 300_000)
    summary = analyze_project(target, workspace)
    assert "blob.bin" in summary.files
    assert all("blob.bin" not in str(item.evidence) for item in summary.issues)
    assert any("слишком большой" in item.statement for item in summary.observations)


def test_read_only_analysis_never_executes_project_code(project):
    workspace, target = project
    sentinel = target / "EXECUTED"
    (target / "evil.py").write_text(
        f"from pathlib import Path\nPath({str(sentinel)!r}).write_text('x')\n",
        encoding="utf-8",
    )
    analyze_project(target, workspace)
    assert not sentinel.exists()


def test_file_change_during_read_is_rejected(project, monkeypatch):
    workspace, target = project
    import synapse.api.project_analysis as module

    def fail(*args, **kwargs):
        raise ProjectAnalysisDenied("file changed during analysis")

    monkeypatch.setattr(module, "_read_bounded", fail)
    with pytest.raises(ProjectAnalysisDenied, match="changed"):
        analyze_project(target, workspace)

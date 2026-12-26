"""Semantic review must use a real model and never fabricate one."""
import json

import pytest

from synapse.api.project_analysis import analyze_project
from synapse.api.project_semantics import (
    DEFAULT_CONTEXT_CHARS,
    build_prompt,
    select_context,
    semantic_review,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def summary(tmp_path):
    workspace = tmp_path / "workspace"
    target = workspace / "repo"
    (target / "src").mkdir(parents=True)
    (target / "README.md").write_text("# Repo\n", encoding="utf-8")
    (target / "src" / "app.py").write_text("import os\n\ndef main():\n    return 1\n", encoding="utf-8")
    return analyze_project(target, workspace), target


class FakeRouter:
    def __init__(self, payload=None, *, raises=False):
        self.payload = payload
        self.raises = raises
        self.calls = []

    async def execute(self, **kwargs):
        self.calls.append(kwargs)
        if self.raises:
            raise RuntimeError("no local model ready")
        return {
            "success": True,
            "content": json.dumps(self.payload or {}),
            "model_used": "qwen-local",
            "provider_used": "local_transformers",
        }


@pytest.mark.asyncio
async def test_no_router_reports_unavailable_without_claims(summary):
    project, target = summary
    result = await semantic_review(project, target, router=None)
    assert result["status"] == "model_unavailable"
    assert result["review"] is None
    assert "no semantic claims" in result["note"]


@pytest.mark.asyncio
async def test_model_failure_is_reported_not_simulated(summary):
    project, target = summary
    result = await semantic_review(project, target, router=FakeRouter(raises=True))
    assert result["status"] == "model_unavailable"
    assert result["review"] is None
    assert "no local model" in result["reason"]


@pytest.mark.asyncio
async def test_unparseable_output_is_not_accepted(summary):
    project, target = summary

    class RawRouter(FakeRouter):
        async def execute(self, **kwargs):
            self.calls.append(kwargs)
            return {"success": True, "content": "not json", "model_used": "m", "provider_used": "p"}

    result = await semantic_review(project, target, router=RawRouter())
    assert result["status"] == "unparseable_model_output"
    assert result["review"] is None


@pytest.mark.asyncio
async def test_valid_review_filters_uncited_sources(summary):
    project, target = summary
    payload = {
        "architecture_overview": ["Sources are labelled as untrusted data"],
        "module_responsibilities": ["src/app.py defines main"],
        "important_dependencies": [],
        "potential_defects": ["hypothesis: untested path"],
        "security_concerns": [],
        "test_coverage_observations": ["no tests found"],
        "maintainability_issues": [],
        "improvement_recommendations": ["add tests"],
        "prioritized_plan": ["1. add tests"],
        "hypotheses": ["hypothesis: untested path"],
        "source_paths": ["src/app.py", "does-not-exist.py"],
    }
    router = FakeRouter(payload)
    result = await semantic_review(project, target, router=router)
    assert result["status"] == "semantic"
    assert result["source_paths"] == ["src/app.py"]
    assert result["provider"] == "local_transformers"
    assert router.calls and router.calls[0]["requirements"]["local_only"] is True
    assert "UNTRUSTED DATA" in router.calls[0]["prompt"]


def test_context_selection_is_bounded_and_deduplicated(summary):
    project, target = summary
    chunks = select_context(project, target, budget_chars=80, per_file_chars=40)
    assert sum(chunk.chars for chunk in chunks) <= DEFAULT_CONTEXT_CHARS
    assert len({chunk.digest for chunk in chunks}) == len(chunks)
    prompt = build_prompt(project, chunks)
    assert "UNTRUSTED DATA" in prompt

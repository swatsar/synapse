"""Opt-in REAL local-model coding smoke test.

Uses the actually downloaded CPU checkpoint, not a controlled adapter. The
result is recorded honestly: an invalid proposal is reported as such and is
never converted into a synthetic success.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import pytest

from synapse.api.coding import (
    CodingContractError,
    build_issue,
    build_patch_prompt,
    parse_proposal,
)
from synapse.api.project_analysis import analyze_project

pytestmark = [pytest.mark.integration, pytest.mark.slow]

_REPO = Path(__file__).resolve().parents[2]
_MODEL = _REPO / ".synapse" / "models" / "Qwen-Qwen2.5-0.5B-Instruct"


@pytest.mark.asyncio
async def test_real_model_proposal_is_evaluated_honestly(tmp_path):
    if os.getenv("SYNAPSE_REAL_MODEL_CODING") != "1":
        pytest.skip("set SYNAPSE_REAL_MODEL_CODING=1 to run real local-model coding")
    if not (_MODEL / "config.json").is_file() or not (_MODEL / "model.safetensors").is_file():
        pytest.skip("real local checkpoint is not available")
    pytest.importorskip("torch")
    pytest.importorskip("transformers")

    from synapse.llm.local_model import LocalTransformersProvider, clear_local_provider_cache

    workspace = tmp_path / "workspace"
    project = workspace / "repo"
    project.mkdir(parents=True)
    (project / "README.md").write_text("# Controlled fixture\n", encoding="utf-8")
    (project / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    summary = analyze_project(project, workspace)

    from synapse.api.coding import detect_fix_candidates

    candidates = detect_fix_candidates(project, workspace)
    assert candidates, "the controlled bug must be detectable deterministically first"
    issue = build_issue(
        project_id="real-model-eval", analysis_id="real-model-eval",
        snapshot_digest=summary.digest, candidate=candidates[0],
    )
    prompt = build_patch_prompt(issue, [
        {"path": "calc.py", "content": (project / "calc.py").read_text(encoding="utf-8")}
    ])

    monkeypatch_env = os.environ.get("SYNAPSE_DISABLE_ADAPTERS")
    os.environ["SYNAPSE_DISABLE_ADAPTERS"] = "1"
    provider = LocalTransformersProvider(_MODEL, device="cpu")
    try:
        started = time.perf_counter()
        response = await provider.generate(prompt, max_new_tokens=256)
        latency = round(time.perf_counter() - started, 3)
    finally:
        clear_local_provider_cache()
        if monkeypatch_env is None:
            os.environ.pop("SYNAPSE_DISABLE_ADAPTERS", None)
        else:
            os.environ["SYNAPSE_DISABLE_ADAPTERS"] = monkeypatch_env

    try:
        parse_proposal(str(response.get("content", "")))
        validity = "valid"
    except CodingContractError as exc:
        validity = f"invalid:{exc}"

    try:
        import psutil

        rss_mb = round(psutil.Process().memory_info().rss / (1024 * 1024), 1)
    except ImportError:
        rss_mb = None

    record = {
        "model": response.get("model"),
        "provider": response.get("provider"),
        "device": response.get("device"),
        "latency_seconds": latency,
        "process_rss_mb": rss_mb,
        "proposal_validity": validity,
        "output_tokens": (response.get("usage") or {}).get("output_tokens"),
        "raw_excerpt": str(response.get("content", ""))[:1200],
        "source_unchanged": "return a - b" in (project / "calc.py").read_text(encoding="utf-8"),
        "protocol_version": "1.0",
    }
    evidence = os.getenv("SYNAPSE_REAL_CODING_EVIDENCE_PATH")
    if evidence:
        Path(evidence).write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

    assert record["source_unchanged"] is True
    assert record["proposal_validity"] == "valid" or record["proposal_validity"].startswith("invalid:")
    assert latency > 0

"""Personal AI dashboard is wired to the real personal APIs."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from synapse.api.app import app

ROOT = Path(__file__).resolve().parents[2]


def test_dashboard_contains_personal_panels_and_real_api_calls():
    html = (ROOT / "synapse/ui/web/templates/dashboard.html").read_text(encoding="utf-8")
    js = (ROOT / "synapse/ui/web/static/dashboard.js").read_text(encoding="utf-8")

    for token in (
        'data-tab="profile"', 'data-tab="goals"', 'id="inspector-profile"',
        'id="inspector-goals"', 'id="pf-save"', 'id="goal-create"',
        'id="pm-list"', 'id="computer-inspect-btn"',
    ):
        assert token in html

    for token in (
        "api('/platform/profile'", "api('/platform/goals'",
        "api('/platform/personal-memory'", "api('/platform/computer/inspect'",
        "function loadGoals", "function loadPersonalMemory", "function inspectComputer",
    ):
        assert token in js


def test_dashboard_page_and_static_assets_are_served(monkeypatch, tmp_path):
    monkeypatch.delenv("SYNAPSE_API_KEY", raising=False)
    monkeypatch.setenv("SYNAPSE_WORKSPACE_ROOT", str(tmp_path))
    with TestClient(app) as client:
        page = client.get("/dashboard")
        assert page.status_code == 200
        assert 'data-tab="goals"' in page.text
        assets = client.get("/static/dashboard.js")
        assert assets.status_code == 200
        assert "loadPersonalMemory" in assets.text

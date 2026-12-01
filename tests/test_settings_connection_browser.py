"""Opt-in Edge regression for the Settings API-key onboarding flow.

Run with ``SYNAPSE_RUN_EDGE_TESTS=1 pytest tests/test_settings_connection_browser.py``.

No server, install or network is needed: browser requests are answered by an
in-process, lifespan-off TestClient around the real ``synapse.api.app.app``,
so its real auth middleware decides 401/200 for the protected routes. Only
runtime-dependent, unrelated panels receive inert data.
"""
import json
import os
import secrets
from collections import defaultdict
from urllib.parse import urlsplit

import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("SYNAPSE_RUN_EDGE_TESTS") != "1",
    reason="Set SYNAPSE_RUN_EDGE_TESTS=1 to run the real Edge regression",
)

if os.getenv("SYNAPSE_RUN_EDGE_TESTS") == "1":
    from fastapi.testclient import TestClient
    from playwright.sync_api import expect, sync_playwright

    import synapse.api.routes.integrations as integrations
    from synapse.api.app import app

ORIGIN = "http://synapse.test"
RUNTIME = "/api/v1/runtime-info"
OPENCODE = "/api/v1/integrations/opencode"
KEY_BUTTON = "Перейти к полю ключа"
INERT_OPENCODE = {
    "status": "not_found", "cli": None, "catalog_source": "opencode_cli",
    "models": [], "agents": [], "quota": {"exhausted": False},
    "preferred_model": None, "last_error": None,
}


@pytest.fixture
def app_client(monkeypatch):
    key = "synapse-test-" + secrets.token_hex(12)
    monkeypatch.setenv("SYNAPSE_API_KEY", key)
    # The status route stays real (auth middleware included); only its
    # runtime-dependent payload is inert.
    monkeypatch.setattr(integrations, "_opencode_payload", lambda: dict(INERT_OPENCODE))
    app.state.rate_limiter.reset()
    client = TestClient(app)  # no ``with``: lifespan must stay off
    try:
        yield key, client
    finally:
        client.close()
        app.state.rate_limiter.reset()


def _serve(page, client, real):
    origin = urlsplit(ORIGIN).netloc
    inert = {
        "/api/v1/runtime-config": {"values": {}, "revision": 0},
        "/api/v1/runtime-config/models": {"models": []},
        "/api/v1/integrations/agents": {"agents": []},
        "/api/v1/replication/status": {"status": "inert", "description": "", "directory": ""},
        "/api/v1/replication/bundles": {"bundles": []},
        "/api/v1/training/snapshots": {"snapshots": []},
        "/api/v1/settings/system": {"settings": {}},
        "/api/v1/settings/security": {"settings": {}},
        "/api/v1/settings/memory": {"settings": {}},
        "/api/v1/settings/connectors": {"settings": {}},
        "/api/v1/settings/backups": {"backups": []},
    }
    proxied = {"/settings", RUNTIME, OPENCODE}

    def handle(route):
        request = route.request
        parsed = urlsplit(request.url)
        if parsed.netloc != origin:
            route.abort()
            return
        path = parsed.path
        if path in inert:
            route.fulfill(status=200, content_type="application/json", body=json.dumps(inert[path]))
            return
        if path != "/settings" and not path.startswith("/static/") and path not in proxied:
            route.abort()
            return
        headers = {
            name: value for name, value in request.headers.items()
            if name.lower() not in {"host", "content-length", "accept-encoding", "connection"}
        }
        try:
            response = client.request(
                request.method,
                path + ("?" + parsed.query if parsed.query else ""),
                headers=headers,
                content=request.post_data,
            )
        except Exception:
            route.abort()
            return
        real[path].append(response.status_code)
        # Preserve the app's real CSP (and other) headers on the served page.
        response_headers = {
            name: value for name, value in response.headers.items()
            if name.lower() not in {"content-encoding", "content-length", "transfer-encoding", "connection"}
        }
        route.fulfill(status=response.status_code, headers=response_headers, body=response.content)

    page.route("**/*", handle)


@pytest.mark.parametrize("activation", ["click", "enter"])
def test_settings_key_button_reveals_and_focuses_field(activation, app_client):
    key, client = app_client
    real = defaultdict(list)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="msedge",
            headless=True,
            args=["--disable-background-networking", "--disable-component-update", "--no-first-run"],
            proxy={"server": "http://127.0.0.1:1"},  # unreachable: no off-route traffic
        )
        context = browser.new_context()  # fresh isolated context per activation
        try:
            page = context.new_page()
            _serve(page, client, real)
            page.goto(f"{ORIGIN}/settings#opencode", wait_until="load")

            button = page.get_by_role("button", name=KEY_BUTTON)
            expect(button).to_be_visible()
            expect(page.locator("#api-auth-card")).to_be_hidden()
            # Both protected requests were answered by the real auth middleware.
            assert 401 in real[RUNTIME]
            assert 401 in real[OPENCODE]

            if activation == "click":
                button.click()
            else:
                button.focus()
                page.keyboard.press("Enter")

            field = page.locator("#api-key")
            expect(page.locator("#api-auth-card")).to_be_visible()
            expect(field).to_be_focused()
            expect(field).to_be_enabled()

            wrong = "synapse-test-" + secrets.token_hex(12)
            field.fill(wrong)
            with page.expect_response(
                lambda response: response.url.endswith(OPENCODE) and response.status == 401
            ):
                field.press("Enter")
            # The real 401 reached the page and rebuilt the auth-error prompt.
            assert real[OPENCODE][-1] == 401
            expect(button).to_be_visible()
            expect(page.locator("#opencode-status")).to_contain_text("Не удалось прочитать статус OpenCode")

            field.fill(key)
            with page.expect_response(
                lambda response: response.url.endswith(OPENCODE) and response.status == 200
            ):
                field.press("Enter")
            # The real 200 now renders the status marker from the inert payload.
            assert real[OPENCODE][-1] == 200
            expect(page.locator("#opencode-status")).to_contain_text("Состояние OpenCode")
            expect(button).to_have_count(0)

            info = page.evaluate("() => window.synapse.api('/runtime-info')")
            assert 200 in real[RUNTIME]
            assert info["api_auth_required"] is True
            assert info["protocol_version"] == "1.0"
            assert "SYNAPSE_API_KEY" in info["api_auth_description"]
            assert key not in json.dumps(info)
        finally:
            context.close()
            browser.close()

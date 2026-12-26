"""Tests for web dashboard."""
import re
from pathlib import Path

import pytest
from unittest.mock import MagicMock, AsyncMock


class TestDashboard:
    """Test web dashboard."""
    
    @pytest.fixture
    def dashboard(self):
        """Create a dashboard for testing."""
        from synapse.ui.web.dashboard import Dashboard
        
        return Dashboard()
    
    def test_dashboard_creation(self, dashboard):
        """Test dashboard creation."""
        assert dashboard is not None
    
    def test_protocol_version(self, dashboard):
        """Test protocol version."""
        assert dashboard.protocol_version == "1.0"
    
    def test_get_cluster_state(self, dashboard):
        """Test getting cluster state."""
        state = dashboard.get_cluster_state()
        assert isinstance(state, dict)
        assert "status" in state
    
    def test_list_agents(self, dashboard):
        """Test listing agents."""
        agents = dashboard.list_agents()
        assert isinstance(agents, list)
    
    def test_add_agent(self, dashboard):
        """Test adding an agent."""
        from synapse.ui.web.dashboard import AgentInfo
        
        agent = AgentInfo(id="test", name="Test Agent")
        dashboard.add_agent(agent)
        
        agents = dashboard.list_agents()
        assert len(agents) == 1
        assert agents[0].id == "test"
    
    def test_get_pending_approvals(self, dashboard):
        """Test getting pending approvals."""
        approvals = dashboard.get_pending_approvals()
        assert isinstance(approvals, list)
    
    def test_add_approval_request(self, dashboard):
        """Test adding an approval request."""
        from synapse.ui.web.dashboard import ApprovalRequest
        
        request = ApprovalRequest(id="test", action="test_action", risk_level=2)
        dashboard.add_approval_request(request)
        
        approvals = dashboard.get_pending_approvals()
        assert len(approvals) == 1
    
    def test_approve(self, dashboard):
        """Test approving a request."""
        from synapse.ui.web.dashboard import ApprovalRequest
        
        request = ApprovalRequest(id="test", action="test_action", risk_level=2)
        dashboard.add_approval_request(request)
        
        result = dashboard.approve("test")
        assert result == True
    
    def test_reject(self, dashboard):
        """Test rejecting a request."""
        from synapse.ui.web.dashboard import ApprovalRequest
        
        request = ApprovalRequest(id="test", action="test_action", risk_level=2)
        dashboard.add_approval_request(request)
        
        result = dashboard.reject("test")
        assert result == True
    
    def test_get_logs(self, dashboard):
        """Test getting logs."""
        logs = dashboard.get_logs()
        assert isinstance(logs, list)
    
    def test_add_log(self, dashboard):
        """Test adding a log entry."""
        dashboard.add_log({"message": "test"})
        
        logs = dashboard.get_logs()
        assert len(logs) == 1
    
    @pytest.mark.asyncio
    async def test_execute_task(self, dashboard):
        """Test executing a task."""
        result = await dashboard.execute_task("test_task")
        assert isinstance(result, dict)
        assert "status" in result


class TestDashboardRenderedRoutes:
    """Narrow regressions over the real app's read-only dashboard routes.

    Uses synapse.api.app.app via TestClient without entering its lifespan: no
    orchestrator, training run or background job is started by these tests.
    """

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient
        from synapse.api.app import app

        return TestClient(app)

    def test_connection_action_is_hidden_until_access_is_required(self, client):
        html = client.get("/dashboard").text
        script = client.get("/static/dashboard.js").text
        button = re.search(r'<button[^>]*id="connection-action"[^>]*>(.*?)</button>', html, re.S)
        assert button, "connection action must exist in the rendered dashboard"
        assert html.count('id="connection-action"') == 1, "exactly one key action must exist"
        assert 'type="button"' in button.group(0)
        opening_tag = re.match(r'<button[^>]*>', button.group(0)).group(0)
        assert re.search(r'\shidden(?=[\s=>]|$)', opening_tag), "local startup must hide the key action"
        assert "action.hidden = !needKey" in script
        assert "Ввести ключ доступа" in button.group(1)
        assert 'id="connection-dot"' in html and 'id="connection-label"' in html
        # Status text is no longer a clickable div/button proxy.
        assert "parentElement.addEventListener('click', openConnection)" not in script
        assert "connection-action')?.addEventListener('click', openConnection)" in script

    def test_401_prompt_and_no_stale_auth_dialog(self, client):
        html = client.get("/dashboard").text
        shared = client.get("/static/app.js").text
        script = client.get("/static/dashboard.js").text
        prompt = re.search(r'<p[^>]*id="connection-prompt"[^>]*>(.*?)</p>', html, re.S)
        assert prompt and "ключ доступа" in prompt.group(1) and "администратор" in prompt.group(1)
        assert "hidden" in prompt.group(0)
        assert "markAuthRequired" in script and "handleError" in script
        # A key saved in this tab invalidates older 401 responses; the key stays
        # in sessionStorage and is never placed in a URL.
        assert "error.stale = response.status === 401 && requestGeneration !== keyGeneration" in shared
        assert "response.status === 401 && !error.stale" in shared
        assert "error.stale" in shared
        assert "!error.stale" in script
        assert "keyGeneration += 1" in shared
        assert "X-API-Key" in shared
        assert "localStorage" not in shared
        assert "sessionStorage" in shared

    def test_key_save_reinitializes_every_authorized_source(self, client):
        script = client.get("/static/dashboard.js").text
        assert "loadWorkspaceInfo(), loadAgentAvailability(), loadModelOptions(), loadRouterCatalog()" in script
        assert "await loadSessions();" in script and "await loadSession();" in script
        assert "startPolling();" in script
        assert "synapse-refresh" in script and "reinitialize();" in script

    def test_scoped_dashboard_styles_are_served_from_static_css(self, client):
        html = client.get("/dashboard").text
        css = client.get("/static/app.css").text
        assert "<style" not in html.lower(), "CSP style-src 'self' blocks inline styles"
        assert 'rel="stylesheet" href="/static/app.css"' in html
        assert "body.dashboard .composer" in css
        assert "body.dashboard .connection-action" in css
        assert "--bg:#f7f4ef" in css

    def test_composer_keeps_technical_controls_out_of_main_flow(self, client):
        html = client.get("/dashboard").text
        form = re.search(r'<form id="task-form".*?</form>', html, re.S)
        assert form, "task composer must render"
        for technical_id in ("payload", "choose-file", "agent-options-group", "mode-button", "workspace-label"):
            assert f'id="{technical_id}"' not in form.group(0)
        assert 'id="composer-model"' in form.group(0)
        assert 'id="composer-state"' in form.group(0)
        assert 'id="send-label"' in form.group(0)
        select = re.search(r'<select[^>]*id="model-select"[^>]*>.*?</select>', form.group(0), re.S)
        assert select, "main composer must have a real native model select"
        assert 'value="auto"' in select.group(0)
        assert re.search(r'<label[^>]*for="model-select"', form.group(0))
        assert 'id="composer-blocked"' in html
        assert 'id="advanced-payload"' in html
        assert 'id="external-agent-select"' in html
        assert 'id="workspace-label"' in html

    def test_welcome_is_short_and_inspector_starts_closed(self, client):
        html = client.get("/dashboard").text
        welcome = re.search(r'<section class="welcome" id="welcome">(.*?)</section>', html, re.S)
        assert welcome
        assert welcome.group(1).count("data-prompt=") == 2
        assert 'id="chat-learn-btn"' not in welcome.group(1)
        inspector = re.search(r'<aside class="inspector"[^>]*>', html)
        toggle = re.search(r'<button[^>]*id="toggle-inspector"[^>]*>', html)
        assert inspector and "hidden" in inspector.group(0)
        assert toggle and 'aria-expanded="false"' in toggle.group(0)

    def test_model_list_and_no_fake_task_cancel(self, client):
        html = client.get("/dashboard").text
        script = client.get("/static/dashboard.js").text
        assert "option.disabled = !model.available" in script
        assert "sessionStorage.setItem('synapse-model'" in script
        assert "localAvailable.length === 1" in script
        assert "claude-sonnet-5-5" not in html
        # No ordinary cancel endpoint exists: only training runs are cancellable.
        assert 'id="cancel-task"' not in html
        assert "tasks/${encodeURIComponent(id)}/cancel" not in script
        assert "tasks/${taskId}/cancel" not in script
        assert "training/runs/${encodeURIComponent(runId)}/cancel" in script
        assert "Отмена задачи недоступна" in script
        assert "Детали" in html or "Открыть детали задачи" in script

    def test_feedback_is_restored_from_session_events(self, client):
        script = client.get("/static/dashboard.js").text
        assert "event.event === 'feedback'" in script
        assert "training_ready" in script
        assert "feedback-state" in script
        assert "state.feedback[taskId]" in script
        assert "feedbackPending" in script

    def test_snapshot_failure_keeps_server_reason(self, client):
        shared = client.get("/static/app.js").text
        settings = client.get("/static/settings.js").text
        assert "detail.error" in shared
        assert "error.detail = detail" in shared
        assert "snapshotNextStep" in settings
        assert "HTTP ${error?.status" in settings
        for phrase in ("Holdout", "пересекаются", "Проверенных примеров нет"):
            assert phrase in settings

    def test_create_session_persists_new_id_before_next_async_work(self, client):
        script = client.get("/static/dashboard.js").text
        body = re.search(r'async function createSession\(\) \{(.*?)\n  \}', script, re.S)
        assert body, "createSession must exist in the served dashboard script"
        body = body.group(1)
        post = body.find("await api('/sessions'")
        persist = body.find("sessionStorage.setItem('synapse-session', session.id)")
        state_id = body.find("state.sessionId = session.id")
        next_async = body.find("await loadSessions()")
        assert -1 not in (post, persist, state_id, next_async)
        # A successful POST writes the same-tab key before state changes or any
        # later await, so a reload restores the new (possibly empty) session.
        assert post < persist < state_id < next_async, (
            "successful create-session must persist its id before further async work"
        )
        # Restore paths keep using the same key; the key stays in sessionStorage.
        assert "sessionStorage.setItem('synapse-session', state.sessionId)" in script
        assert "localStorage" not in script

    def test_settings_deep_link_does_not_eagerly_load_unrelated_panels(self, client):
        # Read the script the browser actually receives from the app's asset
        # route; a source-tree copy would not catch a stale/static mismatch.
        page = client.get("/settings")
        response = client.get("/static/settings.js")
        assert page.status_code == 200 and response.status_code == 200
        assert 'src="/static/settings.js"' in page.text
        text = response.text

        # Every network-backed panel is a registered section, entered only
        # through loadSection (which fires a loader at most once).
        registry = re.search(r'const SECTION_LOADERS = \{(.*?)\n  \};', text, re.S)
        assert registry, "network-backed panels must be registered as sections"
        for loader in ("loadBackups", "loadModels", "loadTraining", "loadReplication",
                       "loadIntegrations", "loadOpenCodeStatus", "loadSystemSettings"):
            assert loader in registry.group(1)
        assert "function loadSection(section)" in text
        assert "loadedSections.has(section)" in text

        # A hash deep link loads only its own section; plain /settings keeps
        # the historic default of loading every panel once.
        # `focused` is assigned via the enclosing `let` (no re-declaration).
        assert "let focused = null;" in text
        assert "(SECTION_LOADERS[hash] || CONFIG_SECTIONS.includes(hash)) ? hash : null;" in text
        assert "SECTION_LOADERS[focused]) loadSection(focused)" in text
        assert "Object.keys(SECTION_LOADERS).forEach(loadSection)" in text

        # Later visits come from hash links or scrolling, never an eager
        # fan-out of unrelated endpoints on a #training link.
        assert "hashchange" in text
        assert "function revealVisible" in text
        assert "typeof IntersectionObserver !== 'function'" in text
        assert "loadBackups()," not in text
        assert "loadSystemSettings()," not in text

        # synapse-refresh reloads only the focused/loaded sections, once each.
        assert "synapse-refresh', reloadLoadedSections" in text
        assert "const sections = new Set(loadedSections);" in text

        # A real HTTP 429 yields a short localizable wait/retry notice in
        # training, with no automatic mutation retry.
        assert "MESSAGES.rateLimitedTitle" in text
        assert "MESSAGES.rateLimitedBody" in text
        # Training uses `error?.status !== 429` (return false → no auto-retry).
        assert "error?.status !== 429" in text
        assert "box.dataset.i18n = 'training.rateLimited'" in text

    def test_settings_429_throttles_only_the_affected_panel(self, client):
        """A 429 must open a per-panel Retry-After window, not a retry loop.

        The API budget is shared (60/min), so an automatic synapse-refresh or
        scroll must not re-request the panel that just returned 429. The
        mutation handlers never retry on their own.
        """
        app_js = client.get("/static/app.js").text
        script = client.get("/static/settings.js").text

        # The shared api() helper preserves the server's cooldown header.
        assert "error.retryAfter = response.headers.get('Retry-After')" in app_js

        # Per-section state, parsing for both delta-seconds and HTTP-date.
        assert "const throttledUntil = new Map();" in script
        assert "function retryAfterMs(error)" in script
        assert "Date.parse(String(raw))" in script
        assert "function throttleSection(section, error)" in script
        assert "function throttleRemaining(section)" in script
        assert "function noteRateLimit(section, error)" in script

        # The 429 notice records the affected panel and shows the real wait.
        notice = re.search(
            r'function appendRateLimit\(box, section, title, error\) \{(.*?)\n  \}',
            script,
            re.S,
        )
        assert notice, "appendRateLimit must accept the affected section"
        body = notice.group(1)
        assert "throttleSection(section, error)" in body
        assert "MESSAGES.rateLimitedBody" in body
        assert "MESSAGES.rateLimitedWait" in body
        assert "api(" not in body  # never retries the request itself

        # Automatic lazy loading and synapse-refresh honor the window; the
        # refresh path also drops the old focused+loaded double request.
        load = re.search(r'function loadSection\(section\) \{(.*?)\n  \}', script, re.S)
        assert load and "throttleRemaining(section)" in load.group(1)
        refresh = re.search(
            r'function reloadLoadedSections\(\) \{(.*?)\n  \}', script, re.S
        )
        assert refresh
        refresh_body = refresh.group(1)
        assert "const sections = new Set(loadedSections);" in refresh_body
        assert "throttleRemaining(section)" in refresh_body
        assert "loadSection(focused)" not in refresh_body
        assert "api(" not in refresh_body
        assert "setTimeout" not in refresh_body

        # Every training 429 call site passes the panel key.
        assert script.count("appendRateLimit(root.lastChild, 'training',") == 4

        # Read-only panels with a generic error message still arm their own
        # cooldown, so a later synapse-refresh skips them too.
        for section in ("backups", "models", "replication", "external-agents", "opencode"):
            assert f"noteRateLimit('{section}', error)" in script
        assert "noteRateLimit('system', result.reason)" in script


class TestWebPageDomConsistency:
    """The four end-user pages must keep their controls after their JS runs.

    A duplicated id makes getElementById() return the first match; when a loader
    calls clear() on it, the whole enclosing section (heading, form, buttons)
    is wiped. Regression for the settings models/backups sections.
    """

    @pytest.fixture
    def client(self):
        from fastapi.testclient import TestClient
        from synapse.api.app import app

        return TestClient(app)

    @staticmethod
    def _ids(html):
        from html.parser import HTMLParser

        class Collector(HTMLParser):
            def __init__(self):
                super().__init__()
                self.counts = {}

            def handle_starttag(self, tag, attrs):
                for key, value in attrs:
                    if key == "id":
                        self.counts[value] = self.counts.get(value, 0) + 1

        collector = Collector()
        collector.feed(html)
        return collector.counts

    @pytest.mark.parametrize("page", ["dashboard", "settings", "providers", "agents"])
    def test_page_has_no_duplicate_element_ids(self, client, page):
        html = client.get(f"/{page}").text
        counts = self._ids(html)
        duplicates = {key: value for key, value in counts.items() if value > 1}
        assert not duplicates, f"/{page} has duplicate ids: {duplicates}"

    def test_settings_loaders_clear_only_list_containers(self, client):
        html = client.get("/settings").text
        script = client.get("/static/settings.js").text
        counts = self._ids(html)
        # Navigation anchors and lazy-loading use the section ids.
        assert counts["models"] == 1 and counts["backups"] == 1
        assert 'id="models-list"' in html and 'id="backups-list"' in html

        def body(name):
            match = re.search(rf'async function {name}\(\) \{{(.*?)\n  \}}', script, re.S)
            assert match, f"{name} must exist"
            return match.group(1)

        load_models = body("loadModels")
        load_backups = body("loadBackups")
        assert "$('models-list')" in load_models and "$('models')" not in load_models
        assert "$('backups-list')" in load_backups and "$('backups')" not in load_backups
        # Control elements must not be inside the nodes the loaders clear.
        for control in ("model-declare-form", "models-count", "create-backup", "backups-count"):
            assert f'id="{control}"' in html

    def test_settings_auth_button_uses_shared_connection_helper(self, client):
        # /settings has no <dialog id="key-dialog">; a direct showModal() would
        # leave the auth-error button dead. openConnection() focuses the inline
        # key field there and opens the modal on the dashboard.
        script = client.get("/static/settings.js").text
        assert "'Перейти к полю ключа'" in script
        assert 'ключ доступа, предоставленный администратором сервера' in script
        assert "addEventListener('click', () => revealApiAuthCard())" in script
        assert "dialog.showModal()" not in script
        assert "openConnection" in script.split("window.synapse;")[0]
        helper = re.search(r'function revealApiAuthCard\(\) \{(.*?)\n  \}', script, re.S)
        assert helper, "the auth button must delegate to the shared helper"
        body = helper.group(1)
        assert "card.hidden = false" in body
        assert "openConnection()" in body
        assert body.index("card.hidden = false") < body.index("openConnection()")

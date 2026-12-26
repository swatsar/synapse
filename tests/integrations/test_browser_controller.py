"""
Tests for Secure Browser Controller.

Tests verify:
- Protocol version compliance (1.0)
- URL validation security
- Action validation security
- Capability checks
- Audit logging
- Interactions never fabricate their own target
"""

import pytest
from types import SimpleNamespace

# Import the module
import sys
sys.path.insert(0, str(__import__('pathlib').Path(__file__).parent.parent.parent))

from synapse.integrations.browser_controller import (
    SecureBrowserController,
    BrowserActionStatus,
    BrowserActionResult,
    BrowserSecurityConfig,
    PROTOCOL_VERSION
)

LOOPBACK_URL = "http://127.0.0.1:8000/"


class FakeLocator:
    """Minimal locator bound to the offline page stand-in."""

    def __init__(self, page, selector):
        self._page = page
        self._selector = selector

    async def inner_text(self, timeout=None):
        self._page.calls.append(("inner_text", self._selector))
        return self._page.text


class FakePage:
    """Offline Page stand-in that records every observed interaction.

    Only the surface used by ``SecureBrowserController`` is implemented. The
    real controller still runs; no browser, network or synthetic element is
    involved.
    """

    def __init__(self, controls=None, text="Local fixture content", url="about:blank"):
        self.controls = dict(controls or {})
        self.text = text
        self.url = url
        self.calls = []
        self.closed = False

    def is_closed(self):
        return self.closed

    def set_default_timeout(self, timeout):
        self.calls.append(("set_default_timeout", timeout))

    async def goto(self, url, **kwargs):
        self.calls.append(("goto", url))
        self.url = url
        return SimpleNamespace(status=200)

    async def title(self):
        self.calls.append(("title",))
        return "Fixture page"

    async def click(self, selector, **kwargs):
        self.calls.append(("click", selector))
        if selector not in self.controls:
            raise RuntimeError(f"No element matches selector: {selector}")

    async def fill(self, selector, value, **kwargs):
        self.calls.append(("fill", selector, value))
        if selector not in self.controls:
            raise RuntimeError(f"No element matches selector: {selector}")

    def locator(self, selector):
        # Playwright's page.locator() is synchronous; inner_text() is awaited.
        self.calls.append(("locator", selector))
        return FakeLocator(self, selector)

    async def set_content(self, html):
        # Recorded so tests can prove no fallback element is ever fabricated.
        self.calls.append(("set_content", html))

    async def screenshot(self, **kwargs):
        self.calls.append(("screenshot",))
        return b"\x89PNG\r\n\x1a\nfixture screenshot"


class DenyingSecurityManager:
    """Security stand-in that denies every capability request."""

    def __init__(self):
        self.checks = []

    async def check_capabilities(self, required_capabilities, context):
        self.checks.append((list(required_capabilities), dict(context)))
        return SimpleNamespace(approved=False, blocked_capabilities=list(required_capabilities))

    async def request_human_approval(self, *args, **kwargs):
        raise AssertionError("Approval must not be reached when capabilities are denied")


@pytest.fixture
def fake_page():
    """Local page with two explicit, pre-existing controls."""
    return FakePage(controls={"#button": "button", "#input": "input"})


@pytest.fixture
def offline_controller(fake_page, monkeypatch):
    """Factory for a real controller whose page acquisition returns the fake."""
    def _make(security_manager=None):
        controller = SecureBrowserController(security_manager=security_manager)
        controller._page = fake_page  # keeps session statistics stateful

        async def fake_ensure_page(timeout):
            return fake_page

        monkeypatch.setattr(controller, "_ensure_page", fake_ensure_page)
        return controller
    return _make


@pytest.fixture
def controller(offline_controller):
    return offline_controller()


class TestBrowserControllerProtocol:
    """Tests for protocol version compliance."""
    
    def test_protocol_version_defined(self):
        """Protocol version is defined as 1.0"""
        assert PROTOCOL_VERSION == "1.0"
    
    def test_controller_has_protocol_version(self):
        """Controller class has protocol version"""
        assert SecureBrowserController.PROTOCOL_VERSION == "1.0"
    
    def test_result_has_protocol_version(self):
        """Result dataclass has protocol version"""
        result = BrowserActionResult(
            status=BrowserActionStatus.SUCCESS,
            action="test"
        )
        assert result.protocol_version == "1.0"
    
    def test_config_has_protocol_version(self):
        """Config dataclass has protocol version"""
        config = BrowserSecurityConfig()
        assert config.protocol_version == "1.0"


class TestURLValidation:
    """Tests for URL validation security."""
    
    @pytest.fixture
    def controller(self):
        return SecureBrowserController()
    
    @pytest.mark.asyncio
    async def test_valid_http_url(self, controller):
        """Valid HTTP URL is allowed"""
        result = await controller._validate_url("http://example.com")
        assert result["allowed"] == True
    
    @pytest.mark.asyncio
    async def test_valid_https_url(self, controller):
        """Valid HTTPS URL is allowed"""
        result = await controller._validate_url("https://github.com")
        assert result["allowed"] == True
    
    @pytest.mark.asyncio
    async def test_invalid_scheme_blocked(self, controller):
        """Invalid scheme is blocked"""
        result = await controller._validate_url("ftp://example.com")
        assert result["allowed"] == False
        assert "Invalid scheme" in result["reason"]
    
    @pytest.mark.asyncio
    async def test_blocked_domain_blocked(self, controller):
        """Blocked domain is blocked"""
        result = await controller._validate_url("https://malware-site.com")
        assert result["allowed"] == False
        assert "blocked" in result["reason"].lower()
    
    @pytest.mark.asyncio
    async def test_non_whitelisted_domain_blocked(self, controller):
        """Non-whitelisted domain is blocked when whitelist enforced"""
        result = await controller._validate_url("https://unknown-random-site.com")
        assert result["allowed"] == False
        assert "whitelist" in result["reason"].lower()


class TestActionValidation:
    """Tests for action validation security."""
    
    @pytest.fixture
    def controller(self):
        return SecureBrowserController()
    
    @pytest.mark.asyncio
    async def test_valid_action_allowed(self, controller):
        """Valid action is allowed"""
        result = await controller._validate_action("navigate", None, None)
        assert result["allowed"] == True
    
    @pytest.mark.asyncio
    async def test_blocked_action_blocked(self, controller):
        """Blocked action is blocked"""
        result = await controller._validate_action("download_executable", None, None)
        assert result["allowed"] == False
    
    @pytest.mark.asyncio
    async def test_sensitive_selector_requires_approval(self, controller):
        """Sensitive selector requires approval"""
        result = await controller._validate_action(
            "fill",
            "input[type=\"password\"]",
            "test"
        )
        assert result["requires_approval"] == True
    
    @pytest.mark.asyncio
    async def test_high_risk_action_requires_approval(self, controller):
        """High-risk action requires approval"""
        result = await controller._validate_action("click", None, None)
        assert result["requires_approval"] == True


class TestBrowserExecution:
    """Tests for browser action execution against the offline Page stand-in."""
    
    @pytest.mark.asyncio
    async def test_navigate_action(self, controller, fake_page):
        """Navigate action returns success and actually navigates"""
        result = await controller.execute(action="navigate", url=LOOPBACK_URL)
        assert result.status == BrowserActionStatus.SUCCESS
        assert result.protocol_version == "1.0"
        assert ("goto", LOOPBACK_URL) in fake_page.calls
    
    @pytest.mark.asyncio
    async def test_click_action(self, controller, fake_page):
        """Click action clicks the explicitly existing control"""
        result = await controller.execute(
            action="click",
            selector="#button"
        )
        assert result.status == BrowserActionStatus.SUCCESS
        assert ("click", "#button") in fake_page.calls
        assert all(call[0] != "set_content" for call in fake_page.calls)
    
    @pytest.mark.asyncio
    async def test_fill_action(self, controller, fake_page):
        """Fill action fills the explicitly existing control"""
        result = await controller.execute(
            action="fill",
            selector="#input",
            value="test"
        )
        assert result.status == BrowserActionStatus.SUCCESS
        assert ("fill", "#input", "test") in fake_page.calls
        assert all(call[0] != "set_content" for call in fake_page.calls)
    
    @pytest.mark.asyncio
    async def test_screenshot_action(self, controller, fake_page):
        """Screenshot action returns success with a PNG data URL"""
        result = await controller.execute(action="screenshot")
        assert result.status == BrowserActionStatus.SUCCESS
        assert result.screenshot is not None
        assert result.screenshot.startswith("data:image/png;base64,")
        assert ("screenshot",) in fake_page.calls
    
    @pytest.mark.asyncio
    async def test_scrape_action(self, controller, fake_page):
        """Scrape action returns success with the local page content"""
        result = await controller.execute(action="scrape")
        assert result.status == BrowserActionStatus.SUCCESS
        assert result.content == "Local fixture content"
        assert ("locator", "body") in fake_page.calls
    
    @pytest.mark.asyncio
    async def test_unknown_action_fails(self, controller, fake_page):
        """Unknown action fails without touching the page"""
        result = await controller.execute(action="unknown_action")
        assert result.status == BrowserActionStatus.FAILED
        assert fake_page.calls == []


class TestMissingTarget:
    """An action must never fabricate its own target."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("action,expected_call", [
        ("click", ("click", "#missing-control")),
        ("fill", ("fill", "#missing-control", "test")),
    ])
    async def test_missing_selector_fails_without_creating_element(
        self, offline_controller, fake_page, action, expected_call,
    ):
        """Missing selector fails and no fallback element is created"""
        controller = offline_controller()

        result = await controller.execute(
            action=action,
            selector="#missing-control",
            value="test",
        )

        assert result.status == BrowserActionStatus.FAILED
        assert result.error
        assert expected_call in fake_page.calls
        assert all(call[0] != "set_content" for call in fake_page.calls)


class TestSecurityEnforcement:
    """Tests for security enforcement."""
    
    @pytest.mark.asyncio
    async def test_blocked_url_returns_blocked_status(self, controller, fake_page):
        """Blocked URL returns blocked status without page calls"""
        result = await controller.execute(
            action="navigate",
            url="https://malware-site.com"
        )
        assert result.status == BrowserActionStatus.BLOCKED
        assert fake_page.calls == []
    
    @pytest.mark.asyncio
    async def test_blocked_action_returns_blocked_status(self, controller, fake_page):
        """Blocked action returns blocked status without page calls"""
        result = await controller.execute(
            action="bypass_captcha"
        )
        assert result.status == BrowserActionStatus.BLOCKED
        assert fake_page.calls == []
    
    @pytest.mark.asyncio
    async def test_missing_capabilities_fail_closed(self, offline_controller, fake_page):
        """Denied capabilities block before any page interaction"""
        security = DenyingSecurityManager()
        controller = offline_controller(security_manager=security)

        result = await controller.execute(action="navigate", url=LOOPBACK_URL)

        assert result.status == BrowserActionStatus.BLOCKED
        assert "capabilities" in result.error.lower()
        assert fake_page.calls == []
        assert len(security.checks) == 1
        assert security.checks[0][0] == SecureBrowserController.REQUIRED_CAPABILITIES


class TestStatistics:
    """Tests for controller statistics."""
    
    @pytest.mark.asyncio
    async def test_statistics_tracking(self, controller, fake_page):
        """Successful actions are tracked"""
        await controller.execute(action="navigate", url=LOOPBACK_URL)
        await controller.execute(action="screenshot")
        
        stats = controller.get_statistics()
        assert stats["actions_executed"] == 2
        assert stats["protocol_version"] == "1.0"
        assert ("goto", LOOPBACK_URL) in fake_page.calls
        assert ("screenshot",) in fake_page.calls
    
    @pytest.mark.asyncio
    async def test_blocked_actions_tracked(self, controller):
        """Blocked actions are tracked"""
        await controller.execute(action="navigate", url="https://malware-site.com")
        
        stats = controller.get_statistics()
        assert stats["actions_blocked"] >= 1


class TestSkillManifest:
    """Tests for skill manifest."""
    
    def test_manifest_has_protocol_version(self):
        """Manifest has protocol version"""
        from synapse.integrations.browser_controller import SKILL_MANIFEST
        assert SKILL_MANIFEST["protocol_version"] == "1.0"
    
    def test_manifest_has_required_capabilities(self):
        """Manifest has required capabilities"""
        from synapse.integrations.browser_controller import SKILL_MANIFEST
        assert "network:http" in SKILL_MANIFEST["required_capabilities"]
        assert "browser:automation" in SKILL_MANIFEST["required_capabilities"]
    
    def test_manifest_has_risk_level(self):
        """Manifest has risk level"""
        from synapse.integrations.browser_controller import SKILL_MANIFEST
        assert SKILL_MANIFEST["risk_level"] == 4
    
    def test_manifest_has_isolation_type(self):
        """Manifest has isolation type"""
        from synapse.integrations.browser_controller import SKILL_MANIFEST
        assert SKILL_MANIFEST["isolation_type"] == "container"

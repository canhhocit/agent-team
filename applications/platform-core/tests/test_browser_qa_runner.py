import asyncio
from types import SimpleNamespace
from typing import ClassVar

import pytest

from app.core.config import Settings
from app.services import browser_qa_runner as browser_module
from app.services.browser_qa_runner import BrowserQARunner

TOOLS = [
    {
        "name": "browser_navigate",
        "inputSchema": {"properties": {"url": {}}, "required": ["url"]},
    },
    {"name": "browser_snapshot", "inputSchema": {"properties": {}}},
    {
        "name": "browser_resize",
        "inputSchema": {
            "properties": {"width": {}, "height": {}},
            "required": ["width", "height"],
        },
    },
    {
        "name": "browser_evaluate",
        "inputSchema": {"properties": {"function": {}}, "required": ["function"]},
    },
    {"name": "browser_screenshot", "inputSchema": {"properties": {}}},
    {"name": "browser_console_messages", "inputSchema": {"properties": {}}},
    {"name": "browser_page_errors", "inputSchema": {"properties": {}}},
    {"name": "browser_network_requests", "inputSchema": {"properties": {}}},
    {"name": "browser_close", "inputSchema": {"properties": {}}},
]


class FakeCapabilityResolver:
    def __init__(self, capabilities):
        self.capabilities = capabilities

    async def list_effective(self, db, **kwargs):
        return self.capabilities


class FakeClient:
    instances: ClassVar[list] = []
    responses: ClassVar[dict] = {}
    tools: ClassVar[list] = TOOLS
    fail_list_tools = False
    fail_tool_name: str | None = None
    hang_on_close = False

    def __init__(self, config, **kwargs):
        self.config = config
        self.environment = kwargs["environment"]
        self.closed = False
        self.calls = []
        self.current_width = 1280
        self.__class__.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        self.closed = True

    async def list_tools(self):
        if self.fail_list_tools:
            raise RuntimeError("MCP protocol failure")
        return self.tools

    async def call_tool(self, name, arguments, **kwargs):
        self.calls.append((name, arguments, kwargs))
        if name == "browser_close" and self.hang_on_close:
            await asyncio.Event().wait()
        if name == self.fail_tool_name:
            raise RuntimeError("Browser action failed")
        if name == "browser_resize":
            self.current_width = arguments["width"]
            return {}
        if name in self.responses:
            response = self.responses[name]
            if name == "browser_evaluate":
                response["structuredContent"]["metrics"]["viewport_width"] = self.current_width
            return response
        if name == "browser_evaluate":
            return {
                "structuredContent": {
                    "metrics": {
                        "viewport_width": self.current_width,
                        "client_width": self.current_width,
                        "document_width": self.current_width,
                        "horizontal_overflow": False,
                        "broken_anchors": [],
                        "menu_toggle": True,
                    }
                }
            }
        if name == "browser_screenshot":
            return {
                "content": [
                    {
                        "type": "image",
                        "mimeType": "image/png",
                        "data": (
                            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/"
                            "x8AAwMCAO+jdf8AAAAASUVORK5CYII="
                        ),
                    }
                ]
            }
        return self.responses.get(name, {})


def _capability(enabled=True, trust_level="read_only"):
    capability = SimpleNamespace(
        kind="mcp",
        slug="playwright",
        name="Playwright MCP",
        description="Browser QA",
        config_json={
            "transport": "stdio",
            "command": "fake-mcp",
            "args": [],
            "env_keys": ["PLAYWRIGHT_TEST_TOKEN"],
        },
        trust_level=trust_level,
    )
    return [(capability, enabled, ["qa"])]


def _runner(**kwargs):
    settings = Settings(
        _env_file=None,
        browser_qa_base_url="http://127.0.0.1:8000/",
        browser_qa_browser_channel="chrome",
    )
    return BrowserQARunner(
        settings,
        client_factory=FakeClient,
        browser_probe=lambda channel: True,
        **kwargs,
    )


async def test_browser_qa_runs_only_for_enabled_qa_mcp_capability(monkeypatch):
    monkeypatch.setenv("PLAYWRIGHT_TEST_TOKEN", "allowed-token")
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-pass")
    FakeClient.instances = []
    FakeClient.responses = {}
    result = await _runner().run(
        object(),
        SimpleNamespace(capabilities=FakeCapabilityResolver([])),
        project_id="project-id",
        autonomy_mode="B",
    )
    assert result["status"] == "UNVERIFIED"
    assert "capability is enabled" in result["summary"]
    assert FakeClient.instances == []

    result = await _runner().run(
        object(),
        SimpleNamespace(capabilities=FakeCapabilityResolver(_capability())),
        project_id="project-id",
        autonomy_mode="B",
    )
    assert result["status"] == "PASS"
    client = FakeClient.instances[-1]
    assert client.closed is True
    assert [
        arguments["width"]
        for name, arguments, _ in client.calls
        if name == "browser_resize"
    ] == [320, 768, 1280]
    assert all(
        kwargs["readonly_browser"]
        for name, _, kwargs in client.calls
        if name in {"browser_resize", "browser_evaluate", "browser_screenshot"}
    )
    assert client.environment == {
        "PLAYWRIGHT_TEST_TOKEN": "allowed-token",
        "PLAYWRIGHT_BROWSER_CHANNEL": "chrome",
    }


async def test_browser_qa_collects_console_page_and_network_errors(monkeypatch):
    monkeypatch.setenv("PLAYWRIGHT_TEST_TOKEN", "allowed-token")
    FakeClient.instances = []
    FakeClient.responses = {
        "browser_snapshot": {"content": [{"type": "text", "text": "page content"}]},
        "browser_console_messages": {
            "structuredContent": {"errors": [{"text": "TypeError: missing handler"}]}
        },
        "browser_page_errors": {
            "structuredContent": {"page_errors": ["Uncaught TypeError"]}
        },
        "browser_network_requests": {
            "structuredContent": {
                "requests": [{"status": 503, "url": "http://127.0.0.1/api/data"}]
            }
        },
    }
    result = await _runner().run(
        object(),
        SimpleNamespace(capabilities=FakeCapabilityResolver(_capability())),
        project_id="project-id",
        autonomy_mode="C",
    )
    assert result["status"] == "FAIL"
    assert result["console_errors"] == ["TypeError: missing handler"]
    assert result["page_errors"] == ["Uncaught TypeError"]
    assert result["failed_network_requests"] == ["HTTP 503 http://127.0.0.1/api/data"]
    assert FakeClient.instances[-1].closed is True


async def test_browser_qa_fails_on_layout_overflow(monkeypatch):
    monkeypatch.setenv("PLAYWRIGHT_TEST_TOKEN", "allowed-token")
    FakeClient.instances = []
    FakeClient.responses = {
        "browser_snapshot": {"content": [{"type": "text", "text": "page content"}]},
        "browser_evaluate": {
            "structuredContent": {
                "metrics": {
                    "viewport_width": 320,
                    "client_width": 320,
                    "document_width": 400,
                    "horizontal_overflow": True,
                    "broken_anchors": [],
                    "menu_toggle": True,
                }
            }
        },
    }
    try:
        result = await _runner().run(
            object(),
            SimpleNamespace(capabilities=FakeCapabilityResolver(_capability())),
            project_id="project-id",
            autonomy_mode="B",
        )
        assert result["status"] == "FAIL"
        assert len(result["layout_errors"]) == 3
    finally:
        FakeClient.responses = {}


async def test_browser_qa_saves_viewport_screenshots_inside_project_workspace(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setenv("PLAYWRIGHT_TEST_TOKEN", "allowed-token")
    project_source = tmp_path / "workspace" / "test-project" / "source"
    project_source.mkdir(parents=True)
    runner = BrowserQARunner(
        Settings(
            _env_file=None,
            workspace_root=tmp_path / "workspace",
            browser_qa_base_url="http://127.0.0.1:8000/",
            browser_qa_browser_channel="chrome",
        ),
        client_factory=FakeClient,
        browser_probe=lambda channel: True,
    )
    FakeClient.instances = []
    FakeClient.responses = {}
    result = await runner.run(
        object(),
        SimpleNamespace(capabilities=FakeCapabilityResolver(_capability())),
        project_id="project-id",
        project_code="test-project",
        autonomy_mode="B",
    )
    assert result["status"] == "PASS"
    assert [item["width"] for item in result["screenshots"]] == [320, 768, 1280]
    for item in result["screenshots"]:
        artifact = project_source.parent / item["path"]
        assert artifact.is_file()
        assert artifact.stat().st_size > 0


async def test_browser_qa_returns_unverified_when_browser_is_missing():
    runner = BrowserQARunner(
        Settings(
            _env_file=None,
            browser_qa_base_url="http://127.0.0.1:8000/",
            browser_qa_browser_channel="msedge",
        ),
        client_factory=FakeClient,
        browser_probe=lambda channel: False,
    )
    result = await runner.run(
        object(),
        SimpleNamespace(capabilities=FakeCapabilityResolver(_capability())),
        project_id="project-id",
        autonomy_mode="A",
    )
    assert result["status"] == "UNVERIFIED"
    assert "not installed" in result["summary"]


async def test_browser_qa_closes_mcp_even_when_tool_discovery_raises(monkeypatch):
    monkeypatch.setenv("PLAYWRIGHT_TEST_TOKEN", "allowed-token")
    FakeClient.instances = []
    FakeClient.fail_list_tools = True
    try:
        with pytest.raises(RuntimeError, match="MCP protocol failure"):
            await _runner().run(
                object(),
                SimpleNamespace(capabilities=FakeCapabilityResolver(_capability())),
                project_id="project-id",
                autonomy_mode="A",
            )
        assert FakeClient.instances[-1].closed is True
    finally:
        FakeClient.fail_list_tools = False
        FakeClient.responses = {}


async def test_browser_qa_accepts_missing_page_error_tool():
    FakeClient.instances = []
    FakeClient.tools = [tool for tool in TOOLS if tool["name"] != "browser_page_errors"]
    FakeClient.responses = {
        "browser_snapshot": {"content": [{"type": "text", "text": "page content"}]},
    }
    try:
        result = await _runner().run(
            object(),
            SimpleNamespace(capabilities=FakeCapabilityResolver(_capability())),
            project_id="project-id",
            autonomy_mode="A",
        )
        assert result["status"] == "PASS"
        assert result["page_errors"] == []
        assert not any(name == "browser_page_errors" for name, _, _ in FakeClient.instances[-1].calls)
    finally:
        FakeClient.tools = TOOLS
        FakeClient.responses = {}


async def test_browser_qa_cleanup_tool_has_short_independent_timeout(monkeypatch):
    FakeClient.instances = []
    FakeClient.hang_on_close = True
    FakeClient.responses = {
        "browser_snapshot": {"content": [{"type": "text", "text": "page content"}]},
    }
    monkeypatch.setattr(browser_module, "BROWSER_QA_CLEANUP_TIMEOUT_SEC", 0.01)
    try:
        result = await asyncio.wait_for(
            _runner().run(
                object(),
                SimpleNamespace(capabilities=FakeCapabilityResolver(_capability())),
                project_id="project-id",
                autonomy_mode="A",
            ),
            timeout=0.5,
        )
        assert result["status"] == "PASS"
        assert FakeClient.instances[-1].closed is True
    finally:
        FakeClient.hang_on_close = False
        FakeClient.responses = {}


@pytest.mark.parametrize(
    ("channel", "binary"),
    [
        ("chrome", "google-chrome"),
        ("chrome", "chromium"),
        ("msedge", "microsoft-edge"),
    ],
)
def test_browser_installed_finds_linux_executable_names(
    monkeypatch,
    channel,
    binary,
):
    monkeypatch.setattr(browser_module.sys, "platform", "linux")
    monkeypatch.setattr(browser_module.os, "environ", {})
    monkeypatch.setattr(
        browser_module.shutil,
        "which",
        lambda candidate: candidate if candidate == binary else None,
    )
    assert browser_module._browser_installed(channel) is True


async def test_browser_qa_cleanup_after_runtime_exception(monkeypatch):
    monkeypatch.setenv("PLAYWRIGHT_TEST_TOKEN", "allowed-token")
    FakeClient.instances = []
    FakeClient.responses = {
        "browser_snapshot": {"content": [{"type": "text", "text": "page"}]}
    }
    FakeClient.fail_tool_name = "browser_console_messages"
    try:
        with pytest.raises(RuntimeError, match="Browser action failed"):
            await _runner().run(
                object(),
                SimpleNamespace(capabilities=FakeCapabilityResolver(_capability())),
                project_id="project-id",
                autonomy_mode="A",
            )
        client = FakeClient.instances[-1]
        assert client.closed is True
        assert any(
            name == "browser_close" and kwargs.get("cleanup")
            for name, _, kwargs in client.calls
        )
    finally:
        FakeClient.fail_tool_name = None
        FakeClient.responses = {}

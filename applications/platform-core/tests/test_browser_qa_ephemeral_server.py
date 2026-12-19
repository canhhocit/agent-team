import asyncio
import sys
from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.services.browser_qa_runner import BrowserQARunner

TOOLS = [
    {"name": "navigate", "inputSchema": {"properties": {"url": {}}, "required": ["url"]}},
    {"name": "snapshot", "inputSchema": {"properties": {}}},
    {
        "name": "resize",
        "inputSchema": {
            "properties": {"width": {}, "height": {}},
            "required": ["width", "height"],
        },
    },
    {
        "name": "evaluate",
        "inputSchema": {"properties": {"function": {}}, "required": ["function"]},
    },
    {"name": "screenshot", "inputSchema": {"properties": {}}},
    {"name": "console messages", "inputSchema": {"properties": {}}},
    {"name": "page errors", "inputSchema": {"properties": {}}},
    {"name": "network requests", "inputSchema": {"properties": {}}},
    {"name": "close", "inputSchema": {"properties": {}}},
]


class FakeCapabilities:
    async def list_effective(self, db, **kwargs):
        capability = SimpleNamespace(
            kind="mcp",
            slug="playwright",
            name="Playwright MCP",
            description="Browser QA",
            config_json={"transport": "stdio", "command": "fake-mcp", "args": [], "env_keys": []},
            trust_level="read_only",
        )
        return [(capability, True, ["qa"])]


class RecordingClient:
    def __init__(self, _config, **kwargs):
        self.calls = []
        self.closed = False
        self.width = 1280

    async def __aenter__(self):
        events.append("browser-started")
        return self

    async def __aexit__(self, *_args):
        self.closed = True

    async def list_tools(self):
        return TOOLS

    async def call_tool(self, name, arguments, **kwargs):
        self.calls.append((name, arguments, kwargs))
        if name == "console messages" and fail_browser:
            raise RuntimeError("mock browser failure")
        if name == "snapshot":
            return {"content": [{"type": "text", "text": "page content"}]}
        if name == "resize":
            self.width = arguments["width"]
        if name == "evaluate":
            return {
                "structuredContent": {
                    "metrics": {
                        "viewport_width": self.width,
                        "client_width": self.width,
                        "document_width": self.width,
                        "horizontal_overflow": False,
                        "broken_anchors": [],
                        "menu_toggle": True,
                    }
                }
            }
        if name == "screenshot":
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
        return {}


events = []
fail_browser = False


class FakeProcess:
    pid = 12345

    def poll(self):
        return None


def _capabilities_runtime():
    return SimpleNamespace(capabilities=FakeCapabilities())


def _runner(tmp_path, *, base_url="", startup_timeout=3):
    settings = Settings(
        _env_file=None,
        workspace_root=tmp_path,
        browser_qa_base_url=base_url,
        browser_qa_browser_channel="chrome",
        browser_qa_startup_timeout_sec=startup_timeout,
    )
    return BrowserQARunner(
        settings,
        client_factory=RecordingClient,
        browser_probe=lambda _channel: True,
        semaphore=asyncio.Semaphore(1),
    )


def test_server_command_preserves_non_uvicorn_commands(tmp_path):
    runner = BrowserQARunner(
        Settings(
            _env_file=None,
            workspace_root=tmp_path,
            browser_qa_start_cmd="python -m http.server --directory {host}",
        )
    )
    command = runner._server_command(tmp_path, "127.0.0.1", 8123)
    assert command == ["python", "-m", "http.server", "--directory", "127.0.0.1"]

    runner.settings.browser_qa_start_cmd = "npm run dev -- --host=custom"
    command = runner._server_command(tmp_path, "127.0.0.1", 8123)
    assert command == ["npm", "run", "dev", "--", "--host=custom"]


def test_server_command_serves_standalone_html_on_loopback(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "index.html").write_text("<!doctype html>", encoding="utf-8")
    runner = BrowserQARunner(Settings(_env_file=None, workspace_root=tmp_path))

    command = runner._server_command(source, "127.0.0.1", 8123)

    assert command == [
        sys.executable,
        "-B",
        "-m",
        "http.server",
        "8123",
        "--bind",
        "127.0.0.1",
    ]


@pytest.mark.asyncio
async def test_ephemeral_server_binds_loopback_checks_health_then_runs_browser_and_cleans(
    tmp_path,
    monkeypatch,
):
    global events
    events = []
    source = tmp_path / "demo" / "source"
    (source / "app").mkdir(parents=True)
    (source / "app" / "main.py").write_text("app = object()\n", encoding="utf-8")
    runner = _runner(tmp_path)
    captured = {}
    process = FakeProcess()

    def fake_popen(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        events.append("server-started")
        return process

    async def fake_health(_process, _base_url):
        events.append("health-ready")

    async def fake_stop(candidate):
        assert candidate is process
        events.append("server-stopped")

    monkeypatch.setattr("app.services.browser_qa_runner.subprocess.Popen", fake_popen)
    monkeypatch.setattr(runner, "_wait_for_health", fake_health)
    monkeypatch.setattr(runner, "_stop_ephemeral_server", fake_stop)
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-reach-server")

    result = await runner.run(
        object(),
        _capabilities_runtime(),
        project_id="project-id",
        project_code="demo",
        autonomy_mode="A",
    )

    args = captured["command"]
    environment = captured["kwargs"]["env"]
    assert result["status"] == "PASS"
    assert "127.0.0.1" in args
    assert environment["DATABASE_URL"].startswith("sqlite+aiosqlite:///")
    assert environment["HOST"] == "127.0.0.1"
    assert "OPENAI_API_KEY" not in environment
    assert events.index("server-started") < events.index("health-ready")
    assert events.index("health-ready") < events.index("browser-started")
    assert events[-1] == "server-stopped"


@pytest.mark.asyncio
async def test_manual_base_url_is_preferred_without_starting_server(tmp_path, monkeypatch):
    (tmp_path / "demo" / "source").mkdir(parents=True)
    runner = _runner(tmp_path, base_url="http://127.0.0.1:8123")
    monkeypatch.setattr(
        "app.services.browser_qa_runner.subprocess.Popen",
        lambda *_args, **_kwargs: pytest.fail("manual URL must not start a server"),
    )

    result = await runner.run(
        object(),
        _capabilities_runtime(),
        project_id="project-id",
        project_code="demo",
        autonomy_mode="A",
    )

    assert result["status"] == "PASS"


@pytest.mark.asyncio
async def test_ephemeral_server_is_stopped_when_browser_raises(tmp_path, monkeypatch):
    global events, fail_browser
    events = []
    fail_browser = True
    source = tmp_path / "demo" / "source"
    (source / "app").mkdir(parents=True)
    (source / "app" / "main.py").write_text("app = object()\n", encoding="utf-8")
    runner = _runner(tmp_path)
    process = FakeProcess()
    stopped = []
    monkeypatch.setattr(
        "app.services.browser_qa_runner.subprocess.Popen",
        lambda *_args, **_kwargs: process,
    )

    async def fake_health(*_args):
        return None

    async def fake_stop(candidate):
        stopped.append(candidate)

    monkeypatch.setattr(runner, "_wait_for_health", fake_health)
    monkeypatch.setattr(runner, "_stop_ephemeral_server", fake_stop)
    try:
        with pytest.raises(RuntimeError, match="mock browser failure"):
            await runner.run(
                object(),
                _capabilities_runtime(),
                project_id="project-id",
                project_code="demo",
                autonomy_mode="A",
            )
        assert stopped == [process]
    finally:
        fail_browser = False

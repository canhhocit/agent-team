import asyncio
import ipaddress
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import structlog
from app.core.config import Settings, get_settings
from app.services.agent_runtime import AgentRuntime
from app.services.mcp_client import MCPClient, MCPError
from app.services.execution_broker import PROJECT_CODE_PATTERN
from app.services.settings_service import SettingsService
from sqlalchemy.ext.asyncio import AsyncSession

BROWSER_QA_SEMAPHORE = asyncio.Semaphore(1)
BROWSER_QA_CLEANUP_TIMEOUT_SEC = 5
logger = structlog.get_logger(__name__)


def _browser_installed(channel: str) -> bool:
    executables = (
        ("chrome", "chrome.exe", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
        if channel == "chrome"
        else ("msedge", "msedge.exe", "microsoft-edge", "microsoft-edge-stable")
    )
    if any(shutil.which(executable) for executable in executables):
        return True
    roots = [
        os.environ.get("PROGRAMFILES", ""),
        os.environ.get("PROGRAMFILES(X86)", ""),
        os.environ.get("LOCALAPPDATA", ""),
    ]
    if any(
        root
        and (
            Path(root)
            / (
                Path("Google") / "Chrome" / "Application" / "chrome.exe"
                if channel == "chrome"
                else Path("Microsoft") / "Edge" / "Application" / "msedge.exe"
            )
        ).is_file()
        for root in roots
    ):
        return True
    if sys.platform == "darwin":
        app_name = "Google Chrome" if channel == "chrome" else "Microsoft Edge"
        return any(
            (root / f"{app_name}.app" / "Contents" / "MacOS" / app_name).is_file()
            for root in (Path("/Applications"), Path.home() / "Applications")
        )
    return False


def _is_local_url(value: str) -> bool:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    if parsed.hostname.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(parsed.hostname).is_loopback
    except ValueError:
        return False


def _find_tool(tools: list[dict], *terms: str) -> dict | None:
    for tool in tools:
        descriptor = f"{tool.get('name', '')} {tool.get('description', '')}".casefold()
        if all(term in descriptor for term in terms):
            return tool
    return None


def _tool_arguments(tool: dict, *, url: str = "", channel: str = "") -> dict[str, Any]:
    schema = tool.get("inputSchema") or {}
    properties = schema.get("properties") or {}
    if not isinstance(properties, dict):
        raise MCPError(f"MCP tool {tool.get('name')} has an invalid input schema.")
    arguments = {}
    for key in properties:
        normalized = re.sub(r"[^a-z]", "", key.casefold())
        if normalized in {"url", "targeturl", "uri"} and url:
            arguments[key] = url
        elif normalized in {"browser", "browserchannel", "channel"} and channel:
            arguments[key] = channel
    if any(key not in arguments for key in schema.get("required", [])):
        raise MCPError(
            f"MCP tool {tool.get('name')} requires unsupported input arguments."
        )
    return arguments


def _structured_value(result: dict, *keys: str) -> Any:
    data = result.get("structuredContent", result)
    if not isinstance(data, dict):
        text = _result_text(result)
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    for key in keys:
        if key in data:
            return data[key]
    return None


def _tool_error_items(result: dict, *keys: str) -> list[str]:
    structured = _structured_value(result, *keys)
    if structured is not None:
        return _error_items(structured)
    return [
        line[:500]
        for line in _result_text(result).splitlines()
        if re.search(r"\b(error|exception|uncaught|failed)\b", line, re.IGNORECASE)
    ]


def _error_items(value: Any) -> list[str]:
    if value is None or value is False:
        return []
    if isinstance(value, list):
        errors = []
        for item in value:
            if isinstance(item, dict):
                errors.append(str(item.get("text") or item.get("message") or item))
            else:
                errors.append(str(item))
        return [error[:500] for error in errors]
    if isinstance(value, dict):
        return [str(value.get("text") or value.get("message") or value)[:500]]
    if isinstance(value, str):
        return [line[:500] for line in value.splitlines() if line.strip()]
    return [str(value)[:500]]


def _failed_network_items(result: dict) -> list[str]:
    requests = _structured_value(result, "requests", "network_requests", "items")
    if not isinstance(requests, list):
        explicit_errors = _structured_value(result, "errors", "failed_requests")
        if explicit_errors is not None:
            return _error_items(explicit_errors)
        return [
            line[:500]
            for line in _result_text(result).splitlines()
            if re.search(r"\bHTTP\s+[45]\d\d\b", line, re.IGNORECASE)
        ]
    failed = []
    for request in requests:
        if not isinstance(request, dict):
            continue
        try:
            status_code = int(request.get("status", request.get("status_code", 0)))
        except (TypeError, ValueError):
            status_code = 0
        if status_code >= 400:
            failed.append(f"HTTP {status_code} {request.get('url', '')}"[:500])
    return failed


def _result_text(result: dict) -> str:
    structured = result.get("structuredContent")
    if structured is not None:
        return str(structured)
    content = result.get("content")
    if isinstance(content, list):
        return "\n".join(
            str(item.get("text", ""))
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        )
    return str(result)


class BrowserQARunner:
    """Runs one bounded browser observation session through enabled MCP."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        client_factory=MCPClient,
        browser_probe=_browser_installed,
        semaphore: asyncio.Semaphore | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.client_factory = client_factory
        self.browser_probe = browser_probe
        self.semaphore = semaphore or BROWSER_QA_SEMAPHORE

    def _project_source(self, project_code: str) -> Path | None:
        if not PROJECT_CODE_PATTERN.fullmatch(project_code) or project_code in {".", ".."}:
            return None
        root = self.settings.workspace_root.resolve()
        source = (root / project_code / "source").resolve()
        if source == root or not source.is_relative_to(root) or not source.is_dir():
            return None
        return source

    @staticmethod
    def _free_loopback_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            return int(listener.getsockname()[1])

    def _server_command(self, source: Path, host: str, port: int) -> list[str]:
        configured = self.settings.browser_qa_start_cmd.strip()
        if configured:
            command = shlex.split(configured, posix=os.name != "nt")
            if not command:
                raise ValueError("BROWSER_QA_START_CMD is empty.")
            command = [
                part.replace("{host}", host).replace("{port}", str(port))
                for part in command
            ]
            is_uvicorn = any(
                "uvicorn" in part.casefold()
                for part in command
            )
            if is_uvicorn:
                for flag, value in (("--host", host), ("--port", str(port))):
                    if flag in command:
                        index = command.index(flag)
                        if index + 1 >= len(command):
                            raise ValueError(f"{flag} needs a value in BROWSER_QA_START_CMD.")
                        command[index + 1] = value
                    elif not any(part.startswith(flag + "=") for part in command):
                        command.extend((flag, value))
                for index, part in enumerate(command):
                    if part.startswith("--host="):
                        command[index] = f"--host={host}"
                    elif part.startswith("--port="):
                        command[index] = f"--port={port}"
            return command

        candidates = [Path("app/main.py"), Path("main.py")]
        entry = next((candidate for candidate in candidates if (source / candidate).is_file()), None)
        if entry is None:
            raise ValueError(
                "No basic FastAPI entrypoint found. Configure BROWSER_QA_START_CMD to enable ephemeral Browser QA."
            )
        module = "app.main:app" if entry.parts[0] == "app" else "main:app"
        return [
            sys.executable,
            "-B",
            "-m",
            "uvicorn",
            module,
            "--host",
            host,
            "--port",
            str(port),
            "--no-access-log",
        ]

    @staticmethod
    def _health_probe(base_url: str) -> bool:
        for path in ("/health", "/"):
            try:
                with urllib.request.urlopen(f"{base_url}{path}", timeout=0.5) as response:
                    if 200 <= response.status < 500:
                        return True
            except (OSError, urllib.error.URLError, TimeoutError, ValueError):
                continue
        return False

    async def _wait_for_health(
        self,
        process: subprocess.Popen,
        base_url: str,
    ) -> None:
        deadline = time.monotonic() + self.settings.browser_qa_startup_timeout_sec
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("Ephemeral app server exited before becoming healthy.")
            if await asyncio.to_thread(self._health_probe, base_url):
                return
            await asyncio.sleep(0.25)
        raise TimeoutError(
            f"Ephemeral app server did not become healthy within "
            f"{self.settings.browser_qa_startup_timeout_sec} seconds."
        )

    async def _start_ephemeral_server(
        self,
        source: Path,
    ) -> tuple[subprocess.Popen, tempfile.TemporaryDirectory, str]:
        port = self._free_loopback_port()
        host = "127.0.0.1"
        temporary = tempfile.TemporaryDirectory(prefix="aiteam-browser-qa-")
        temp_root = Path(temporary.name)
        database_url = (
            f"sqlite+aiosqlite:///{(temp_root / 'browser-qa.db').resolve().as_posix()}"
        )
        environment = {
            key: os.environ[key]
            for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP")
            if key in os.environ
        }
        environment.update(
            {
                "PYTHONPATH": str(source),
                "HOST": host,
                "PORT": str(port),
                "BROWSER_QA_HOST": host,
                "BROWSER_QA_PORT": str(port),
                "DATABASE_URL": database_url,
                "SQLALCHEMY_DATABASE_URL": database_url,
                "CI": "true",
            }
        )
        process = None
        try:
            process = subprocess.Popen(
                self._server_command(source, host, port),
                cwd=source,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                **(
                    {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                    if os.name == "nt"
                    else {"start_new_session": True}
                ),
            )
            base_url = f"http://{host}:{port}"
            await self._wait_for_health(process, base_url)
            return process, temporary, base_url
        except BaseException:
            if process is not None:
                try:
                    await asyncio.shield(self._stop_ephemeral_server(process))
                except Exception:
                    logger.exception("browser_qa_server_start_cleanup_failed")
            temporary.cleanup()
            raise

    @staticmethod
    def _terminate_process_tree_sync(process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=5,
            )
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    return
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)

    async def _stop_ephemeral_server(self, process: subprocess.Popen) -> None:
        await asyncio.to_thread(self._terminate_process_tree_sync, process)

    async def run(
        self,
        db: AsyncSession,
        runtime: AgentRuntime,
        *,
        project_id: str,
        autonomy_mode: str,
        project_code: str | None = None,
    ) -> dict | None:
        capabilities = await runtime.capabilities.list_effective(
            db,
            project_id=project_id,
            role="qa",
        )
        capability = next(
            (
                item
                for item, enabled, roles in capabilities
                if enabled
                and "qa" in roles
                and item.kind == "mcp"
                and any(
                    term in f"{item.name} {item.slug} {item.description}".casefold()
                    for term in ("playwright", "chrome devtools", "chrome-devtools")
                )
            ),
            None,
        )
        if capability is None:
            return None

        channel = self.settings.browser_qa_browser_channel
        base_url = self.settings.browser_qa_base_url.strip()
        if base_url and not _is_local_url(base_url):
            return self._unverified("BROWSER_QA_BASE_URL must be a local http(s) URL.")
        if not self.browser_probe(channel):
            return self._unverified(
                f"Configured browser channel '{channel}' is not installed."
            )

        config = dict(capability.config_json or {})
        env_keys = config.get("env_keys", [])
        if not isinstance(env_keys, list):
            env_keys = []
        environment = await SettingsService().mcp_environment(
            db,
            slug=capability.slug,
            env_keys=env_keys,
        )
        environment["PLAYWRIGHT_BROWSER_CHANNEL"] = channel
        config["env_keys"] = sorted(set(env_keys) | {"PLAYWRIGHT_BROWSER_CHANNEL"})

        async with self.semaphore:
            tools: list[dict] = []
            client = None
            server_process = None
            temporary = None
            try:
                if not base_url:
                    source = self._project_source(project_code or "")
                    if source is None:
                        return self._unverified(
                            "No safe project source directory is available for ephemeral Browser QA."
                        )
                    try:
                        server_process, temporary, base_url = await self._start_ephemeral_server(source)
                    except (OSError, RuntimeError, TimeoutError, ValueError) as exc:
                        return self._unverified(
                            f"Ephemeral app server could not start: {str(exc)[:300]}"
                        )
                client = self.client_factory(
                    config,
                    trust_level=capability.trust_level,
                    environment=environment,
                    timeout_seconds=self.settings.browser_qa_timeout_sec,
                )
                async with asyncio.timeout(self.settings.browser_qa_timeout_sec):
                    await client.__aenter__()
                    tools = await client.list_tools()
                    navigate = _find_tool(tools, "navigate")
                    snapshot = _find_tool(tools, "snapshot")
                    console = _find_tool(tools, "console")
                    page_errors = _find_tool(tools, "page", "error")
                    network = _find_tool(tools, "network", "request")
                    close = _find_tool(tools, "close")
                    if not all((navigate, snapshot, console, network, close)):
                        return self._unverified(
                            "MCP must expose navigation, snapshot, "
                            "console, network, and close tools."
                        )

                    await client.call_tool(
                        navigate["name"],
                        _tool_arguments(navigate, url=base_url, channel=channel),
                        autonomy_mode=autonomy_mode,
                        readonly_browser=True,
                    )
                    snapshot_result = await client.call_tool(
                        snapshot["name"],
                        _tool_arguments(snapshot, channel=channel),
                        autonomy_mode=autonomy_mode,
                        readonly_browser=True,
                    )
                    console_result = await client.call_tool(
                        console["name"],
                        _tool_arguments(console, channel=channel),
                        autonomy_mode=autonomy_mode,
                        readonly_browser=True,
                    )
                    page_result = (
                        await client.call_tool(
                            page_errors["name"],
                            _tool_arguments(page_errors, channel=channel),
                            autonomy_mode=autonomy_mode,
                            readonly_browser=True,
                        )
                        if page_errors is not None
                        else {}
                    )
                    network_result = await client.call_tool(
                        network["name"],
                        _tool_arguments(network, channel=channel),
                        autonomy_mode=autonomy_mode,
                        readonly_browser=True,
                    )
                    console_errors = _tool_error_items(
                        console_result,
                        "errors",
                        "console_errors",
                    )
                    page_error_items = _tool_error_items(
                        page_result,
                        "errors",
                        "page_errors",
                    )
                    failed_network_requests = _failed_network_items(network_result)
                    snapshot_text = _result_text(snapshot_result)
                    if not snapshot_text.strip():
                        return self._unverified(
                            "Browser snapshot returned no page content."
                        )
                    status = (
                        "FAIL"
                        if console_errors or page_error_items or failed_network_requests
                        else "PASS"
                    )
                    summary = (
                        f"Browser {status}: snapshot captured; "
                        f"console errors={len(console_errors)}, "
                        f"page errors={len(page_error_items)}, failed network requests="
                        f"{len(failed_network_requests)}."
                    )
                    return {
                        "status": status,
                        "summary": summary,
                        "console_errors": console_errors[:10],
                        "page_errors": page_error_items[:10],
                        "failed_network_requests": failed_network_requests[:10],
                        "scenarios": [
                            {"name": "local page navigation", "status": "PASS"}
                        ],
                    }
            except (MCPError, TimeoutError, OSError) as exc:
                return self._unverified(
                    f"Browser QA could not complete: {str(exc)[:300]}"
                )
            finally:
                close = _find_tool(tools, "close")
                try:
                    if close is not None:
                        try:
                            async with asyncio.timeout(
                                BROWSER_QA_CLEANUP_TIMEOUT_SEC
                            ):
                                await client.call_tool(
                                    close["name"],
                                    _tool_arguments(close, channel=channel),
                                    autonomy_mode="A",
                                    cleanup=True,
                                )
                        except Exception as exc:
                            logger.warning("browser_qa_tool_cleanup_failed", error=str(exc))
                finally:
                    try:
                        if client is not None:
                            async with asyncio.timeout(
                                BROWSER_QA_CLEANUP_TIMEOUT_SEC
                            ):
                                await client.__aexit__(None, None, None)
                    except Exception as exc:
                        logger.warning("browser_qa_client_cleanup_failed", error=str(exc))
                    finally:
                        if server_process is not None:
                            try:
                                cleanup = asyncio.create_task(
                                    self._stop_ephemeral_server(server_process)
                                )
                                try:
                                    await asyncio.shield(cleanup)
                                except asyncio.CancelledError:
                                    await cleanup
                                    raise
                            except Exception as exc:
                                logger.warning("browser_qa_server_cleanup_failed", error=str(exc))
                        if temporary is not None:
                            try:
                                temporary.cleanup()
                            except OSError as exc:
                                logger.warning("browser_qa_temporary_cleanup_failed", error=str(exc))

    @staticmethod
    def _unverified(reason: str) -> dict:
        return {
            "status": "UNVERIFIED",
            "summary": reason[:400],
            "console_errors": [],
            "page_errors": [],
            "failed_network_requests": [],
            "scenarios": [],
        }

import asyncio
import base64
import binascii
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
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.services.agent_runtime import AgentRuntime
from app.services.execution_broker import PROJECT_CODE_PATTERN
from app.services.mcp_client import MCPClient, MCPError
from app.services.settings_service import SettingsService

BROWSER_QA_SEMAPHORE = asyncio.Semaphore(1)
BROWSER_QA_CLEANUP_TIMEOUT_SEC = 5
BROWSER_QA_VIEWPORTS = ((320, 900), (768, 900), (1280, 900))
MAX_BROWSER_SCREENSHOT_BYTES = 4 * 1024 * 1024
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


def _tool_arguments(
    tool: dict,
    *,
    url: str = "",
    channel: str = "",
    width: int | None = None,
    height: int | None = None,
    script: str = "",
) -> dict[str, Any]:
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
        elif normalized in {"width", "viewportwidth"} and width is not None:
            arguments[key] = width
        elif normalized in {"height", "viewportheight"} and height is not None:
            arguments[key] = height
        elif normalized in {"script", "expression", "function", "code", "javascript"} and script:
            arguments[key] = script
        elif normalized in {"format", "type"}:
            arguments[key] = "png"
        elif normalized in {"fullpage", "fullscreenshot"}:
            arguments[key] = False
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


def _browser_metrics(result: dict) -> dict | None:
    data = result.get("structuredContent", result)
    if isinstance(data, dict):
        for key in ("metrics", "result", "value", "data"):
            nested = data.get(key)
            if isinstance(nested, dict):
                data = nested
                break
    if not isinstance(data, dict) or not {
        "viewport_width",
        "client_width",
        "document_width",
        "horizontal_overflow",
        "broken_anchors",
        "menu_toggle",
    }.issubset(data):
        try:
            data = json.loads(_result_text(result))
        except json.JSONDecodeError:
            return None
    required = {
        "viewport_width",
        "client_width",
        "document_width",
        "horizontal_overflow",
        "broken_anchors",
        "menu_toggle",
    }
    if not required.issubset(data):
        return None
    if (
        not isinstance(data["viewport_width"], int)
        or not isinstance(data["client_width"], int)
        or not isinstance(data["document_width"], int)
        or not isinstance(data["horizontal_overflow"], bool)
        or not isinstance(data["broken_anchors"], list)
        or not isinstance(data["menu_toggle"], bool)
    ):
        return None
    return data


def _save_screenshot(
    source: Path,
    result: dict,
    width: int,
) -> str | None:
    content = result.get("content")
    if not isinstance(content, list):
        return None
    image = next(
        (
            item
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "image"
            and isinstance(item.get("data"), str)
        ),
        None,
    )
    if image is None:
        return None
    extensions = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
    }
    mime_type = image.get("mimeType")
    extension = extensions.get(mime_type)
    if extension is None:
        raise MCPError("Browser screenshot returned an unsupported image type.")
    try:
        image_bytes = base64.b64decode(image["data"], validate=True)
    except (binascii.Error, ValueError) as exc:
        raise MCPError("Browser screenshot returned invalid image data.") from exc
    if not image_bytes or len(image_bytes) > MAX_BROWSER_SCREENSHOT_BYTES:
        raise MCPError("Browser screenshot exceeded the allowed artifact size.")

    artifact_dir = source.parent / "artifacts" / "browser-qa"
    artifact_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid.uuid4().hex[:12]}-{width}{extension}"
    artifact_path = artifact_dir / filename
    artifact_path.write_bytes(image_bytes)
    return artifact_path.relative_to(source.parent).as_posix()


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
    """Runs bounded responsive browser checks through the enabled local browser MCP."""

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
            if any((source / filename).is_file() for filename in ("index.html", "index.htm")):
                return [
                    sys.executable,
                    "-B",
                    "-m",
                    "http.server",
                    str(port),
                    "--bind",
                    host,
                ]
            raise ValueError(
                "No supported app entrypoint found. Configure BROWSER_QA_START_CMD to enable ephemeral Browser QA."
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
    ) -> dict:
        source_dir = self._project_source(project_code) if project_code else None
        if project_code and source_dir is None:
            return self._unverified(
                "No safe project source directory is available for browser evidence."
            )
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
            return self._unverified(
                "No browser QA MCP capability is enabled for the QA role."
            )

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
                    source = source_dir or self._project_source(project_code or "")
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
                    resize = _find_tool(tools, "resize")
                    evaluate = _find_tool(tools, "evaluate")
                    screenshot = _find_tool(tools, "screenshot")
                    close = _find_tool(tools, "close")
                    if not all(
                        (navigate, snapshot, console, network, resize, evaluate, screenshot, close)
                    ):
                        return self._unverified(
                            "MCP must expose navigation, snapshot, resize, evaluate, "
                            "screenshot, console, network, and close tools."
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
                    viewport_results = []
                    screenshots = []
                    for width, height in BROWSER_QA_VIEWPORTS:
                        await client.call_tool(
                            resize["name"],
                            _tool_arguments(
                                resize,
                                channel=channel,
                                width=width,
                                height=height,
                            ),
                            autonomy_mode=autonomy_mode,
                            readonly_browser=True,
                        )
                        metrics_result = await client.call_tool(
                            evaluate["name"],
                            _tool_arguments(
                                evaluate,
                                channel=channel,
                                script=(
                                    "(() => {"
                                    "const root=document.documentElement;"
                                    "const body=document.body;"
                                    "const ids=new Set([...document.querySelectorAll('[id]')].map(e=>e.id));"
                                    "const brokenAnchors=[...document.querySelectorAll('a[href^=\"#\"]')]"
                                    ".map(a=>a.getAttribute('href'))"
                                    ".filter(h=>h&&h.length>1&&!ids.has(decodeURIComponent(h.slice(1))));"
                                    "let menuToggle=true;"
                                    "if(innerWidth<=700){"
                                    "const button=[...document.querySelectorAll('button[aria-controls][aria-expanded]')]"
                                    ".find(b=>document.getElementById(b.getAttribute('aria-controls'))?.tagName==='NAV');"
                                    "if(button){const before=button.getAttribute('aria-expanded');button.click();"
                                    "const opened=button.getAttribute('aria-expanded')!==before;button.click();"
                                    "menuToggle=opened&&button.getAttribute('aria-expanded')===before;}"
                                    "}"
                                    "return {viewport_width:innerWidth,client_width:root.clientWidth,"
                                    "document_width:Math.max(root.scrollWidth,body?.scrollWidth||0),"
                                    "horizontal_overflow:Math.max(root.scrollWidth,body?.scrollWidth||0)>root.clientWidth,"
                                    "broken_anchors:brokenAnchors,menu_toggle:menuToggle};"
                                    "})()"
                                ),
                            ),
                            autonomy_mode=autonomy_mode,
                            readonly_browser=True,
                        )
                        metrics = _browser_metrics(metrics_result)
                        if metrics is None:
                            return self._unverified(
                                f"Browser layout metrics were unavailable at {width}px."
                            )
                        if metrics.get("viewport_width") != width:
                            return self._unverified(
                                f"Browser viewport did not resize to {width}px."
                            )
                        viewport_results.append(metrics)
                        screenshot_result = await client.call_tool(
                            screenshot["name"],
                            _tool_arguments(screenshot, channel=channel),
                            autonomy_mode=autonomy_mode,
                            readonly_browser=True,
                        )
                        if project_code:
                            artifact_path = _save_screenshot(
                                source_dir,
                                screenshot_result,
                                width,
                            )
                            if artifact_path is None:
                                return self._unverified(
                                    f"Browser screenshot was not saved at {width}px."
                                )
                            screenshots.append({"width": width, "path": artifact_path})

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
                    layout_errors = [
                        f"{item['viewport_width']}px: horizontal overflow"
                        for item in viewport_results
                        if item["horizontal_overflow"]
                    ]
                    layout_errors.extend(
                        f"{item['viewport_width']}px: broken in-page anchors "
                        f"({len(item['broken_anchors'])})"
                        for item in viewport_results
                        if item["broken_anchors"]
                    )
                    layout_errors.extend(
                        f"{item['viewport_width']}px: menu toggle failed"
                        for item in viewport_results
                        if not item["menu_toggle"]
                    )
                    status = (
                        "FAIL"
                        if (
                            console_errors
                            or page_error_items
                            or failed_network_requests
                            or layout_errors
                        )
                        else "PASS"
                    )
                    summary = (
                        f"Browser {status}: checked "
                        f"{', '.join(f'{width}px' for width, _ in BROWSER_QA_VIEWPORTS)}; "
                        f"console errors={len(console_errors)}, "
                        f"page errors={len(page_error_items)}, failed network requests="
                        f"{len(failed_network_requests)}, layout issues={len(layout_errors)}."
                    )
                    return {
                        "status": status,
                        "summary": summary,
                        "console_errors": console_errors[:10],
                        "page_errors": page_error_items[:10],
                        "failed_network_requests": failed_network_requests[:10],
                        "layout_errors": layout_errors[:10],
                        "viewports": viewport_results,
                        "screenshots": screenshots,
                        "scenarios": [
                            {"name": "local page navigation", "status": "PASS"},
                            {
                                "name": "responsive layout and navigation",
                                "status": "FAIL" if layout_errors else "PASS",
                            },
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
            "layout_errors": [],
            "viewports": [],
            "screenshots": [],
            "scenarios": [],
        }

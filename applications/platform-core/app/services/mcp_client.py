import asyncio
import json
import os
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Any, Self
from urllib.parse import urljoin

import httpx
import structlog

from app.services.mcp_security import validate_stdio_command
from app.services.url_security import (
    PublicURLValidationError,
    assert_public_host,
    validate_public_https_url,
)

MAX_MCP_MESSAGE_BYTES = 512 * 1024
logger = structlog.get_logger(__name__)


class MCPError(RuntimeError):
    """Raised when an MCP server cannot complete a protocol request."""


class MCPApprovalRequired(PermissionError):
    """Raised when a side-effecting tool requires approval outside autonomy Mode A."""


class MCPClient:
    """Short-lived MCP session; stdio servers are spawned and reaped by the context manager."""

    def __init__(
        self,
        config: dict[str, Any],
        *,
        trust_level: str = "write_requires_approval",
        environment: dict[str, str] | None = None,
        timeout_seconds: float = 15,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self.trust_level = trust_level
        self.environment = environment if environment is not None else os.environ
        self.timeout_seconds = timeout_seconds
        self.transport = transport
        self._process: asyncio.subprocess.Process | None = None
        self._http: httpx.AsyncClient | None = None
        self._sse_context = None
        self._sse_response = None
        self._sse_iterator = None
        self._sse_data_lines: list[str] = []
        self._message_url: str | None = None
        self._session_id: str | None = None
        self._request_id = 0
        self._tools: dict[str, dict] = {}

    async def __aenter__(self) -> Self:
        transport = self.config.get("transport")
        try:
            if transport == "stdio":
                await self._start_stdio()
            elif transport in {"streamable_http", "sse"}:
                await self._start_http(transport)
            else:
                raise MCPError(f"Unsupported MCP transport: {transport}")
            await self._request("initialize", {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "ai-team-lite", "version": "0.1.0"},
            })
            await self._notify("notifications/initialized", {})
        except Exception:
            await self.close()
            raise
        return self

    async def __aexit__(self, exc_type, exc, traceback) -> None:
        await self.close()

    async def list_tools(self) -> list[dict]:
        result = await self._request("tools/list", {})
        tools = result.get("tools", []) if isinstance(result, dict) else []
        if not isinstance(tools, list):
            raise MCPError("MCP tools/list response is invalid.")
        self._tools = {
            tool["name"]: tool
            for tool in tools
            if isinstance(tool, dict) and isinstance(tool.get("name"), str)
        }
        return list(self._tools.values())

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        autonomy_mode: str = "A",
        cleanup: bool = False,
        readonly_browser: bool = False,
    ) -> dict:
        if name not in self._tools:
            await self.list_tools()
        tool = self._tools.get(name)
        if tool is None:
            raise MCPError(f"MCP tool is not available: {name}")
        if cleanup and not any(token in name.casefold() for token in ("close", "stop", "shutdown")):
            raise MCPError("Cleanup bypass is limited to browser close/stop tools.")
        read_only = bool((tool.get("annotations") or {}).get("readOnlyHint", False))
        browser_observation = readonly_browser and any(
            token in name.casefold()
            for token in (
                "navigate",
                "snapshot",
                "console",
                "network",
                "page_error",
                "pageerror",
                "resize",
                "screenshot",
                "evaluate",
            )
        )
        if not cleanup and not read_only and not browser_observation and (
            self.trust_level == "read_only" or autonomy_mode.upper() != "A"
        ):
            raise MCPApprovalRequired(
                f"MCP tool {name} has side effects and requires approval in Mode {autonomy_mode}."
            )
        return await self._request(
            "tools/call",
            {"name": name, "arguments": arguments},
        )

    async def close(self) -> None:
        cancelled = False
        sse_context, self._sse_context = self._sse_context, None
        self._sse_response = None
        self._sse_iterator = None
        self._sse_data_lines.clear()
        self._message_url = None
        self._session_id = None
        try:
            if sse_context is not None:
                await sse_context.__aexit__(None, None, None)
        except asyncio.CancelledError:
            cancelled = True
        except Exception as exc:
            logger.warning("mcp_sse_close_failed", error=str(exc))
        finally:
            http, self._http = self._http, None
            try:
                if http is not None:
                    await http.aclose()
            except asyncio.CancelledError:
                cancelled = True
            except Exception as exc:
                logger.warning("mcp_http_close_failed", error=str(exc))
            finally:
                process, self._process = self._process, None
                if process is not None:
                    process_cleanup = asyncio.create_task(
                        self._close_stdio_process(process)
                    )
                    try:
                        await asyncio.shield(process_cleanup)
                    except asyncio.CancelledError:
                        cancelled = True
                        await process_cleanup
        if cancelled:
            raise asyncio.CancelledError

    @staticmethod
    async def _close_stdio_process(process: asyncio.subprocess.Process) -> None:
        if process.stdin and not process.stdin.is_closing():
            try:
                process.stdin.close()
            except OSError:
                pass
        if os.name == "nt":
            await asyncio.to_thread(
                subprocess.run,
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                check=False,
                timeout=5,
            )
            try:
                await asyncio.wait_for(process.wait(), timeout=1)
            except TimeoutError:
                process.kill()
                await process.wait()
            return
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            await process.wait()
            return
        try:
            await asyncio.wait_for(process.wait(), timeout=1)
        except TimeoutError:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
            return
        return

    async def _start_stdio(self) -> None:
        command = self.config.get("command")
        args = self.config.get("args", [])
        env_keys = self.config.get("env_keys", [])
        if not isinstance(command, str) or not command or not isinstance(args, list):
            raise MCPError("Invalid stdio MCP configuration.")
        try:
            command = validate_stdio_command(command)
        except ValueError as exc:
            raise MCPError(str(exc)) from exc
        executable = shutil.which(command)
        if executable is None and Path(command).is_file():
            executable = str(Path(command).resolve())
        if not executable:
            raise MCPError(f"MCP command is not installed: {command}")
        if Path(executable).suffix.casefold() in {".bat", ".cmd"}:
            raise MCPError("MCP stdio commands must be executable files, not batch scripts.")
        if not all(isinstance(arg, str) for arg in args):
            raise MCPError("MCP command arguments must be strings.")
        allowed_env = {
            key: self.environment[key]
            for key in env_keys
            if isinstance(key, str) and key in self.environment
        }
        self._process = await asyncio.create_subprocess_exec(
            executable,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=allowed_env,
            limit=MAX_MCP_MESSAGE_BYTES,
            **(
                {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
                if os.name == "nt"
                else {"start_new_session": True}
            ),
        )

    async def _start_http(self, transport: str) -> None:
        url = self.config.get("url")
        url = await self._validate_remote_url(url)
        self.config["url"] = url
        self._http = httpx.AsyncClient(
            timeout=self.timeout_seconds,
            transport=self.transport,
            follow_redirects=False,
            trust_env=False,
            headers={"Accept": "application/json, text/event-stream"},
        )
        if transport == "sse":
            self._sse_context = self._http.stream(
                "GET",
                url,
                headers={"Accept": "text/event-stream"},
            )
            self._sse_response = await self._sse_context.__aenter__()
            status_code = getattr(self._sse_response, "status_code", None)
            if not isinstance(status_code, int) or status_code >= 300:
                raise MCPError(f"MCP SSE endpoint returned HTTP {status_code or 'unknown'}.")
            self._sse_iterator = self._sse_response.aiter_lines().__aiter__()
            self._message_url = await self._read_sse_endpoint()

    async def _request(self, method: str, params: dict) -> dict:
        self._request_id += 1
        message = {"jsonrpc": "2.0", "id": self._request_id, "method": method, "params": params}
        if self._process is not None:
            return await self._stdio_request(message)
        if self.config["transport"] == "sse":
            return await self._sse_request(message)
        return await self._http_request(message)

    async def _notify(self, method: str, params: dict) -> None:
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if self._process is not None:
            await self._stdio_send(message)
        elif self.config["transport"] == "streamable_http":
            await self._post_http(message, expect_response=False)
        else:
            if self._http is None or not self._message_url:
                raise MCPError("MCP SSE channel is not open.")
            message_url = await self._validate_remote_url(self._message_url)
            response = await self._http.post(message_url, json=message)
            status_code = getattr(response, "status_code", None)
            if not isinstance(status_code, int) or status_code >= 300:
                code = status_code if status_code is not None else "unknown"
                raise MCPError(f"MCP SSE message endpoint returned HTTP {code}.")

    async def _stdio_send(self, message: dict) -> None:
        if not self._process or not self._process.stdin:
            raise MCPError("MCP stdio process is not running.")
        payload = json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n"
        self._process.stdin.write(payload)
        await asyncio.wait_for(self._process.stdin.drain(), timeout=self.timeout_seconds)

    async def _stdio_request(self, message: dict) -> dict:
        deadline = asyncio.get_running_loop().time() + self.timeout_seconds
        remaining = self._remaining(deadline)
        await asyncio.wait_for(
            self._stdio_send(message),
            timeout=remaining,
        )
        if not self._process or not self._process.stdout:
            raise MCPError("MCP stdio process is not running.")
        while True:
            remaining = self._remaining(deadline)
            line = await asyncio.wait_for(
                self._process.stdout.readline(),
                timeout=remaining,
            )
            if not line:
                raise MCPError("MCP stdio server exited before replying.")
            if len(line) > MAX_MCP_MESSAGE_BYTES:
                raise MCPError("MCP stdio response exceeds 512 KB.")
            try:
                response = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise MCPError("MCP stdio server returned invalid JSON-RPC.") from exc
            if response.get("id") != message["id"]:
                continue
            return self._result(response)

    async def _http_request(self, message: dict) -> dict:
        return await self._post_http(message, expect_response=True)

    async def _post_http(self, message: dict, *, expect_response: bool) -> dict:
        if not self._http:
            raise MCPError("MCP HTTP client is not open.")
        headers = {}
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        response = await self._http.post(self.config["url"], json=message, headers=headers)
        if response.status_code >= 300:
            raise MCPError(f"MCP HTTP endpoint returned HTTP {response.status_code}.")
        self._session_id = response.headers.get("Mcp-Session-Id", self._session_id)
        if not expect_response or response.status_code == 202 or not response.content:
            return {}
        return self._decode_http_response(response)

    async def _sse_request(self, message: dict) -> dict:
        if not self._http or not self._message_url or not self._sse_response:
            raise MCPError("MCP SSE channel is not open.")
        message_url = await self._validate_remote_url(self._message_url)
        response = await self._http.post(message_url, json=message)
        status_code = getattr(response, "status_code", None)
        if not isinstance(status_code, int) or status_code >= 300:
            code = status_code if status_code is not None else "unknown"
            raise MCPError(f"MCP SSE message endpoint returned HTTP {code}.")
        if message.get("id") is None:
            return {}
        return await self._read_sse_response(message["id"])

    async def _read_sse_endpoint(self) -> str:
        if self._sse_iterator is None:
            raise MCPError("MCP SSE response is not available.")
        while True:
            line = await asyncio.wait_for(
                anext(self._sse_iterator),
                timeout=self.timeout_seconds,
            )
            if line.startswith("data:"):
                endpoint = line[5:].strip()
                if endpoint:
                    return await self._validate_remote_url(
                        urljoin(self.config["url"], endpoint)
                    )

    async def _read_sse_response(self, request_id: int) -> dict:
        if self._sse_iterator is None:
            raise MCPError("MCP SSE response is not available.")
        deadline = asyncio.get_running_loop().time() + self.timeout_seconds
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError("MCP SSE response timed out.")
            line = await asyncio.wait_for(anext(self._sse_iterator), timeout=remaining)
            if line.startswith("data:"):
                self._sse_data_lines.append(line[5:].strip())
            elif not line and self._sse_data_lines:
                payload = "\n".join(self._sse_data_lines)
                self._sse_data_lines.clear()
                try:
                    data = json.loads(payload)
                except json.JSONDecodeError as exc:
                    raise MCPError("MCP SSE response contains invalid JSON.") from exc
                if data.get("id") == request_id:
                    return self._result(data)

    @staticmethod
    def _decode_http_response(response: httpx.Response) -> dict:
        if len(response.content) > MAX_MCP_MESSAGE_BYTES:
            raise MCPError("MCP HTTP response exceeds 512 KB.")
        content_type = response.headers.get("content-type", "")
        if "json" in content_type.casefold():
            try:
                return MCPClient._result(response.json())
            except (json.JSONDecodeError, ValueError) as exc:
                raise MCPError("MCP HTTP response contains invalid JSON.") from exc
        for line in response.text.splitlines():
            if line.startswith("data:"):
                try:
                    return MCPClient._result(json.loads(line[5:].strip()))
                except (json.JSONDecodeError, ValueError) as exc:
                    raise MCPError("MCP SSE response contains invalid JSON.") from exc
        raise MCPError("MCP server did not return a JSON-RPC response.")

    @staticmethod
    def _result(response: dict) -> dict:
        if "error" in response:
            error = response["error"]
            raise MCPError(str(error.get("message", "MCP request failed.")))
        result = response.get("result", {})
        if not isinstance(result, dict):
            raise MCPError("MCP response result must be an object.")
        return result

    async def _validate_remote_url(self, value: str | None) -> str:
        try:
            checked_url = validate_public_https_url(value)
            await assert_public_host(
                checked_url,
                transport=self.transport,
                timeout_seconds=min(self.timeout_seconds, 10),
            )
        except PublicURLValidationError as exc:
            raise MCPError(str(exc)) from exc
        return checked_url

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise TimeoutError("MCP stdio response timed out.")
        return remaining

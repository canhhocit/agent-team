import asyncio
import re
from typing import Any

from app.services.agent_runtime import AgentRuntime
from app.services.mcp_client import MCPClient, MCPError
from app.services.settings_service import SettingsService
from sqlalchemy.ext.asyncio import AsyncSession

MAX_DOCUMENT_LINKS = 8
MAX_DOCUMENT_CHARS = 3000
MAX_EXTERNAL_DOC_CONTEXT_CHARS = 12000
GOOGLE_DOC_URL = re.compile(
    r"https?://docs\.google\.com/(document|spreadsheets)/d/([A-Za-z0-9_-]+)[^\s<>]*",
    re.IGNORECASE,
)


def _extract_google_links(text: str) -> list[tuple[str, str, str]]:
    links: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for match in GOOGLE_DOC_URL.finditer(text):
        url = match.group(0).rstrip(".,);]")
        if url in seen:
            continue
        seen.add(url)
        kind = "document" if match.group(1).casefold() == "document" else "spreadsheet"
        links.append((url, match.group(2), kind))
    return links


def _matching_capability(capabilities: list, kind: str):
    kind_terms = {
        "document": ("doc", "document"),
        "spreadsheet": ("sheet", "spreadsheet"),
    }
    matches = []
    for capability, enabled, roles in capabilities:
        if not enabled or "ba" not in roles or capability.kind != "mcp":
            continue
        description = (
            f"{capability.name} {capability.description} "
            f"{capability.source_url}"
        ).casefold()
        if "google" in description and any(
            term in description for term in kind_terms[kind] + ("drive",)
        ):
            matches.append(capability)
    return matches[0] if matches else None


def _select_read_tool(tools: list[dict], kind: str) -> dict | None:
    terms = ("document", "doc") if kind == "document" else ("spreadsheet", "sheet")
    read_actions = {"read", "get", "fetch", "export", "list"}
    write_actions = {
        "write",
        "update",
        "create",
        "delete",
        "append",
        "clear",
        "batch",
        "batch_update",
    }
    candidates = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name", "")
        if not isinstance(name, str):
            continue
        name_tokens = set(re.findall(r"[a-z]+", name.casefold()))
        annotations = tool.get("annotations")
        if isinstance(annotations, dict) and annotations:
            if annotations.get("readOnlyHint") is not True:
                continue
        elif name_tokens & write_actions or not name_tokens & read_actions:
            continue
        name_lower = name.casefold()
        if any(term in name_lower for term in terms):
            candidates.append(tool)
    return candidates[0] if candidates else None


def _tool_arguments(
    tool: dict, url: str, resource_id: str, kind: str
) -> dict[str, Any] | None:
    schema = tool.get("inputSchema") or {}
    properties = schema.get("properties") or {}
    if not isinstance(properties, dict):
        return None
    arguments: dict[str, Any] = {}
    for key in properties:
        normalized = key.casefold()
        if normalized in {"url", "document_url", "spreadsheet_url", "link"}:
            arguments[key] = url
        elif normalized in {
            "id",
            "document_id",
            "spreadsheet_id",
            "file_id",
            "documentid",
            "spreadsheetid",
        }:
            arguments[key] = resource_id
        elif normalized in {"range", "range_a1", "a1_range"} and kind == "spreadsheet":
            arguments[key] = "A1:Z100"
    required = schema.get("required", [])
    if any(key not in arguments for key in required):
        return None
    return arguments


def _result_text(result: dict) -> str:
    content = result.get("content")
    if isinstance(content, list):
        chunks = [
            item.get("text", "")
            for item in content
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        if chunks:
            return "\n".join(chunks)
    structured = result.get("structuredContent")
    if structured is not None:
        return str(structured)
    return str(result)


async def _read_link(
    db: AsyncSession,
    runtime: AgentRuntime, capability, url: str, resource_id: str, kind: str
) -> str:
    env_keys = (capability.config_json or {}).get("env_keys", [])
    environment = await SettingsService().mcp_environment(
        db,
        slug=capability.slug,
        env_keys=env_keys,
    )
    missing_keys = [key for key in env_keys if isinstance(key, str) and not environment.get(key)]
    if missing_keys:
        return (
            f"[{kind} {url}: not read; missing OAuth/config credentials: "
            f"{', '.join(missing_keys)}.]"
        )
    try:
        async with MCPClient(
            capability.config_json,
            trust_level=capability.trust_level,
            environment=environment,
        ) as client:
            tools = await client.list_tools()
            tool = _select_read_tool(tools, kind)
            if tool is None:
                return f"[{kind} {url}: not read; no matching read-only MCP tool.]"
            arguments = _tool_arguments(tool, url, resource_id, kind)
            if arguments is None:
                return (
                    f"[{kind} {url}: not read; MCP tool requires "
                    "unsupported parameters.]"
                )
            result = await client.call_tool(
                tool["name"],
                arguments,
                autonomy_mode="B",
            )
    except (MCPError, TimeoutError, OSError) as exc:
        return f"[{kind} {url}: not read; MCP error: {str(exc)[:240]}]"
    return f"[{kind} {url}]\n{_result_text(result)[:MAX_DOCUMENT_CHARS]}"


async def load_external_docs_context(
    db: AsyncSession,
    runtime: AgentRuntime,
    *,
    project_id: str,
    prompt: str,
) -> str:
    links = _extract_google_links(prompt)
    if not links:
        return ""
    capabilities = await runtime.capabilities.list_effective(
        db,
        project_id=project_id,
        role="ba",
    )
    sections = [""] * min(len(links), MAX_DOCUMENT_LINKS)
    requests = []
    for index, (url, resource_id, kind) in enumerate(links[:MAX_DOCUMENT_LINKS]):
        capability = _matching_capability(capabilities, kind)
        if capability is None:
            sections[index] = (
                f"[{kind} {url}: not read; no enabled Google Docs/Sheets MCP "
                "capability for BA.]"
            )
            continue
        requests.append((index, capability, url, resource_id, kind))

    async def read_item(item: tuple[int, Any, str, str, str]) -> str:
        _, capability, url, resource_id, kind = item
        return await _read_link(db, runtime, capability, url, resource_id, kind)

    semaphore = asyncio.Semaphore(2)

    async def read_bounded(item: tuple[int, Any, str, str, str]) -> str:
        async with semaphore:
            return await read_item(item)

    results = await asyncio.gather(
        *(read_bounded(item) for item in requests), return_exceptions=True
    )
    for item, result in zip(requests, results, strict=True):
        index, _, url, _, kind = item
        if isinstance(result, Exception):
            sections[index] = (
                f"[{kind} {url}: not read; MCP request failed: {str(result)[:240]}]"
            )
        else:
            sections[index] = result
    if len(links) > MAX_DOCUMENT_LINKS:
        sections.append(
            f"[Only the first {MAX_DOCUMENT_LINKS} Google document links were read.]"
        )
    return "\n\n".join(sections)[:MAX_EXTERNAL_DOC_CONTEXT_CHARS]

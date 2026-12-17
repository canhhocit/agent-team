import json
import sys
from pathlib import Path

import httpx
import pytest
from app.db.base import Base
from app.models.tables import Capability, Project
from app.services.capability_service import (
    CapabilityInstallError,
    CapabilityService,
)
from app.services.mcp_client import MCPApprovalRequired, MCPClient, MCPError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


@pytest.fixture
async def capability_db(tmp_path: Path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'capabilities.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        yield db
    await engine.dispose()


def _mock_transport(body: bytes, content_type: str = "text/markdown") -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"content-type": content_type})

    return httpx.MockTransport(handler)


async def test_skill_install_requires_preview_then_confirm_and_resolves_by_scope(
    capability_db,
    tmp_path,
):
    project = Project(
        code="cap-project",
        name="Capability project",
        workspace_path=str(tmp_path / "workspace" / "cap-project"),
    )
    other_project = Project(
        code="other-project",
        name="Other project",
        workspace_path=str(tmp_path / "workspace" / "other-project"),
    )
    capability_db.add_all([project, other_project])
    await capability_db.commit()
    skill = (
        b"---\n"
        b"name: Auth Skill\n"
        b"description: Help implement JWT login and OAuth.\n"
        b"roles: [ba, dev]\n"
        b"---\n"
        b"Follow the authentication and token validation checklist.\n"
    )
    service = CapabilityService(root=tmp_path, transport=_mock_transport(skill))

    preview = await service.preview_install(
        "https://example.test/skills/auth/SKILL.md"
    )
    assert preview["kind"] == "skill"
    assert preview["name"] == "Auth Skill"
    assert not (tmp_path / "skills" / "auth-skill" / "SKILL.md").exists()
    assert await capability_db.scalar(select(Capability)) is None

    capability = await service.confirm_install(
        capability_db,
        preview_token=preview["preview_token"],
        roles=["ba"],
        global_enabled=False,
        project_id=str(project.id),
    )
    skill_path = tmp_path / "skills" / "auth-skill" / "SKILL.md"
    assert skill_path.is_file()
    assert capability.global_enabled is False

    project_entries = await service.list_effective(
        capability_db,
        project_id=str(project.id),
        role="ba",
    )
    other_entries = await service.list_effective(
        capability_db,
        project_id=str(other_project.id),
        role="ba",
    )
    assert project_entries[0][1] is True
    assert other_entries[0][1] is False
    assert await service.list_effective(
        capability_db,
        project_id=str(project.id),
        role="dev",
    ) == []

    matched = await service.resolve_skill_context(
        capability_db,
        project_id=str(project.id),
        role="ba",
        task_context="Implement JWT login safely.",
    )
    unrelated = await service.resolve_skill_context(
        capability_db,
        project_id=str(project.id),
        role="ba",
        task_context="Build a weather dashboard.",
    )
    assert "Follow the authentication" in matched
    assert "Follow the authentication" not in unrelated
    assert "Auth Skill" in unrelated


async def test_mcp_install_persists_config_only_after_confirmation(capability_db, tmp_path):
    config = {
        "name": "Local Reader",
        "transport": "stdio",
        "command": sys.executable,
        "args": ["-c", "print('this must not run during install')"],
        "env_keys": ["MCP_TOKEN"],
        "roles": ["ba"],
    }
    service = CapabilityService(
        root=tmp_path,
        transport=_mock_transport(json.dumps(config).encode(), "application/json"),
    )

    preview = await service.preview_install("https://example.test/local-reader.json")

    assert preview["kind"] == "mcp"
    assert not (tmp_path / "configs" / "mcp.json").exists()
    capability = await service.confirm_install(
        capability_db,
        preview_token=preview["preview_token"],
        roles=["ba"],
        global_enabled=True,
    )
    stored = json.loads((tmp_path / "configs" / "mcp.json").read_text(encoding="utf-8"))
    assert stored[capability.slug]["command"] == sys.executable
    assert stored[capability.slug]["env_keys"] == ["MCP_TOKEN"]


async def test_mcp_stdio_server_closes_after_tool_call_and_guards_side_effects(tmp_path):
    marker = tmp_path / "closed.txt"
    server_script = (
        "import json,pathlib,sys\n"
        "marker=pathlib.Path(sys.argv[1])\n"
        "for line in sys.stdin:\n"
        " message=json.loads(line)\n"
        " method=message.get('method')\n"
        " if 'id' not in message: continue\n"
        " if method=='initialize': result={'protocolVersion':'2025-03-26','capabilities':{},'serverInfo':{'name':'fake','version':'1'}}\n"
        " elif method=='tools/list': result={'tools':[{'name':'read','annotations':{'readOnlyHint':True}},{'name':'write','annotations':{'readOnlyHint':False}}]}\n"
        " else: result={'content':[{'type':'text','text':'ok'}]}\n"
        " print(json.dumps({'jsonrpc':'2.0','id':message['id'],'result':result}),flush=True)\n"
        "marker.write_text('closed')\n"
    )
    config = {
        "transport": "stdio",
        "command": sys.executable,
        "args": ["-c", server_script, str(marker)],
        "env_keys": [],
    }

    async with MCPClient(config, trust_level="write_requires_approval", environment={}) as client:
        tools = await client.list_tools()
        assert [tool["name"] for tool in tools] == ["read", "write"]
        result = await client.call_tool(
            "read",
            {},
            autonomy_mode="B",
        )
        assert result["content"][0]["text"] == "ok"
        with pytest.raises(MCPApprovalRequired):
            await client.call_tool("write", {}, autonomy_mode="B")

    assert marker.read_text(encoding="utf-8") == "closed"


@pytest.mark.parametrize("command", ["cmd.exe", "powershell", "bash", "zsh", "run.cmd"])
def test_mcp_preview_rejects_shell_commands_and_empty_slugs(command):
    config = {
        "name": "Local Reader",
        "slug": "safe-name",
        "transport": "stdio",
        "command": command,
        "args": [],
    }
    with pytest.raises(CapabilityInstallError, match="approved runners|batch"):
        CapabilityService._parse_mcp_json(
            "https://example.test/config.json",
            json.dumps(config),
        )

    config.update(command="python", name="!!!", slug="")
    with pytest.raises(CapabilityInstallError, match="valid slug"):
        CapabilityService._parse_mcp_json(
            "https://example.test/config.json",
            json.dumps(config),
        )


@pytest.mark.parametrize("command", ["cmd.exe", "bash", "powershell.exe"])
async def test_mcp_client_rejects_shell_commands_before_spawn(command):
    client = MCPClient(
        {"transport": "stdio", "command": command, "args": []},
        environment={},
    )
    with pytest.raises(MCPError, match="approved runners"):
        await client._start_stdio()
    assert client._process is None


async def test_mcp_sse_rejects_private_message_endpoint():
    client = MCPClient(
        {"transport": "sse", "url": "https://example.test/events"},
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )

    async def endpoint_lines():
        yield "data: http://127.0.0.1/private"

    client._sse_iterator = endpoint_lines().__aiter__()
    with pytest.raises(MCPError, match="HTTPS|private"):
        await client._read_sse_endpoint()


async def test_mcp_http_rejects_private_initial_endpoint():
    client = MCPClient(
        {"transport": "streamable_http", "url": "https://127.0.0.1/mcp"},
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )
    with pytest.raises(MCPError, match="private"):
        await client._start_http("streamable_http")
    assert client._http is None


async def test_stdio_request_uses_one_deadline_for_notification_spam():
    class SpamReader:
        async def readline(self):
            return b'{"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n'

    class FakeStdin:
        def write(self, payload):
            return None

        async def drain(self):
            return None

        def is_closing(self):
            return False

        def close(self):
            return None

    class FakeProcess:
        stdin = FakeStdin()
        stdout = SpamReader()

    client = MCPClient(
        {"transport": "stdio", "command": "python", "args": []},
        timeout_seconds=0.02,
        environment={},
    )
    client._process = FakeProcess()
    with pytest.raises(TimeoutError, match="timed out"):
        await client._stdio_request(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/list", "params": {}}
        )


async def test_mcp_close_reaps_stdio_even_if_sse_and_http_close_fail(monkeypatch):
    class BrokenSSEContext:
        async def __aexit__(self, *args):
            raise RuntimeError("SSE close failed")

    class BrokenHTTP:
        async def aclose(self):
            raise RuntimeError("HTTP close failed")

    process = object()
    reaped = []
    client = MCPClient({"transport": "sse"})
    client._sse_context = BrokenSSEContext()
    client._http = BrokenHTTP()
    client._process = process

    async def close_process(candidate):
        reaped.append(candidate)

    monkeypatch.setattr(client, "_close_stdio_process", close_process)
    await client.close()

    assert reaped == [process]
    assert client._process is None


async def test_skill_context_matches_vietnamese_keywords(capability_db, tmp_path):
    project = Project(
        code="vietnamese-project",
        name="Vietnamese project",
        workspace_path=str(tmp_path / "workspace"),
    )
    capability_db.add(project)
    await capability_db.commit()
    content = (
        "---\n"
        "name: Hướng dẫn xử lý lỗi\n"
        "description: Hỗ trợ sửa lỗi tiếng Việt\n"
        "roles: [dev]\n"
        "---\n"
        "Ưu tiên xử lý lỗi theo log và bổ sung kiểm thử.\n"
    ).encode()
    service = CapabilityService(root=tmp_path, transport=_mock_transport(content))
    preview = await service.preview_install(
        "https://example.test/skills/vietnamese/SKILL.md"
    )
    await service.confirm_install(
        capability_db,
        preview_token=preview["preview_token"],
        roles=["dev"],
        global_enabled=True,
    )

    context = await service.resolve_skill_context(
        capability_db,
        project_id=str(project.id),
        role="dev",
        task_context="Hãy sửa lỗi tiếng Việt.",
    )
    assert "Ưu tiên xử lý lỗi" in context
    assert "Hướng dẫn xử lý lỗi" in context

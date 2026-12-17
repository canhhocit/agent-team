import json
import sys
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.base import Base
from app.models.tables import Capability, Project
from app.services.capability_service import CapabilityService
from app.services.mcp_client import MCPApprovalRequired, MCPClient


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

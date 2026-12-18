import uuid
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1 import capabilities as capabilities_api
from app.api.v1 import settings as settings_api
from app.core.config import get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.tables import Capability
from app.services.capability_service import CapabilityService


@pytest.fixture
async def catalog_client(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'catalog.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://127.0.0.1",
        headers={"X-Internal-Token": get_settings().internal_api_token},
    ) as client:
        yield client, factory
    app.dependency_overrides.clear()
    await engine.dispose()


def test_starter_catalog_is_bundled_and_has_expected_presets():
    service = CapabilityService(root=Path(__file__).resolve().parents[3])
    presets = service.catalog()
    slugs = {preset["slug"] for preset in presets}
    assert {
        "fastapi-clean-architecture",
        "pytest-evidence-tdd",
        "python-security-review",
        "google-docs-sheets",
        "playwright-browser-qa",
        "context7-docs",
    } <= slugs


async def test_catalog_preview_is_two_step_and_mcp_test_closes_in_finally(
    catalog_client, monkeypatch
):
    client, factory = catalog_client
    catalog = await client.get("/api/v1/capabilities/catalog")
    assert catalog.status_code == 200
    assert any(item["slug"] == "context7-docs" for item in catalog.json())
    preview = await client.post(
        "/api/v1/capabilities/catalog/context7-docs/preview"
    )
    assert preview.status_code == 200
    preview_token = preview.json()["preview_token"]
    assert not (await client.get("/api/v1/capabilities/catalog")).json()[-1]["installed"]

    async with factory() as db:
        capability = Capability(
            id=uuid.uuid4(),
            slug="mock-reader",
            name="Mock Reader",
            kind="mcp",
            source_url="catalog://mock-reader",
            description="A test MCP server",
            config_json={"transport": "stdio", "command": "python", "env_keys": []},
            default_roles_json=["dev"],
            trust_level="read_only",
        )
        db.add(capability)
        await db.commit()
        capability_id = capability.id

    class FakeMCPClient:
        closed = False

        def __init__(self, *_args, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def list_tools(self):
            return [{"name": "read_docs"}, {"name": "search_docs"}]

        async def close(self):
            type(self).closed = True

    monkeypatch.setattr(capabilities_api, "MCPClient", FakeMCPClient)
    result = await client.post(f"/api/v1/capabilities/{capability_id}/test")
    assert result.status_code == 200
    assert result.json()["tools"] == ["read_docs", "search_docs"]
    assert FakeMCPClient.closed is True
    assert preview_token


async def test_mcp_test_reports_status_when_required_env_is_missing(catalog_client):
    client, factory = catalog_client
    async with factory() as db:
        capability = Capability(
            id=uuid.uuid4(),
            slug="missing-env-mcp",
            name="Missing Env MCP",
            kind="mcp",
            source_url="stdio://missing-env",
            description="Needs one local variable",
            config_json={
                "transport": "stdio",
                "command": "python",
                "env_keys": ["AI_TEAM_TEST_MISSING_ENV_92817"],
            },
            default_roles_json=["dev"],
            trust_level="read_only",
        )
        db.add(capability)
        await db.commit()
        capability_id = capability.id

    response = await client.post(f"/api/v1/capabilities/{capability_id}/test")
    assert response.status_code == 200
    assert response.json()["status"] == "ERROR"
    assert response.json()["missing_env_keys"] == ["AI_TEAM_TEST_MISSING_ENV_92817"]


async def test_mcp_test_rejects_non_loopback_before_spawning(catalog_client, monkeypatch):
    _, factory = catalog_client
    async with factory() as db:
        capability = Capability(
            id=uuid.uuid4(),
            slug="remote-test-mcp",
            name="Remote Test MCP",
            kind="mcp",
            source_url="stdio://remote-test",
            description="Must only run locally",
            config_json={"transport": "stdio", "command": "python", "env_keys": []},
            default_roles_json=["dev"],
            trust_level="read_only",
        )
        db.add(capability)
        await db.commit()
        capability_id = capability.id

    def forbidden_client(*_args, **_kwargs):
        raise AssertionError("MCP process must not start for a non-loopback client.")

    monkeypatch.setattr(capabilities_api, "MCPClient", forbidden_client)
    remote = AsyncClient(
        transport=ASGITransport(app=app, client=("192.0.2.10", 12345)),
        base_url="http://127.0.0.1",
        headers={"X-Internal-Token": get_settings().internal_api_token},
    )
    async with remote:
        response = await remote.post(f"/api/v1/capabilities/{capability_id}/test")
    assert response.status_code == 403


async def test_test_llm_uses_short_ping_and_returns_no_secret(catalog_client, monkeypatch):
    client, _ = catalog_client
    captured = {}

    class FakeGateway:
        async def chat_completion(self, _db, **kwargs):
            captured.update(kwargs)
            return {"content": "pong"}

    monkeypatch.setattr(settings_api, "LLMGatewayClient", FakeGateway)
    result = await client.post("/api/v1/settings/test-llm")
    assert result.status_code == 200
    assert result.json()["ok"] is True
    assert captured["max_tokens"] == 16
    assert captured["role"] == "qa"
    assert "secret" not in result.text.casefold()

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.v1 import settings as settings_api
from app.core.config import get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.tables import AppSetting, Capability
from app.services.settings_service import SettingsService
from app.services.workflow_runner import WorkflowRunner


@pytest.fixture
async def settings_client(tmp_path: Path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'settings.db'}")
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


async def test_settings_are_loopback_only_and_secrets_stay_masked(
    settings_client, monkeypatch
):
    client, factory = settings_client
    monkeypatch.setenv("DOCS_ACCESS_TOKEN", "super-secret-token")
    async with factory() as db:
        capability = Capability(
            slug="docs-mcp",
            name="Docs MCP",
            kind="mcp",
            source_url="stdio://docs",
            description="Docs test",
            config_json={"transport": "stdio", "command": "python", "env_keys": ["DOCS_ACCESS_TOKEN"]},
            default_roles_json=["ba"],
        )
        db.add(capability)
        await db.commit()

    denied = await client.get(
        "/api/v1/settings",
        headers={"X-Internal-Token": get_settings().internal_api_token},
    )
    assert denied.status_code == 200
    remote = AsyncClient(
        transport=ASGITransport(app=app, client=("192.0.2.10", 12345)),
        base_url="http://127.0.0.1",
        headers={"X-Internal-Token": get_settings().internal_api_token},
    )
    async with remote:
        blocked = await remote.get("/api/v1/settings")
    assert blocked.status_code == 403

    current = denied.json()["mcp_env"]["docs-mcp"]["DOCS_ACCESS_TOKEN"]
    assert current["is_set"] is True
    assert current["masked"].endswith("oken")
    assert "super-secret-token" not in denied.text

    updated = await client.put(
        "/api/v1/settings",
        json={
            "models": {"BA_MODEL": "gpt-4o-mini"},
            "mcp_env": {"docs-mcp": {"DOCS_ACCESS_TOKEN": current["masked"]}},
        },
    )
    assert updated.status_code == 200
    assert updated.json()["models"]["BA_MODEL"] == "gpt-4o-mini"
    assert updated.json()["mcp_env"]["docs-mcp"]["DOCS_ACCESS_TOKEN"] == current
    async with factory() as db:
        assert await SettingsService().model_for_role(db, "ba") == "gpt-4o-mini"
        assert await db.scalar(
            select(AppSetting).where(AppSetting.key == "MCP_ENV_DOCS-MCP_DOCS_ACCESS_TOKEN")
        ) is None


async def test_test_llm_reports_mocked_result_and_uses_configured_model(settings_client, monkeypatch):
    client, _factory = settings_client
    captured = {}

    class FakeGateway:
        async def chat_completion(self, _db, **kwargs):
            captured.update(kwargs)
            return {"content": "pong"}

    monkeypatch.setattr(settings_api, "LLMGatewayClient", FakeGateway)
    changed = await client.put(
        "/api/v1/settings",
        json={"models": {"QA_MODEL": "custom-qa-model"}},
    )
    assert changed.status_code == 200
    response = await client.post("/api/v1/settings/test-llm")
    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert captured["model_alias"] == "custom-qa-model"
    assert captured["max_tokens"] == 16
    assert "api_key" not in response.text.casefold()


@pytest.mark.parametrize("value", [True, False])
async def test_numeric_settings_reject_boolean_values(settings_client, value):
    client, _factory = settings_client
    response = await client.put(
        "/api/v1/settings",
        json={"limits": {"MAX_TOKENS_PER_TASK": value}},
    )
    assert response.status_code == 422
    assert "must be an integer" in response.json()["detail"]


def test_apply_runtime_is_safe_without_running_event_loop(monkeypatch):
    class RunnerStub:
        async def notify_concurrency_change(self):
            return None

    monkeypatch.setattr(WorkflowRunner, "_instance", RunnerStub())
    settings = get_settings()
    monkeypatch.setattr(settings, "max_concurrent_tasks", settings.max_concurrent_tasks)
    SettingsService.apply_runtime({"MAX_CONCURRENT_TASKS": ("3", False)})


async def test_test_llm_uses_config_fallback_and_sanitizes_unexpected_errors(
    settings_client, monkeypatch
):
    client, _factory = settings_client
    captured = {}

    async def empty_qa_model(_db):
        return {"models": {"QA_MODEL": ""}}

    class FakeGateway:
        async def chat_completion(self, _db, **kwargs):
            captured.update(kwargs)
            raise RuntimeError("provider internal detail")

    monkeypatch.setattr(settings_api.settings_service, "get", empty_qa_model)
    monkeypatch.setattr(settings_api, "LLMGatewayClient", FakeGateway)
    response = await client.post("/api/v1/settings/test-llm")
    assert response.status_code == 200
    assert response.json()["status"] == "ERROR"
    assert "provider internal detail" not in response.text
    assert captured["model_alias"] == get_settings().qa_model

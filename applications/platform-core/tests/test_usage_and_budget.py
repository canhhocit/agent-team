from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.db.base import Base
from app.models.tables import Project, Task, UsageLog
from app.services.llm_gateway import LLMGatewayClient, TokenBudgetExceededError
from app.services.settings_service import SettingsService
from app.services.usage_service import task_usage_summary


@pytest.fixture
async def usage_db(tmp_path: Path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'usage.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as db:
        project = Project(
            code="usage-project",
            name="Usage test",
            workspace_path=str(tmp_path / "workspace"),
        )
        db.add(project)
        await db.flush()
        task = Task(
            project_id=project.id,
            title="Usage test task",
            description="Exercise usage collection",
            status="RUNNING",
        )
        db.add(task)
        await db.commit()
        yield db, project, task
    await engine.dispose()


async def test_usage_estimates_missing_provider_fields_and_groups_by_role(
    usage_db, monkeypatch
):
    db, project, task = usage_db
    settings = get_settings()
    monkeypatch.setattr(settings, "litellm_url", "")
    monkeypatch.setattr(settings, "openai_api_key", "test-key-not-returned")
    monkeypatch.setattr(settings, "groq_api_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "ninerouter_api_key", "")
    monkeypatch.setattr(settings, "max_tokens_per_task", 0)

    def handler(request: httpx.Request) -> httpx.Response:
        body = __import__("json").loads(request.content)
        assert body["model"] == "gpt-4o-mini"
        return httpx.Response(
            200,
            json={
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": "pong response"}}],
            },
        )

    result = await LLMGatewayClient(transport=httpx.MockTransport(handler)).chat_completion(
        db,
        project_id=project.id,
        task_id=task.id,
        execution_id=None,
        model_alias="gpt-4o-mini",
        fallback_alias=None,
        messages=[{"role": "user", "content": "ping"}],
        role="ba",
    )
    assert result["prompt_tokens"] == 1
    row = await db.scalar(select(UsageLog).where(UsageLog.task_id == task.id))
    assert row is not None
    assert row.role == "ba"
    assert row.total_tokens == 5
    assert row.estimated_cost_usd > 0
    assert row.is_estimated is True
    summary = await task_usage_summary(db, task.id)
    assert summary["roles"]["ba"]["total_tokens"] == 5
    assert summary["roles"]["dev"]["total_tokens"] == 0


async def test_task_token_budget_blocks_the_next_llm_call(usage_db, monkeypatch):
    db, project, task = usage_db
    settings = get_settings()
    monkeypatch.setattr(settings, "litellm_url", "")
    monkeypatch.setattr(settings, "openai_api_key", "test-key")
    monkeypatch.setattr(settings, "groq_api_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "ninerouter_api_key", "")
    monkeypatch.setattr(settings, "max_tokens_per_task", 0)
    await SettingsService().update(
        db,
        {"limits": {"MAX_TOKENS_PER_TASK": 3}},
    )
    requests = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(
            200,
            json={
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": "done"}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 2},
            },
        )

    gateway = LLMGatewayClient(transport=httpx.MockTransport(handler))
    kwargs = {
        "project_id": project.id,
        "task_id": task.id,
        "execution_id": None,
        "model_alias": "gpt-4o-mini",
        "fallback_alias": None,
        "messages": [{"role": "user", "content": "work"}],
        "role": "dev",
    }
    await gateway.chat_completion(db, **kwargs)
    with pytest.raises(TokenBudgetExceededError, match="TOKEN_BUDGET_EXCEEDED"):
        await gateway.chat_completion(db, **kwargs)
    assert requests == 1

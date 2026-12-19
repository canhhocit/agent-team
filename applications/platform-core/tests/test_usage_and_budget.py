import asyncio
from pathlib import Path

import httpx
import pytest
from app.core.config import get_settings
from app.db.base import Base
from app.models.tables import Project, Task, UsageLog
from app.services.llm_gateway import (
    LLMGatewayClient,
    LLMGatewayError,
    TokenBudgetExceededError,
)
from app.services.settings_service import SettingsService
from app.services.usage_service import record_usage, task_usage_summary
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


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


async def test_parallel_usage_writes_serialize_on_sqlite(usage_db):
    db, _project, task = usage_db
    factory = async_sessionmaker(
        db.bind,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async def write_usage(role: str) -> None:
        async with factory() as writer:
            await record_usage(
                writer,
                task_id=task.id,
                role=role,
                model="test-model",
                input_tokens=2,
                output_tokens=3,
                duration_ms=10,
            )

    await asyncio.gather(write_usage("ba"), write_usage("dev"))

    async with factory() as reader:
        rows = (await reader.scalars(select(UsageLog).where(UsageLog.task_id == task.id))).all()
    assert {row.role for row in rows} == {"ba", "dev"}
    assert len(rows) == 2


async def test_http_429_retries_and_honors_retry_after(usage_db, monkeypatch):
    db, project, task = usage_db
    settings = get_settings()
    monkeypatch.setattr(settings, "litellm_url", "")
    monkeypatch.setattr(settings, "openai_api_key", "test-key")
    monkeypatch.setattr(settings, "groq_api_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "ninerouter_api_key", "")
    monkeypatch.setattr(settings, "ninerouter_api_base", "")
    monkeypatch.setattr(settings, "max_tokens_per_task", 0)
    requests = 0
    sleeps = []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        if requests <= 2:
            return httpx.Response(
                429,
                headers={"Retry-After": "0"},
                json={"error": {"message": "rate limited"}},
            )
        return httpx.Response(
            200,
            json={
                "model": "gpt-4o-mini",
                "choices": [{"message": {"content": "recovered"}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            },
        )

    gateway = LLMGatewayClient(transport=httpx.MockTransport(handler))
    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("app.services.llm_gateway.asyncio.sleep", fake_sleep)

    result = await gateway.chat_completion(
        db,
        project_id=project.id,
        task_id=task.id,
        execution_id=None,
        model_alias="gpt-4o-mini",
        fallback_alias=None,
        messages=[{"role": "user", "content": "work"}],
        role="dev",
    )

    assert result["content"] == "recovered"
    assert requests == 3
    assert sleeps == [0.0, 0.0]


async def test_ninerouter_uses_longer_read_timeout(usage_db, monkeypatch):
    db, project, task = usage_db
    settings = get_settings()
    monkeypatch.setattr(settings, "litellm_url", "")
    monkeypatch.setattr(settings, "ninerouter_api_base", "https://ninerouter.example/v1")
    monkeypatch.setattr(settings, "ninerouter_api_key", "test-ninerouter-key")
    monkeypatch.setattr(settings, "groq_api_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "max_tokens_per_task", 0)
    observed = {}

    def handler(request: httpx.Request) -> httpx.Response:
        observed.update(request.extensions["timeout"])
        request_body = __import__("json").loads(request.content)
        observed["model"] = request_body["model"]
        observed["stream"] = request_body["stream"]
        return httpx.Response(
            200,
            json={
                "model": "gr/qwen/qwen3.8-27b",
                "choices": [{"message": {"content": "ready"}}],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            },
        )

    result = await LLMGatewayClient(transport=httpx.MockTransport(handler)).chat_completion(
        db,
        project_id=project.id,
        task_id=task.id,
        execution_id=None,
        model_alias="ba-qwen",
        fallback_alias=None,
        messages=[{"role": "user", "content": "ping"}],
        role="ba",
    )

    assert result["content"] == "ready"
    assert result["provider"] == "ninerouter"
    assert result["model_used"] == "gr/qwen/qwen3.8-27b"
    assert observed["model"] == "gr/qwen/qwen3.8-27b"
    assert observed["stream"] is False
    assert observed["read"] == 300.0
    assert observed["connect"] == 15.0


async def test_missing_fallback_credentials_are_skipped_cleanly(usage_db, monkeypatch):
    db, project, task = usage_db
    settings = get_settings()
    monkeypatch.setattr(settings, "litellm_url", "")
    monkeypatch.setattr(settings, "ninerouter_api_base", "https://missing.example/v1")
    monkeypatch.setattr(settings, "ninerouter_api_key", "")
    monkeypatch.setattr(settings, "groq_api_key", "")
    monkeypatch.setattr(settings, "gemini_api_key", "")
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "max_tokens_per_task", 0)

    gateway = LLMGatewayClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(500, text="must not be called")
        )
    )

    with pytest.raises(LLMGatewayError) as exc_info:
        await gateway.chat_completion(
            db,
            project_id=project.id,
            task_id=task.id,
            execution_id=None,
            model_alias="ba-qwen",
            fallback_alias="dev-gpt-120b",
            messages=[{"role": "user", "content": "work"}],
            role="dev",
        )

    message = str(exc_info.value)
    assert "No configured LLM provider" in message
    assert "OpenAI" not in message
    assert "No active credentials" not in message


def test_http_429_retry_delay_is_capped_at_15_seconds():
    first = httpx.Response(429, headers={"Retry-After": "1"})
    capped = httpx.Response(429, headers={"Retry-After": "100"})

    assert LLMGatewayClient._rate_limit_delay(first, 0) == 1.0
    assert LLMGatewayClient._rate_limit_delay(capped, 2) == 15.0

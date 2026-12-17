import asyncio
import time
import uuid
from decimal import Decimal
import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.tables import LlmUsageLog, Project

logger = structlog.get_logger(__name__)

# Global concurrency cap for parallel LLM API calls on 16GB RAM host
_llm_semaphore: asyncio.Semaphore | None = None


def get_llm_semaphore() -> asyncio.Semaphore:
    global _llm_semaphore
    if _llm_semaphore is None:
        _llm_semaphore = asyncio.Semaphore(get_settings().max_concurrent_llm_requests)
    return _llm_semaphore


class BudgetExceededError(RuntimeError):
    """Raised when budget enforcement is enabled and project spend hits its cap."""


class LLMGatewayError(RuntimeError):
    """Raised when all primary and fallback model calls fail."""


DIRECT_ALIAS_MAP: dict[str, dict[str, str]] = {
    "groq": {
        "ba-qwen": "llama-3.3-70b-versatile",
        "dev-gpt-120b": "openai/gpt-oss-120b",
        "test-gpt-20b": "openai/gpt-oss-20b",
        "fast-model": "openai/gpt-oss-20b",
    },
    "gemini": {
        "ba-qwen": "gemini-2.5-flash",
        "dev-gpt-120b": "gemini-2.5-flash",
        "test-gpt-20b": "gemini-2.5-flash",
        "fast-model": "gemini-2.5-flash",
    },
    "openai": {
        "ba-qwen": "gpt-4o-mini",
        "dev-gpt-120b": "gpt-4o-mini",
        "test-gpt-20b": "gpt-4o-mini",
        "fast-model": "gpt-4o-mini",
    },
}


class LLMGatewayClient:
    """Unified client for LiteLLM Proxy with direct-provider fallback for local lite mode."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    def _resolve_direct_provider(self, settings, candidate: str) -> tuple[str, str, str, str] | None:
        if settings.ninerouter_api_base and settings.ninerouter_api_key:
            return ("ninerouter", settings.ninerouter_api_base.rstrip("/"), settings.ninerouter_api_key, candidate)
        if settings.groq_api_key:
            model = DIRECT_ALIAS_MAP["groq"].get(candidate, candidate)
            return ("groq", "https://api.groq.com/openai/v1", settings.groq_api_key, model)
        if settings.gemini_api_key:
            model = DIRECT_ALIAS_MAP["gemini"].get(candidate, candidate)
            return ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", settings.gemini_api_key, model)
        if settings.openai_api_key:
            model = DIRECT_ALIAS_MAP["openai"].get(candidate, candidate)
            return ("openai", "https://api.openai.com/v1", settings.openai_api_key, model)
        return None

    async def check_budget(self, db: AsyncSession, project_id: uuid.UUID) -> None:
        project = await db.scalar(select(Project).where(Project.id == project_id))
        if not project or not project.budget_enforcement_enabled:
            return
        spent = await db.scalar(
            select(func.coalesce(func.sum(LlmUsageLog.cost_usd), 0)).where(
                LlmUsageLog.project_id == project_id
            )
        )
        if Decimal(str(spent or 0)) >= project.budget_limit_usd:
            raise BudgetExceededError(
                f"Project {project.code} reached budget limit (${project.budget_limit_usd})"
            )

    async def chat_completion(
        self,
        db: AsyncSession,
        *,
        project_id: uuid.UUID,
        task_id: uuid.UUID | None,
        execution_id: uuid.UUID | None,
        model_alias: str,
        fallback_alias: str | None,
        messages: list[dict[str, str]],
        temperature: float = 0.2,
    ) -> dict:
        await self.check_budget(db, project_id)

        candidates = [model_alias]
        if fallback_alias and fallback_alias != model_alias:
            candidates.append(fallback_alias)

        settings = get_settings()
        last_error: Exception | None = None
        for idx, candidate in enumerate(candidates):
            start = time.perf_counter()
            provider_used = "litellm"
            try:
                resp = None
                if settings.litellm_url:
                    try:
                        async with get_llm_semaphore():
                            async with httpx.AsyncClient(
                                base_url=settings.litellm_url.rstrip("/"),
                                headers={"Authorization": f"Bearer {settings.litellm_master_key}"},
                                timeout=120.0,
                                transport=self._transport,
                            ) as client:
                                resp = await client.post(
                                    "/v1/chat/completions",
                                    json={
                                        "model": candidate,
                                        "messages": messages,
                                        "temperature": temperature,
                                    },
                                )
                    except httpx.ConnectError:
                        resp = None

                if resp is None:
                    direct = self._resolve_direct_provider(settings, candidate)
                    if direct is None:
                        raise LLMGatewayError(
                            "LiteLLM không khả dụng và chưa cấu hình API key trực tiếp (GROQ/GEMINI/OPENAI/NINEROUTER) trong .env"
                        )
                    provider_used, base_url, api_key, mapped_model = direct
                    async with get_llm_semaphore():
                        async with httpx.AsyncClient(
                            base_url=base_url,
                            headers={"Authorization": f"Bearer {api_key}"},
                            timeout=120.0,
                            transport=self._transport,
                        ) as client:
                            resp = await client.post(
                                "/chat/completions",
                                json={
                                    "model": mapped_model,
                                    "messages": messages,
                                    "temperature": temperature,
                                },
                            )

                latency_ms = int((time.perf_counter() - start) * 1000)
                if resp.status_code >= 400:
                    raise LLMGatewayError(f"{provider_used} HTTP {resp.status_code}: {resp.text}")

                data = resp.json()
                usage = data.get("usage", {})
                prompt_tokens = int(usage.get("prompt_tokens", 0))
                completion_tokens = int(usage.get("completion_tokens", 0))
                cost_usd = Decimal(str(usage.get("total_cost", 0) or 0))

                db.add(
                    LlmUsageLog(
                        project_id=project_id,
                        task_id=task_id,
                        execution_id=execution_id,
                        provider=provider_used,
                        model_id=data.get("model", candidate),
                        prompt_tokens=prompt_tokens,
                        completion_tokens=completion_tokens,
                        cost_usd=cost_usd,
                        latency_ms=latency_ms,
                        status="SUCCESS" if idx == 0 else "FALLBACK_SUCCESS",
                    )
                )
                await db.flush()

                content = data["choices"][0]["message"]["content"]
                return {
                    "model_used": data.get("model", candidate),
                    "content": content,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cost_usd": float(cost_usd),
                    "latency_ms": latency_ms,
                }
            except Exception as exc:
                latency_ms = int((time.perf_counter() - start) * 1000)
                last_error = exc
                logger.warning("llm_call_failed", model=candidate, error=str(exc))
                db.add(
                    LlmUsageLog(
                        project_id=project_id,
                        task_id=task_id,
                        execution_id=execution_id,
                        provider="litellm",
                        model_id=candidate,
                        latency_ms=latency_ms,
                        status="FAILED",
                    )
                )
                await db.flush()

        raise LLMGatewayError(f"All model candidates failed: {last_error}")

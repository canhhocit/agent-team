import asyncio
import re
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from email.utils import parsedate_to_datetime

import httpx
import structlog
from app.core.config import get_settings
from app.models.tables import LlmUsageLog, Project, Task, UsageLog
from app.services.settings_service import SettingsService
from app.services.usage_service import (
    estimate_tokens,
    estimated_cost,
    is_sqlite_session,
    run_sqlite_write,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)

# Global concurrency cap for parallel LLM API calls on 16GB RAM host
_llm_semaphore: asyncio.Semaphore | None = None
NINEROUTER_READ_TIMEOUT_SECONDS = 300.0


def get_llm_semaphore() -> asyncio.Semaphore:
    global _llm_semaphore
    if _llm_semaphore is None:
        _llm_semaphore = asyncio.Semaphore(get_settings().max_concurrent_llm_requests)
    return _llm_semaphore


class BudgetExceededError(RuntimeError):
    """Raised when budget enforcement is enabled and project spend hits its cap."""


class TokenBudgetExceededError(RuntimeError):
    """Raised when another LLM turn would exceed the configured per-task token budget."""


class LLMGatewayError(RuntimeError):
    """Raised when all primary and fallback model calls fail."""


DIRECT_ALIAS_MAP: dict[str, dict[str, str]] = {
    "ninerouter": {
        "ba-qwen": "gr/qwen/qwen3.8-27b",
        "dev-gpt-120b": "gr/openai/gpt-oss-120b",
        "test-gpt-20b": "gr/openai/gpt-oss-20b",
        "fast-model": "gr/openai/gpt-oss-20b",
    },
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
        if settings.ninerouter_api_base:
            if settings.ninerouter_api_key:
                model = DIRECT_ALIAS_MAP["ninerouter"].get(candidate, candidate)
                return ("ninerouter", settings.ninerouter_api_base.rstrip("/"), settings.ninerouter_api_key, model)
            logger.debug(
                "llm_provider_skipped_missing_credentials",
                provider="ninerouter",
                model=candidate,
            )
        if settings.groq_api_key:
            model = DIRECT_ALIAS_MAP["groq"].get(candidate, candidate)
            return ("groq", "https://api.groq.com/openai/v1", settings.groq_api_key, model)
        if settings.gemini_api_key:
            model = DIRECT_ALIAS_MAP["gemini"].get(candidate, candidate)
            return ("gemini", "https://generativelanguage.googleapis.com/v1beta/openai", settings.gemini_api_key, model)
        if settings.openai_api_key:
            model = DIRECT_ALIAS_MAP["openai"].get(candidate, candidate)
            return ("openai", "https://api.openai.com/v1", settings.openai_api_key, model)
        logger.debug(
            "llm_direct_provider_unavailable",
            model=candidate,
            reason="No direct provider has usable credentials.",
        )
        return None

    @staticmethod
    def _rate_limit_delay(response: httpx.Response, retry_index: int) -> float:
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                seconds = float(retry_after)
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=UTC)
                    seconds = (retry_at - datetime.now(UTC)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    seconds = float(2**retry_index)
        else:
            seconds = float(2**retry_index)
        return min(max(seconds, 0.0), 15.0)

    async def _post_with_rate_limit_retry(
        self,
        client: httpx.AsyncClient,
        endpoint: str,
        payload: dict,
    ) -> httpx.Response:
        response = None
        for retry_index in range(3):
            response = await client.post(endpoint, json=payload)
            if response.status_code != 429 or retry_index == 2:
                return response
            delay = self._rate_limit_delay(response, retry_index)
            logger.debug(
                "llm_rate_limit_retry",
                retry=retry_index + 1,
                delay_seconds=delay,
            )
            await asyncio.sleep(delay)
        return response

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

    async def check_token_budget(self, db: AsyncSession, task_id: uuid.UUID | None) -> None:
        if task_id is None:
            return
        configured_limit = await SettingsService().value(
            db, "MAX_TOKENS_PER_TASK", get_settings().max_tokens_per_task
        )
        task_limit = await db.scalar(
            select(Task.max_tokens_override).where(Task.id == task_id)
        )
        if task_limit and configured_limit:
            limit = min(task_limit, configured_limit)
        else:
            limit = task_limit or configured_limit
        if limit <= 0:
            return
        used = await db.scalar(
            select(func.coalesce(func.sum(UsageLog.total_tokens), 0)).where(
                UsageLog.task_id == task_id
            )
        )
        if int(used or 0) >= limit:
            raise TokenBudgetExceededError(
                f"TOKEN_BUDGET_EXCEEDED: task used {int(used or 0)} tokens (limit {limit})."
            )

    @staticmethod
    def _safe_error(error: Exception, settings) -> str:
        value = str(error)
        secrets_to_redact = (
            settings.openai_api_key,
            settings.anthropic_api_key,
            settings.gemini_api_key,
            settings.groq_api_key,
            settings.ninerouter_api_key,
            settings.litellm_master_key,
        )
        for secret in secrets_to_redact:
            if secret:
                value = value.replace(secret, f"••••{secret[-4:]}")
        return re.sub(
            r"(?i)(authorization|api[_-]?key|token)(\s*[:=]\s*|\s+)([^\s,;]+)",
            r"\1\2••••",
            value,
        )[:500]

    async def chat_completion(
        self,
        db: AsyncSession,
        *,
        project_id: uuid.UUID | None,
        task_id: uuid.UUID | None,
        execution_id: uuid.UUID | None,
        model_alias: str,
        fallback_alias: str | None,
        messages: list[dict[str, str]],
        temperature: float = 0.2,
        max_tokens: int | None = None,
        role: str = "dev",
        independent_usage_write: bool = False,
    ) -> dict:
        if project_id is not None:
            await self.check_budget(db, project_id)
        await self.check_token_budget(db, task_id)

        candidates = [model_alias]
        if fallback_alias and fallback_alias != model_alias:
            candidates.append(fallback_alias)

        settings = get_settings()
        input_text = "\n".join(
            str(message.get("content", ""))
            for message in messages
        )
        last_error: Exception | None = None
        for idx, candidate in enumerate(candidates):
            await self.check_token_budget(db, task_id)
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
                                resp = await self._post_with_rate_limit_retry(
                                    client,
                                    "/v1/chat/completions",
                                    {
                                        "model": candidate,
                                        "messages": messages,
                                        "temperature": temperature,
                                        "stream": False,
                                        **({"max_tokens": max_tokens} if max_tokens is not None else {}),
                                    },
                                )
                    except httpx.ConnectError:
                        resp = None

                if resp is None:
                    direct = self._resolve_direct_provider(settings, candidate)
                    if direct is None:
                        last_error = LLMGatewayError(
                            "No configured LLM provider has usable credentials."
                        )
                        continue
                    provider_used, base_url, api_key, mapped_model = direct
                    async with get_llm_semaphore():
                        async with httpx.AsyncClient(
                            base_url=base_url,
                            headers={"Authorization": f"Bearer {api_key}"},
                            timeout=(
                                httpx.Timeout(
                                    connect=15.0,
                                    read=NINEROUTER_READ_TIMEOUT_SECONDS,
                                    write=30.0,
                                    pool=15.0,
                                )
                                if provider_used == "ninerouter"
                                else 120.0
                            ),
                            transport=self._transport,
                        ) as client:
                            resp = await self._post_with_rate_limit_retry(
                                client,
                                "/chat/completions",
                                {
                                    "model": mapped_model,
                                    "messages": messages,
                                    "temperature": temperature,
                                    "stream": False,
                                    **({"max_tokens": max_tokens} if max_tokens is not None else {}),
                                },
                            )

                latency_ms = int((time.perf_counter() - start) * 1000)
                if resp.status_code >= 400:
                    raise LLMGatewayError(f"{provider_used} HTTP {resp.status_code}: {resp.text}")

                data = resp.json()
                usage = data.get("usage", {})
                content = data["choices"][0]["message"]["content"]
                model_used = data.get("model", candidate)
                prompt_has_usage = isinstance(usage, dict) and "prompt_tokens" in usage
                completion_has_usage = isinstance(usage, dict) and "completion_tokens" in usage
                prompt_tokens = (
                    int(usage.get("prompt_tokens", 0))
                    if prompt_has_usage
                    else estimate_tokens(input_text)
                )
                completion_tokens = (
                    int(usage.get("completion_tokens", 0))
                    if completion_has_usage
                    else estimate_tokens(str(content))
                )
                is_estimated = not (prompt_has_usage and completion_has_usage)
                reported_cost = usage.get("total_cost") if isinstance(usage, dict) else None
                cost_usd = (
                    Decimal(str(reported_cost))
                    if reported_cost not in (None, "")
                    else estimated_cost(model_used, prompt_tokens, completion_tokens)
                )
                async def persist_usage(
                    write_db: AsyncSession,
                    *,
                    provider: str = provider_used,
                    model: str = model_used,
                    input_count: int = prompt_tokens,
                    output_count: int = completion_tokens,
                    cost: Decimal = cost_usd,
                    latency: int = latency_ms,
                    candidate_index: int = idx,
                    estimated: bool = is_estimated,
                    reported_cost_value: object = reported_cost,
                ) -> None:
                    if project_id is not None:
                        write_db.add(
                            LlmUsageLog(
                                project_id=project_id,
                                task_id=task_id,
                                execution_id=execution_id,
                                provider=provider,
                                model_id=model,
                                prompt_tokens=input_count,
                                completion_tokens=output_count,
                                cost_usd=cost,
                                latency_ms=latency,
                                status="SUCCESS" if candidate_index == 0 else "FALLBACK_SUCCESS",
                            )
                        )
                    write_db.add(
                        UsageLog(
                            task_id=task_id,
                            role=role if role in {"ba", "dev", "qa"} else "dev",
                            model=str(model)[:128],
                            input_tokens=input_count,
                            output_tokens=output_count,
                            total_tokens=input_count + output_count,
                            estimated_cost_usd=cost,
                            duration_ms=latency,
                            is_estimated=estimated or reported_cost_value in (None, ""),
                        )
                    )
                    await write_db.flush()

                if independent_usage_write and is_sqlite_session(db):
                    await run_sqlite_write(db, persist_usage)
                else:
                    await persist_usage(db)
                return {
                    "provider": provider_used,
                    "model_used": model_used,
                    "content": content,
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cost_usd": float(cost_usd),
                    "latency_ms": latency_ms,
                }
            except TokenBudgetExceededError:
                raise
            except Exception as exc:
                latency_ms = int((time.perf_counter() - start) * 1000)
                safe_error = self._safe_error(exc, settings)
                last_error = LLMGatewayError(safe_error)
                logger.warning("llm_call_failed", model=candidate, error=safe_error)
                if project_id is not None:
                    async def persist_failed_usage(
                        write_db: AsyncSession,
                        *,
                        provider: str = provider_used,
                        failed_model: str = candidate,
                        latency: int = latency_ms,
                    ) -> None:
                        write_db.add(
                            LlmUsageLog(
                                project_id=project_id,
                                task_id=task_id,
                                execution_id=execution_id,
                                provider=provider,
                                model_id=failed_model,
                                latency_ms=latency,
                                status="FAILED",
                            )
                        )
                        await write_db.flush()

                    if independent_usage_write and is_sqlite_session(db):
                        await run_sqlite_write(db, persist_failed_usage)
                    else:
                        await persist_failed_usage(db)

        raise LLMGatewayError(f"All model candidates failed: {last_error}")

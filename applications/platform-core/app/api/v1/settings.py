import time
from typing import Annotated, Literal

import httpx
from app.core.config import get_settings as get_runtime_settings
from app.db.session import get_db
from app.services.llm_gateway import LLMGatewayClient, LLMGatewayError
from app.services.settings_service import SettingsService, is_loopback_host
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/settings", tags=["settings"])
settings_service = SettingsService()

PROVIDER_MODELS_ENDPOINTS = {
    "groq": ("Groq", "groq_api_key", "https://api.groq.com/openai/v1/models"),
    "gemini": (
        "Gemini",
        "gemini_api_key",
        "https://generativelanguage.googleapis.com/v1beta/models",
    ),
    "openai": ("OpenAI", "openai_api_key", "https://api.openai.com/v1/models"),
    "anthropic": ("Anthropic", "anthropic_api_key", "https://api.anthropic.com/v1/models"),
}


class ProviderTestIn(BaseModel):
    provider: Literal["groq", "gemini", "openai", "anthropic", "ninerouter", "litellm"]


class ModelTestIn(BaseModel):
    role: Literal["BA", "DEV", "QA"]
    model: str = Field(min_length=1, max_length=128)
    fallback_model: str | None = Field(default=None, max_length=128)

    @field_validator("model")
    @classmethod
    def strip_model(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("model cannot be blank.")
        return cleaned

    @field_validator("fallback_model")
    @classmethod
    def strip_fallback_model(cls, value: str | None) -> str | None:
        cleaned = value.strip() if value else ""
        return cleaned or None


async def _fetch_provider_models(url: str, headers: dict[str, str]) -> httpx.Response:
    async with httpx.AsyncClient(timeout=12.0) as client:
        return await client.get(url, headers=headers)


def _require_loopback(request: Request) -> None:
    host = request.client.host if request.client else None
    if not is_loopback_host(host):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Settings endpoints are available only from the local machine.",
        )


@router.get("")
async def get_settings(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    return await settings_service.get(db)


@router.put("")
async def update_settings(
    payload: dict,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    try:
        return await settings_service.update(db, payload)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post("/test-llm")
async def test_llm_connection(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    payload: ModelTestIn | None = None,
) -> dict:
    _require_loopback(request)
    started = time.perf_counter()
    role = payload.role if payload else "QA"
    model = payload.model.strip() if payload else None
    try:
        config = await settings_service.get(db)
        model = model or config["models"][f"{role}_MODEL"] or get_runtime_settings().qa_model
        result = await LLMGatewayClient().chat_completion(
            db,
            project_id=None,
            task_id=None,
            execution_id=None,
            model_alias=model,
            fallback_alias=payload.fallback_model if payload else None,
            messages=[{"role": "user", "content": "Reply only: pong"}],
            max_tokens=16,
            role=role.lower(),
        )
        return {
            "ok": True,
            "status": "OK",
            "role": role,
            "model_alias": model,
            "model_used": result.get("model_used", model),
            "provider": result.get("provider", "unknown"),
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except LLMGatewayError:
        return {
            "ok": False,
            "status": "ERROR",
            "reason": "LLM connection failed. Check the provider, model, and API key in local settings.",
            "role": role,
            "model_alias": model,
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except Exception:
        return {
            "ok": False,
            "status": "ERROR",
            "role": role,
            "model_alias": model,
            "reason": "LLM test failed unexpectedly. Check the local server configuration and logs.",
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }


@router.post("/test-provider")
async def test_provider(
    payload: ProviderTestIn,
    request: Request,
) -> dict:
    _require_loopback(request)
    settings = get_runtime_settings()
    provider = payload.provider

    if provider in PROVIDER_MODELS_ENDPOINTS:
        label, key_name, url = PROVIDER_MODELS_ENDPOINTS[provider]
        api_key = getattr(settings, key_name)
        headers = {"Authorization": f"Bearer {api_key}"}
        if provider == "gemini":
            headers = {"x-goog-api-key": api_key}
        elif provider == "anthropic":
            headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}
    elif provider == "ninerouter":
        label = "NineRouter"
        api_key = settings.ninerouter_api_key
        url = f"{settings.ninerouter_api_base.rstrip('/')}/models"
        headers = {"Authorization": f"Bearer {api_key}"}
        if not settings.ninerouter_api_base:
            return {"ok": False, "status": "NOT_CONFIGURED", "reason": "Chưa cấu hình NineRouter Base URL."}
    else:
        label = "LiteLLM"
        api_key = settings.litellm_master_key
        url = f"{settings.litellm_url.rstrip('/')}/v1/models"
        headers = {"Authorization": f"Bearer {api_key}"}
        if not settings.litellm_url:
            return {"ok": False, "status": "NOT_CONFIGURED", "reason": "Chưa cấu hình LiteLLM URL."}

    if not api_key:
        return {"ok": False, "status": "NOT_CONFIGURED", "reason": f"Chưa cấu hình API key {label}."}

    try:
        response = await _fetch_provider_models(url, headers)
    except httpx.HTTPError:
        return {
            "ok": False,
            "status": "ERROR",
            "reason": f"Không kết nối được {label}; kiểm tra mạng và địa chỉ provider.",
        }

    if not response.is_success:
        reason = (
            "API key bị từ chối."
            if response.status_code in {401, 403}
            else f"Provider trả về HTTP {response.status_code}."
        )
        return {"ok": False, "status": "ERROR", "reason": f"{label}: {reason}"}

    try:
        data = response.json()
    except ValueError:
        return {"ok": False, "status": "ERROR", "reason": f"{label} trả về dữ liệu model không hợp lệ."}

    entries = data.get("data", data.get("models", [])) if isinstance(data, dict) else []
    model_ids = [
        item.get("id") or item.get("name")
        for item in entries
        if isinstance(item, dict) and (item.get("id") or item.get("name"))
    ] if isinstance(entries, list) else []
    return {
        "ok": True,
        "status": "OK",
        "provider": label,
        "model_count": len(model_ids),
        "models": model_ids[:100],
    }

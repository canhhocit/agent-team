import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings as get_runtime_settings
from app.db.session import get_db
from app.services.llm_gateway import LLMGatewayClient, LLMGatewayError
from app.services.settings_service import SettingsService, is_loopback_host

router = APIRouter(prefix="/settings", tags=["settings"])
settings_service = SettingsService()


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
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.post("/test-llm")
async def test_llm_connection(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    started = time.perf_counter()
    try:
        config = await settings_service.get(db)
        model = config["models"]["QA_MODEL"] or get_runtime_settings().qa_model
        await LLMGatewayClient().chat_completion(
            db,
            project_id=None,
            task_id=None,
            execution_id=None,
            model_alias=model,
            fallback_alias=None,
            messages=[{"role": "user", "content": "Reply only: pong"}],
            max_tokens=16,
            role="qa",
        )
        return {"ok": True, "status": "OK", "latency_ms": int((time.perf_counter() - started) * 1000)}
    except LLMGatewayError:
        return {
            "ok": False,
            "status": "ERROR",
            "reason": "LLM connection failed. Check the provider, model, and API key in local settings.",
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except Exception:
        return {
            "ok": False,
            "status": "ERROR",
            "reason": "LLM test failed unexpectedly. Check the local server configuration and logs.",
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }

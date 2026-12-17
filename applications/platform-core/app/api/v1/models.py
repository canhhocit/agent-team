from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.models.tables import LlmUsageLog, Project

router = APIRouter(prefix="/models", tags=["models"])

DEFAULT_MODEL_ALIASES = [
    {"alias": "ba-qwen", "role": "BA Team (Analysis & SRS)", "provider": "groq/qwen/qwen3.8-27b"},
    {"alias": "dev-gpt-120b", "role": "DEV Team (Architecture & Coding)", "provider": "groq/openai/gpt-oss-120b"},
    {"alias": "test-gpt-20b", "role": "TEST Team (QA & Bug Triage)", "provider": "groq/openai/gpt-oss-20b"},
    {"alias": "fast-model", "role": "Routing & Summarization", "provider": "groq/openai/gpt-oss-20b"},
]


@router.get("")
async def list_models() -> list[dict]:
    return DEFAULT_MODEL_ALIASES


@router.get("/usage")
async def get_usage_summary(
    project_code: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> dict:
    stmt = select(
        func.count(LlmUsageLog.id).label("requests"),
        func.coalesce(func.sum(LlmUsageLog.prompt_tokens), 0).label("prompt_tokens"),
        func.coalesce(func.sum(LlmUsageLog.completion_tokens), 0).label("completion_tokens"),
        func.coalesce(func.sum(LlmUsageLog.cost_usd), 0).label("total_cost_usd"),
    )
    if project_code:
        project = await db.scalar(select(Project).where(Project.code == project_code))
        if not project:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
        stmt = stmt.where(LlmUsageLog.project_id == project.id)

    row = (await db.execute(stmt)).one()
    return {
        "project_code": project_code or "all",
        "requests": int(row.requests or 0),
        "prompt_tokens": int(row.prompt_tokens or 0),
        "completion_tokens": int(row.completion_tokens or 0),
        "total_cost_usd": float(row.total_cost_usd or 0),
    }

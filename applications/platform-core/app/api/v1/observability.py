from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.models.tables import AgentExecution, AuditLog, LlmUsageLog, Project, Task

router = APIRouter(tags=["observability"])


@router.get("/logs")
async def get_recent_logs(
    project_code: str | None = None,
    limit: int = 20,
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    stmt = select(AuditLog).order_by(AuditLog.created_at.desc()).limit(min(limit, 100))
    if project_code:
        project = await db.scalar(select(Project).where(Project.code == project_code))
        if not project:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
        stmt = stmt.where(AuditLog.project_id == project.id)

    rows = (await db.scalars(stmt)).all()
    return [
        {
            "id": str(r.id),
            "actor_type": r.actor_type,
            "actor_id": r.actor_id,
            "action": r.action,
            "target_resource": r.target_resource,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


@router.get("/metrics")
async def get_platform_metrics(db: AsyncSession = Depends(get_db)) -> dict:
    total_projects = await db.scalar(select(func.count(Project.id))) or 0
    total_tasks = await db.scalar(select(func.count(Task.id))) or 0
    total_executions = await db.scalar(select(func.count(AgentExecution.id))) or 0
    total_cost = await db.scalar(select(func.coalesce(func.sum(LlmUsageLog.cost_usd), 0))) or 0
    return {
        "projects": int(total_projects),
        "tasks": int(total_tasks),
        "agent_executions": int(total_executions),
        "total_cost_usd": float(total_cost),
    }

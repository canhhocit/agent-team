import asyncio
import uuid
from datetime import UTC, datetime

from app.core.config import get_settings
from app.db.session import get_db
from app.models.enums import ApprovalStatus, TaskStatus
from app.models.tables import (
    AgentExecution,
    ApprovalRequest,
    LlmUsageLog,
    Project,
    Task,
    WorkflowRun,
)
from app.schemas.platform import TaskCreate, TaskOut
from app.services.audit import record_audit_log
from app.services.git_diff import GitDiffError, task_git_diff
from app.services.workflow_runner import WorkflowRunner
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/tasks", tags=["tasks"])


class ClarificationAnswerIn(BaseModel):
    answers: str = Field(min_length=1, max_length=4000)
    actor_id: int = 1


@router.post("", response_model=TaskOut, status_code=status.HTTP_202_ACCEPTED)
async def create_task(payload: TaskCreate, db: AsyncSession = Depends(get_db)) -> Task:
    project = await db.scalar(select(Project).where(Project.code == payload.project_code))
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    task = Task(
        project_id=project.id,
        title=payload.title,
        description=payload.description,
        status=TaskStatus.QUEUED.value,
        autonomy_mode_override=(
            payload.autonomy_mode_override.value if payload.autonomy_mode_override else None
        ),
        assigned_team=payload.assigned_team,
        max_retries=payload.max_retries,
    )
    db.add(task)
    await db.flush()

    await record_audit_log(
        db,
        actor_type="USER",
        actor_id=payload.actor_id,
        project_id=project.id,
        action="TASK_CREATED",
        target_resource=f"task:{task.id}",
        details={"title": task.title},
    )
    await db.commit()
    await db.refresh(task)

    notify_uid = int(payload.actor_id) if payload.actor_id.isdigit() else project.created_by
    WorkflowRunner.get().schedule_start(
        task.id,
        notify_uid,
        project_id=str(project.id),
    )
    return task


@router.get("", response_model=list[TaskOut])
async def list_tasks(
    project_code: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> list[Task]:
    stmt = select(Task).order_by(Task.created_at.desc())
    if project_code:
        project = await db.scalar(select(Project).where(Project.code == project_code))
        if not project:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
        stmt = stmt.where(Task.project_id == project.id)
    result = await db.scalars(stmt)
    return list(result.all())


@router.get("/{task_id}", response_model=TaskOut)
async def get_task(task_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> Task:
    task = await db.scalar(select(Task).where(Task.id == task_id))
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    return task


@router.post("/{task_id}/clarify")
async def clarify_task(
    task_id: uuid.UUID,
    payload: ClarificationAnswerIn,
    db: AsyncSession = Depends(get_db),
) -> dict:
    task = await db.scalar(select(Task).where(Task.id == task_id))
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    approval = await db.scalar(
        select(ApprovalRequest).where(
            ApprovalRequest.task_id == task_id,
            ApprovalRequest.action_type == "BA_CLARIFICATION_REQUIRED",
            ApprovalRequest.status == ApprovalStatus.AP_PENDING.value,
        )
    )
    if approval is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Task has no pending BA clarification request.",
        )
    answer_text = payload.answers.strip()
    if not answer_text:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Clarification answers cannot be blank.",
        )

    approval.status = ApprovalStatus.AP_APPROVED.value
    approval.decided_by_user = payload.actor_id
    approval.decided_at = datetime.now(UTC)
    await record_audit_log(
        db,
        actor_type="USER",
        actor_id=str(payload.actor_id),
        project_id=task.project_id,
        action="BA_CLARIFICATION_ANSWERED",
        target_resource=f"task:{task_id}",
        details={"approval_id": str(approval.id)},
    )
    await db.commit()
    WorkflowRunner.get().schedule_resume(
        approval.id,
        {"answers": answer_text},
        payload.actor_id,
        project_id=str(task.project_id),
    )
    return {"task_id": str(task_id), "status": "RESUMING"}


@router.get("/{task_id}/diff")
async def get_task_diff(task_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> dict:
    task = await db.scalar(select(Task).where(Task.id == task_id))
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    project = await db.scalar(select(Project).where(Project.id == task.project_id))
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    workspace_root = get_settings().workspace_root.resolve()
    source_dir = (workspace_root / project.code / "source").resolve()
    if source_dir == workspace_root or not source_dir.is_relative_to(workspace_root):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid workspace path")
    try:
        return await asyncio.to_thread(task_git_diff, source_dir, task.id)
    except GitDiffError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Could not load task diff: {exc}",
        ) from exc


@router.get("/{task_id}/details")
async def get_task_details(task_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> dict:
    task = await db.scalar(select(Task).where(Task.id == task_id))
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")

    project = await db.scalar(select(Project).where(Project.id == task.project_id))
    wf = await db.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.task_id == task.id)
        .order_by(WorkflowRun.started_at.desc())
    )
    executions = (
        await db.scalars(
            select(AgentExecution)
            .where(AgentExecution.task_id == task.id)
            .order_by(AgentExecution.started_at.asc())
        )
    ).all()
    usage_row = (
        await db.execute(
            select(
                func.count(LlmUsageLog.id).label("requests"),
                func.coalesce(func.sum(LlmUsageLog.prompt_tokens), 0).label("prompt_tokens"),
                func.coalesce(func.sum(LlmUsageLog.completion_tokens), 0).label("completion_tokens"),
                func.coalesce(func.sum(LlmUsageLog.cost_usd), 0).label("total_cost_usd"),
            ).where(LlmUsageLog.task_id == task.id)
        )
    ).one()

    return {
        "task": TaskOut.model_validate(task).model_dump(mode="json"),
        "project_code": project.code if project else None,
        "workflow_run": (
            {
                "id": str(wf.id),
                "workflow_template": wf.workflow_template,
                "thread_id": wf.thread_id,
                "current_node": wf.current_node,
                "status": wf.status,
                "loop_count": wf.loop_count,
                "started_at": wf.started_at.isoformat() if wf.started_at else None,
                "updated_at": wf.updated_at.isoformat() if wf.updated_at else None,
            }
            if wf
            else None
        ),
        "executions": [
            {
                "id": str(ex.id),
                "instance_label": ex.instance_label,
                "model_used": ex.model_used,
                "status": ex.status,
                "input_summary": ex.input_summary,
                "output_summary": ex.output_summary,
                "started_at": ex.started_at.isoformat() if ex.started_at else None,
                "finished_at": ex.finished_at.isoformat() if ex.finished_at else None,
            }
            for ex in executions
        ],
        "usage": {
            "requests": int(usage_row.requests or 0),
            "prompt_tokens": int(usage_row.prompt_tokens or 0),
            "completion_tokens": int(usage_row.completion_tokens or 0),
            "total_cost_usd": float(usage_row.total_cost_usd or 0),
        },
    }


async def _transition_task(
    db: AsyncSession,
    task_id: uuid.UUID,
    target_status: TaskStatus,
    action: str,
    actor_id: str,
) -> Task:
    task = await db.scalar(select(Task).where(Task.id == task_id))
    if not task:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")

    old_status = task.status
    task.status = target_status.value
    await record_audit_log(
        db,
        actor_type="USER",
        actor_id=actor_id,
        project_id=task.project_id,
        action=action,
        target_resource=f"task:{task.id}",
        details={"old_status": old_status, "new_status": task.status},
    )
    await db.commit()
    await db.refresh(task)
    return task


@router.post("/{task_id}/pause", response_model=TaskOut)
async def pause_task(task_id: uuid.UUID, actor_id: str = "system", db: AsyncSession = Depends(get_db)) -> Task:
    return await _transition_task(db, task_id, TaskStatus.PAUSED, "TASK_PAUSED", actor_id)


@router.post("/{task_id}/resume", response_model=TaskOut)
async def resume_task(task_id: uuid.UUID, actor_id: str = "system", db: AsyncSession = Depends(get_db)) -> Task:
    return await _transition_task(db, task_id, TaskStatus.RUNNING, "TASK_RESUMED", actor_id)


@router.post("/{task_id}/cancel", response_model=TaskOut)
async def cancel_task(task_id: uuid.UUID, actor_id: str = "system", db: AsyncSession = Depends(get_db)) -> Task:
    return await _transition_task(db, task_id, TaskStatus.CANCELLED, "TASK_CANCELLED", actor_id)

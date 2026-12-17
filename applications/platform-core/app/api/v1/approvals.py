import uuid
from datetime import UTC, datetime

from app.db.session import get_db
from app.models.enums import ApprovalStatus
from app.models.tables import ApprovalRequest, Project, Task
from app.services.audit import record_audit_log
from app.services.workflow_runner import WorkflowRunner
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/approvals", tags=["approvals"])


class ApprovalDecisionIn(BaseModel):
    decision: str
    decided_by_user: int


@router.get("")
async def list_pending_approvals(db: AsyncSession = Depends(get_db)) -> list[dict]:
    stmt = select(ApprovalRequest).where(ApprovalRequest.status == ApprovalStatus.AP_PENDING.value)
    rows = (await db.scalars(stmt)).all()
    if not rows:
        return []

    project_ids = {r.project_id for r in rows}
    task_ids = {r.task_id for r in rows}
    projects = {
        p.id: p.code
        for p in (await db.scalars(select(Project).where(Project.id.in_(project_ids)))).all()
    }
    tasks = {
        t.id: t.title
        for t in (await db.scalars(select(Task).where(Task.id.in_(task_ids)))).all()
    }
    return [
        {
            "id": str(r.id),
            "project_id": str(r.project_id),
            "project_code": projects.get(r.project_id),
            "task_id": str(r.task_id),
            "task_title": tasks.get(r.task_id),
            "action_type": r.action_type,
            "status": r.status,
            "requested_by_agent": r.requested_by_agent,
            "payload": r.payload or {},
        }
        for r in rows
    ]


@router.post("/{approval_id}/decide")
async def decide_approval(
    approval_id: uuid.UUID,
    payload: ApprovalDecisionIn,
    db: AsyncSession = Depends(get_db),
) -> dict:
    req = await db.scalar(select(ApprovalRequest).where(ApprovalRequest.id == approval_id))
    if not req:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval request not found")
    if req.status != ApprovalStatus.AP_PENDING.value:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Approval already decided")
    if req.action_type == "BA_CLARIFICATION_REQUIRED":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Use POST /api/v1/tasks/{task_id}/clarify to answer BA questions.",
        )

    norm = payload.decision.strip().upper()
    if norm not in {"APPROVED", "REJECTED"}:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Invalid decision")

    req.status = ApprovalStatus.AP_APPROVED.value if norm == "APPROVED" else ApprovalStatus.AP_REJECTED.value
    req.decided_by_user = payload.decided_by_user
    req.decided_at = datetime.now(UTC)

    await record_audit_log(
        db,
        actor_type="USER",
        actor_id=str(payload.decided_by_user),
        project_id=req.project_id,
        action=f"APPROVAL_{norm}",
        target_resource=f"approval:{req.id}",
        details={"task_id": str(req.task_id), "action_type": req.action_type},
    )
    await db.commit()
    WorkflowRunner.get().schedule_resume(
        req.id,
        norm,
        payload.decided_by_user,
        project_id=str(req.project_id),
    )
    return {"id": str(req.id), "status": req.status}

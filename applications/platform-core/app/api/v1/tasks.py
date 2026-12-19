import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import get_db
from app.models.enums import ApprovalStatus, TaskStatus
from app.models.tables import (
    AgentExecution,
    ApprovalRequest,
    LlmUsageLog,
    Project,
    Task,
    UsageLog,
    WorkflowRun,
)
from app.schemas.platform import TaskCreate, TaskOut
from app.services.audit import record_audit_log
from app.services.epic_service import EpicService
from app.services.git_diff import GitDiffError, task_git_diff
from app.services.git_manager import GitPolicyError, GitWorkspaceManager
from app.services.settings_service import is_loopback_host
from app.services.usage_service import task_usage_summary
from app.services.workflow_runner import WorkflowRunner

router = APIRouter(prefix="/tasks", tags=["tasks"])


class ClarificationAnswerIn(BaseModel):
    answers: str = Field(min_length=1, max_length=4000)
    actor_id: int = 1


class RollbackRequest(BaseModel):
    confirm: bool
    actor_id: str = "web-owner"


def _execution_duration_ms(execution: AgentExecution) -> int:
    if execution.started_at is None:
        return 0
    started_at = execution.started_at
    finished_at = execution.finished_at or datetime.now(UTC)
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    if finished_at.tzinfo is None:
        finished_at = finished_at.replace(tzinfo=UTC)
    return max(0, int((finished_at - started_at).total_seconds() * 1000))


@router.get("/prompt-templates")
async def get_prompt_templates() -> list[dict]:
    path = Path(__file__).resolve().parents[5] / "configs" / "prompt_templates.json"
    try:
        templates = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=500, detail="Prompt templates are unavailable.") from exc
    if not isinstance(templates, list):
        raise HTTPException(status_code=500, detail="Prompt templates are invalid.")
    return templates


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
        plan_only=payload.plan_only,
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


@router.get("")
async def list_tasks(
    project_code: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    stmt = select(Task).order_by(Task.created_at.desc())
    if project_code:
        project = await db.scalar(select(Project).where(Project.code == project_code))
        if not project:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
        stmt = stmt.where(Task.project_id == project.id)
    tasks = list((await db.scalars(stmt)).all())
    if not tasks:
        return []
    usage_rows = (
        await db.execute(
            select(
                UsageLog.task_id,
                func.coalesce(func.sum(UsageLog.total_tokens), 0).label("total_tokens"),
                func.coalesce(func.sum(UsageLog.estimated_cost_usd), 0).label("cost"),
                func.coalesce(func.sum(UsageLog.duration_ms), 0).label("duration_ms"),
            )
            .where(UsageLog.task_id.in_([task.id for task in tasks]))
            .group_by(UsageLog.task_id)
        )
    ).all()
    usage_by_task = {row.task_id: row for row in usage_rows}
    result = []
    for task in tasks:
        item = TaskOut.model_validate(task).model_dump(mode="json")
        usage = usage_by_task.get(task.id)
        item["usage"] = {
            "total_tokens": int(usage.total_tokens) if usage else 0,
            "estimated_cost_usd": float(usage.cost) if usage else 0.0,
            "duration_ms": int(usage.duration_ms) if usage else 0,
        }
        result.append(item)
    return result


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


@router.get("/{task_id}/usage")
async def get_task_usage(task_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> dict:
    task = await db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    return await task_usage_summary(db, task.id)


@router.get("/{task_id}/pr-summary")
async def get_task_pr_summary(task_id: uuid.UUID, db: AsyncSession = Depends(get_db)) -> dict:
    task = await db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    project = await db.get(Project, task.project_id)
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    workspace_root = get_settings().workspace_root.resolve()
    source_dir = (workspace_root / project.code / "source").resolve()
    if source_dir == workspace_root or not source_dir.is_relative_to(workspace_root):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid workspace path")
    if task.status == TaskStatus.PLAN_COMPLETED.value:
        diff = {"files": []}
    else:
        try:
            diff = await asyncio.to_thread(task_git_diff, source_dir, task.id)
        except GitDiffError as exc:
            message = str(exc).casefold()
            missing_history = (
                "no commit" in message
                or "no committed" in message
                or "does not have any commits" in message
                or "bad revision" in message
                or "ambiguous argument" in message
                or "unknown revision" in message
            )
            if missing_history:
                diff = {"files": []}
            else:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    usage = await task_usage_summary(db, task.id)
    files = []
    for item in diff.get("files", []):
        added = sum(
            1 for line in item["diff"].splitlines()
            if line.startswith("+") and not line.startswith("+++")
        )
        removed = sum(
            1 for line in item["diff"].splitlines()
            if line.startswith("-") and not line.startswith("---")
        )
        files.append(f"- `{item['path']}` (+{added}/-{removed})")
    srs = (task.srs_document or "").strip()
    if len(srs) > 4000:
        srs = srs[:4000] + "\n\n...(truncated)"
    api_contract = task.api_contract_json or {}
    if api_contract:
        full_contract_text = json.dumps(api_contract, ensure_ascii=False, indent=2)
        if len(full_contract_text) <= 5000:
            contract_text = f"```json\n{full_contract_text}\n```"
        else:
            endpoints = api_contract.get("endpoints")
            kept = []
            omitted = 0
            if isinstance(endpoints, list):
                for index, endpoint in enumerate(endpoints):
                    candidate = {"endpoints": [*kept, endpoint]}
                    candidate_text = json.dumps(candidate, ensure_ascii=False, indent=2)
                    if len(candidate_text) <= 5000:
                        kept.append(endpoint)
                    else:
                        omitted = len(endpoints) - index
                        break
                if omitted == 0:
                    omitted = len(endpoints) - len(kept)
            else:
                kept_contract = {}
                omitted = 1
            contract_text = (
                "```json\n"
                + json.dumps({"endpoints": kept}, ensure_ascii=False, indent=2)
                + "\n```\n"
                + f"... (truncated, {omitted} more endpoints)"
            )
    else:
        contract_text = "Không tạo API contract cho task này."
    qa = (task.qa_summary or "Chưa có bằng chứng QA.").strip()[:1800]
    browser = task.browser_qa_json or {}
    browser_summary = browser.get("summary", "Không chạy")
    qa_profiles = task.qa_profiles_json or {}
    profile_lines = [
        f"- **{label}:** {qa_profiles.get(key, {}).get('status', 'NOT_RUN')} "
        f"{qa_profiles.get(key, {}).get('summary', '')}".rstrip()
        for key, label in (
            ("python", "Backend QA"),
            ("node_ts", "Frontend/Node QA"),
            ("db_migration", "DB Migration"),
        )
    ]
    markdown = "\n".join(
        [
            f"# PR Summary: {task.title}",
            "",
            f"- **Project:** {project.code}",
            f"- **Task:** `{task.id}` (`{task.status}`)",
            f"- **Plan only:** {'yes' if task.plan_only else 'no'}",
            "",
            "## Goal",
            task.description,
            "",
            "## SRS / Features",
            srs or "SRS chưa được lưu.",
            "",
            "## Shared API Contract",
            contract_text,
            "",
            "## Changed files",
            *(files or ["- Không có diff file đã commit."]),
            "",
            "## QA evidence",
            f"- **pytest:** {task.qa_status or 'NOT_RUN'}",
            f"- **Report:** {qa}",
            f"- **Browser QA:** {browser_summary}",
            *profile_lines,
            "",
            "## Usage",
            f"- **Tokens:** {usage['total_tokens']:,} "
            f"(input {usage['input_tokens']:,} / output {usage['output_tokens']:,})",
            f"- **Estimated cost:** ${usage['estimated_cost_usd']:.6f}",
            f"- **LLM time:** {usage['duration_ms'] / 1000:.2f}s",
        ]
    )
    return {"task_id": str(task.id), "markdown": markdown}


@router.post("/{task_id}/rollback")
async def rollback_task(
    task_id: uuid.UUID,
    payload: RollbackRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    host = request.client.host if request.client else None
    if not is_loopback_host(host):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Rollback is available only from the local machine.",
        )
    if not payload.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Explicit confirmation is required before rollback.",
        )
    task = await db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    if task.status == TaskStatus.ROLLED_BACK.value:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Task was already rolled back.")
    if task.status in {
        TaskStatus.RUNNING.value,
        TaskStatus.QUEUED.value,
        TaskStatus.PAUSED.value,
    }:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot roll back a task while it is {task.status}.",
        )
    project = await db.get(Project, task.project_id)
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    source_dir = (
        get_settings().workspace_root.resolve() / project.code / "source"
    ).resolve()
    workspace_root = get_settings().workspace_root.resolve()
    if source_dir == workspace_root or not source_dir.is_relative_to(workspace_root):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid workspace path")
    if not task.base_commit_sha:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Task has no saved base commit.")
    try:
        commits = await asyncio.to_thread(
            GitWorkspaceManager(source_dir).rollback_task,
            str(task.id),
            task.base_commit_sha,
        )
    except (GitPolicyError, RuntimeError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    task.status = TaskStatus.ROLLED_BACK.value
    task.failure_reason = "Task changes reverted locally; no remote Git operation was performed."
    await record_audit_log(
        db,
        actor_type="USER",
        actor_id=payload.actor_id,
        project_id=project.id,
        action="TASK_ROLLED_BACK",
        target_resource=f"task:{task.id}",
        details={"commits": commits, "base_commit_sha": task.base_commit_sha},
    )
    await db.commit()
    return {"task_id": str(task.id), "status": task.status, "reverted_commits": commits}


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
    execution_ids = [execution.id for execution in executions]
    execution_usage: dict[uuid.UUID, dict] = {}
    if execution_ids:
        usage_rows = await db.execute(
            select(
                LlmUsageLog.execution_id,
                LlmUsageLog.model_id,
                LlmUsageLog.prompt_tokens,
                LlmUsageLog.completion_tokens,
                LlmUsageLog.cost_usd,
                LlmUsageLog.latency_ms,
                LlmUsageLog.status,
            ).where(LlmUsageLog.execution_id.in_(execution_ids))
        )
        for row in usage_rows:
            summary = execution_usage.setdefault(
                row.execution_id,
                {
                    "requests": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "cost_usd": 0.0,
                    "latency_ms": 0,
                    "failed_requests": 0,
                    "models": [],
                },
            )
            summary["requests"] += 1
            summary["prompt_tokens"] += int(row.prompt_tokens or 0)
            summary["completion_tokens"] += int(row.completion_tokens or 0)
            summary["cost_usd"] += float(row.cost_usd or 0)
            summary["latency_ms"] += int(row.latency_ms or 0)
            summary["failed_requests"] += int(row.status == "FAILED")
            if row.model_id not in summary["models"]:
                summary["models"].append(row.model_id)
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
    detailed_usage = await task_usage_summary(db, task.id)

    return {
        "task": TaskOut.model_validate(task).model_dump(mode="json"),
        "srs_document": task.srs_document,
        "planned_files": task.planned_files_json or [],
        "api_contract": task.api_contract_json or {},
        "qa_evidence": {
            "status": task.qa_status,
            "summary": task.qa_summary,
            "profiles": task.qa_profiles_json or {},
            "browser": task.browser_qa_json or {},
            "git_delivery": task.git_delivery_json or {},
        },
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
                "duration_ms": _execution_duration_ms(ex),
                "usage": {
                    **execution_usage.get(
                        ex.id,
                        {
                            "requests": 0,
                            "prompt_tokens": 0,
                            "completion_tokens": 0,
                            "cost_usd": 0.0,
                            "latency_ms": 0,
                            "failed_requests": 0,
                            "models": [],
                        },
                    ),
                    "total_tokens": (
                        execution_usage.get(ex.id, {}).get("prompt_tokens", 0)
                        + execution_usage.get(ex.id, {}).get("completion_tokens", 0)
                    ),
                },
            }
            for ex in executions
        ],
        "usage": {
            "requests": int(usage_row.requests or 0),
            "prompt_tokens": int(usage_row.prompt_tokens or 0),
            "completion_tokens": int(usage_row.completion_tokens or 0),
            "total_cost_usd": float(usage_row.total_cost_usd or 0),
            **detailed_usage,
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


@router.post(
    "/{task_id}/retry",
    response_model=TaskOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_task(
    task_id: uuid.UUID,
    actor_id: str = "system",
    db: AsyncSession = Depends(get_db),
) -> Task:
    task = await db.get(Task, task_id)
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")
    if task.status not in {TaskStatus.FAILED.value, TaskStatus.ESCALATED.value}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only failed or escalated tasks can be retried from a saved workflow checkpoint.",
        )
    project = await db.get(Project, task.project_id)
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    workflow = await db.scalar(
        select(WorkflowRun)
        .where(WorkflowRun.task_id == task_id)
        .order_by(WorkflowRun.started_at.desc())
    )
    task.status = TaskStatus.QUEUED.value
    task.failure_reason = None
    await record_audit_log(
        db,
        actor_type="USER",
        actor_id=actor_id,
        project_id=project.id,
        action="TASK_RETRY_REQUESTED",
        target_resource=f"task:{task.id}",
        details={"workflow_run_id": str(workflow.id) if workflow else None},
    )
    await db.commit()
    await db.refresh(task)

    notify_user_id = int(actor_id) if actor_id.isdigit() else project.created_by
    runner = WorkflowRunner.get()
    try:
        if workflow is None:
            runner.schedule_start(
                task.id,
                notify_user_id,
                project_id=str(project.id),
            )
        else:
            runner.schedule_task_retry(
                task.id,
                notify_user_id,
                project_id=str(project.id),
            )
    except RuntimeError as exc:
        task.status = TaskStatus.FAILED.value
        task.failure_reason = f"Retry could not be scheduled: {str(exc)[:500]}"
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=task.failure_reason,
        ) from exc
    return task


@router.post("/{task_id}/resume", response_model=TaskOut)
async def resume_task(task_id: uuid.UUID, actor_id: str = "system", db: AsyncSession = Depends(get_db)) -> Task:
    return await _transition_task(db, task_id, TaskStatus.RUNNING, "TASK_RESUMED", actor_id)


@router.post("/{task_id}/cancel", response_model=TaskOut)
async def cancel_task(
    task_id: uuid.UUID,
    actor_id: str = "system",
    db: AsyncSession = Depends(get_db),
) -> Task:
    task = await _transition_task(db, task_id, TaskStatus.CANCELLED, "TASK_CANCELLED", actor_id)
    await EpicService().on_task_finished(db, task_id)
    return task

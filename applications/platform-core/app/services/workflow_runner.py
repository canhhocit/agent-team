import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import structlog
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from sqlalchemy import select

from app.core.config import get_settings
from app.db.session import AsyncSessionLocal
from app.models.enums import ApprovalStatus, TaskStatus, WorkflowStatus
from app.models.tables import ApprovalRequest, Project, Task, WorkflowRun
from app.services.agent_registry import ensure_default_agents
from app.services.agent_runtime import AgentRuntime
from app.services.audit import record_audit_log
from app.services.event_bus import get_event_bus
from app.workflow.graph import build_sdlc_graph
from app.workflow.teams import classify_task_complexity

logger = structlog.get_logger(__name__)
EVENT_CHANNEL = "aiteam:events"


class WorkflowRunner:
    """Manages background execution, checkpointing, and Redis event publishing for SDLC workflows."""

    _instance: "WorkflowRunner | None" = None

    def __init__(self) -> None:
        self.settings = get_settings()
        self._checkpointer_cm = None
        self.checkpointer = None
        self.redis: Any | None = None
        self.runtime = AgentRuntime(event_publisher=self._publish)
        self.graph = None

    @classmethod
    def get(cls) -> "WorkflowRunner":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def startup(self) -> None:
        if self.settings.redis_url:
            try:
                import redis.asyncio as aioredis

                self.redis = aioredis.from_url(self.settings.redis_url, decode_responses=True)
                await self.redis.ping()
            except ImportError as exc:
                logger.warning("redis_dependency_missing_using_local_event_bus", error=str(exc))
                self.redis = None
            except Exception as exc:
                logger.info("redis_unavailable_using_local_event_bus", error=str(exc))
                self.redis = None

        pg_dsn = self.settings.database_url.replace("postgresql+asyncpg://", "postgresql://")
        if pg_dsn.startswith("postgresql://"):
            try:
                from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

                self._checkpointer_cm = AsyncPostgresSaver.from_conn_string(pg_dsn)
                self.checkpointer = await self._checkpointer_cm.__aenter__()
                await self.checkpointer.setup()
                logger.info("workflow_checkpointer_ready", backend="postgres")
            except ImportError as exc:
                logger.warning("postgres_checkpoint_dependency_missing_using_memory", error=str(exc))
                self.checkpointer = MemorySaver()
            except Exception as exc:
                logger.warning("postgres_checkpointer_fallback", error=str(exc))
                self.checkpointer = MemorySaver()
        else:
            logger.info("workflow_checkpointer_ready", backend="memory_lite")
            self.checkpointer = MemorySaver()
        self.graph = build_sdlc_graph(self.runtime, AsyncSessionLocal, checkpointer=self.checkpointer)

    async def shutdown(self) -> None:
        if self._checkpointer_cm is not None:
            await self._checkpointer_cm.__aexit__(None, None, None)
        if self.redis is not None:
            await self.redis.aclose()

    async def _discard_lite_checkpoint(self, thread_id: str) -> None:
        if isinstance(self.checkpointer, MemorySaver):
            await self.checkpointer.adelete_thread(thread_id)

    async def _publish(self, payload: dict) -> None:
        await get_event_bus().publish(payload)
        if self.redis is None:
            return
        try:
            await self.redis.publish(EVENT_CHANNEL, json.dumps(payload))
        except Exception as exc:
            logger.warning("redis_publish_failed", error=str(exc))

    def schedule_start(self, task_id: uuid.UUID, notify_user_id: int | None) -> None:
        asyncio.create_task(self._run_start(task_id, notify_user_id))

    def schedule_resume(self, approval_id: uuid.UUID, decision: str, notify_user_id: int) -> None:
        asyncio.create_task(self._run_resume(approval_id, decision, notify_user_id))

    async def _run_start(self, task_id: uuid.UUID, notify_user_id: int | None) -> None:
        if self.graph is None:
            return
        async with AsyncSessionLocal() as db:
            await ensure_default_agents(db)
            task = await db.scalar(select(Task).where(Task.id == task_id))
            if not task:
                return
            project = await db.scalar(select(Project).where(Project.id == task.project_id))
            if not project:
                return

            thread_id = f"task-{task.id}"
            wf = WorkflowRun(
                task_id=task.id,
                thread_id=thread_id,
                current_node="ba_analysis",
                status=WorkflowStatus.WF_RUNNING.value,
            )
            task.status = TaskStatus.RUNNING.value
            db.add(wf)
            await db.commit()
            await db.refresh(wf)

            goal_text = f"{task.title}\n{task.description}"
            init_state = {
                "project_id": str(project.id),
                "project_code": project.code,
                "task_id": str(task.id),
                "workflow_run_id": str(wf.id),
                "autonomy_mode": task.autonomy_mode_override or project.autonomy_mode,
                "complexity": classify_task_complexity(goal_text),
                "goal": goal_text,
                "loop_count": 0,
                "max_loops": task.max_retries,
                "retry_count": 0,
                "max_retries": task.max_retries,
                "last_error_hash": "",
                "qa_feedback": "",
            }
            user_id = notify_user_id or project.created_by

        await self._publish(
            {
                "type": "TASK_STATUS",
                "task_id": str(task_id),
                "project_code": project.code,
                "status": TaskStatus.RUNNING.value,
                "message": "Workflow started.",
            }
        )
        try:
            result = await self.graph.ainvoke(
                init_state,
                config={"configurable": {"thread_id": thread_id}},
            )
            await self._handle_graph_result(task_id, wf.id, project.id, project.code, user_id, result)
        except Exception as exc:
            logger.exception("workflow_start_failed", task_id=str(task_id))
            await self._mark_failed(task_id, wf.id, user_id, str(exc))

    async def _run_resume(self, approval_id: uuid.UUID, decision: str, notify_user_id: int) -> None:
        if self.graph is None:
            return
        async with AsyncSessionLocal() as db:
            req = await db.scalar(select(ApprovalRequest).where(ApprovalRequest.id == approval_id))
            if not req:
                return
            wf = await db.scalar(select(WorkflowRun).where(WorkflowRun.id == req.workflow_run_id))
            project = await db.scalar(select(Project).where(Project.id == req.project_id))
            task = await db.scalar(select(Task).where(Task.id == req.task_id))
            if not wf or not project or not task:
                return
            task.status = TaskStatus.RUNNING.value
            wf.status = WorkflowStatus.WF_RUNNING.value
            await db.commit()

        await self._publish(
            {
                "type": "TASK_STATUS",
                "task_id": str(task.id),
                "project_code": project.code,
                "status": TaskStatus.RUNNING.value,
                "message": "Workflow resumed.",
            }
        )
        try:
            result = await self.graph.ainvoke(
                Command(resume=decision),
                config={"configurable": {"thread_id": wf.thread_id}},
            )
            await self._handle_graph_result(task.id, wf.id, project.id, project.code, notify_user_id, result)
        except Exception as exc:
            logger.exception("workflow_resume_failed", task_id=str(task.id))
            await self._mark_failed(task.id, wf.id, notify_user_id, str(exc))

    async def _handle_graph_result(
        self,
        task_id: uuid.UUID,
        wf_id: uuid.UUID,
        project_id: uuid.UUID,
        project_code: str,
        user_id: int | None,
        result: dict,
    ) -> None:
        async with AsyncSessionLocal() as db:
            task = await db.scalar(select(Task).where(Task.id == task_id))
            wf = await db.scalar(select(WorkflowRun).where(WorkflowRun.id == wf_id))
            if not task or not wf:
                return
            task.retry_count = int(
                result.get("retry_count", result.get("loop_count", task.retry_count))
            )
            wf.loop_count = task.retry_count

            if "__interrupt__" in result:
                interrupts = result["__interrupt__"]
                if not interrupts:
                    raise RuntimeError("Workflow interrupted without an approval payload")
                approval_payload = getattr(interrupts[0], "value", None)
                if not isinstance(approval_payload, dict):
                    raise RuntimeError("Workflow interrupt payload must be an object")
                action_type = approval_payload.get("action_type")
                if not isinstance(action_type, str) or not action_type:
                    raise RuntimeError("Workflow interrupt payload is missing action_type")

                approval = ApprovalRequest(
                    project_id=project_id,
                    task_id=task_id,
                    workflow_run_id=wf_id,
                    action_type=action_type,
                    payload=approval_payload,
                    status=ApprovalStatus.AP_PENDING.value,
                    requested_by_agent=str(
                        approval_payload.get("requested_by_agent", "orchestrator")
                    ),
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
                )
                db.add(approval)
                task.status = TaskStatus.WAITING_APPROVAL.value
                wf.status = WorkflowStatus.WF_WAITING_APPROVAL.value
                wf.current_node = action_type
                await db.commit()
                await db.refresh(approval)

                await self._publish(
                    {
                        "type": "APPROVAL_REQUIRED",
                        "user_id": user_id,
                        "approval_id": str(approval.id),
                        "project_code": project_code,
                        "task_id": str(task_id),
                        "action_type": action_type,
                        "payload": approval_payload,
                    }
                )
                return

            escalated = bool(result.get("escalated", False))
            task.status = TaskStatus.ESCALATED.value if escalated else TaskStatus.COMPLETED.value
            wf.status = WorkflowStatus.WF_ESCALATED.value if escalated else WorkflowStatus.WF_COMPLETED.value
            await record_audit_log(
                db,
                actor_type="SYSTEM",
                actor_id="orchestrator",
                project_id=project_id,
                action="WORKFLOW_FINISHED",
                target_resource=f"task:{task_id}",
                details={"escalated": escalated, "branch": result.get("git_branch", "")},
            )
            await db.commit()

            await self._publish(
                {
                    "type": "TASK_COMPLETED",
                    "user_id": user_id,
                    "project_code": project_code,
                    "task_id": str(task_id),
                    "git_branch": result.get("git_branch", ""),
                    "final_report": result.get("final_report", "")[:1200],
                }
            )
            await self._discard_lite_checkpoint(wf.thread_id)

    async def _mark_failed(
        self,
        task_id: uuid.UUID,
        wf_id: uuid.UUID,
        user_id: int | None,
        error: str,
    ) -> None:
        async with AsyncSessionLocal() as db:
            task = await db.scalar(select(Task).where(Task.id == task_id))
            wf = await db.scalar(select(WorkflowRun).where(WorkflowRun.id == wf_id))
            if task:
                task.status = TaskStatus.FAILED.value
            if wf:
                wf.status = WorkflowStatus.WF_FAILED.value
            await db.commit()
        await self._publish(
            {
                "type": "TASK_FAILED",
                "user_id": user_id,
                "task_id": str(task_id),
                "error": error[:600],
            }
        )
        if wf:
            await self._discard_lite_checkpoint(wf.thread_id)

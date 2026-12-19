import asyncio
import json
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import structlog
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.db.session import AsyncSessionLocal
from app.models.enums import ApprovalStatus, TaskStatus, WorkflowStatus
from app.models.tables import ApprovalRequest, Project, Task, WorkflowRun
from app.services.agent_registry import ensure_default_agents
from app.services.agent_runtime import AgentRuntime
from app.services.audit import record_audit_log
from app.services.event_bus import get_event_bus
from app.services.settings_service import SettingsService
from app.workflow.graph import build_sdlc_graph
from app.workflow.teams import classify_task_complexity

logger = structlog.get_logger(__name__)
EVENT_CHANNEL = "aiteam:events"


@dataclass(frozen=True)
class _WorkflowJob:
    kind: str
    item_id: uuid.UUID
    project_id: str
    notify_user_id: int | None
    decision: Any = None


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
        self._ready_projects: asyncio.Queue[str] = asyncio.Queue()
        self._project_queues: dict[str, deque[_WorkflowJob]] = {}
        self._ready_project_ids: set[str] = set()
        self._active_jobs: dict[str, _WorkflowJob] = {}
        self._reserved_projects: set[str] = set()
        self._active_project_count = 0
        self._concurrency_condition = asyncio.Condition()
        self._workers: list[asyncio.Task] = []
        self._shutting_down = False

    @classmethod
    def get(cls) -> "WorkflowRunner":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def startup(self) -> None:
        async with AsyncSessionLocal() as db:
            await SettingsService().apply_stored(db)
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

        database_url = make_url(self.settings.database_url)
        if database_url.get_backend_name() == "postgresql":
            pg_dsn = self.settings.database_url.replace(
                "postgresql+asyncpg://",
                "postgresql://",
            )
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
        elif database_url.get_backend_name() == "sqlite" and database_url.database not in {
            None,
            "",
            ":memory:",
        }:
            try:
                from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
            except ImportError as exc:
                raise RuntimeError(
                    "Persistent SQLite workflow resume requires langgraph-checkpoint-sqlite."
                ) from exc
            database_path = Path(database_url.database).resolve()
            database_path.parent.mkdir(parents=True, exist_ok=True)
            checkpoint_path = database_path.with_name(
                f"{database_path.name}.checkpoints.sqlite3"
            )
            self._checkpointer_cm = AsyncSqliteSaver.from_conn_string(
                str(checkpoint_path)
            )
            self.checkpointer = await self._checkpointer_cm.__aenter__()
            await self.checkpointer.setup()
            logger.info(
                "workflow_checkpointer_ready",
                backend="sqlite",
                path=str(checkpoint_path),
            )
        else:
            logger.info("workflow_checkpointer_ready", backend="memory_ephemeral")
            self.checkpointer = MemorySaver()
        self.graph = build_sdlc_graph(self.runtime, AsyncSessionLocal, checkpointer=self.checkpointer)
        self._start_workers()

    async def shutdown(self) -> None:
        self._shutting_down = True
        for worker in self._workers:
            worker.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

        queued_jobs = [
            job
            for jobs in self._project_queues.values()
            for job in jobs
        ]
        self._project_queues.clear()
        self._ready_project_ids.clear()
        while not self._ready_projects.empty():
            self._ready_projects.get_nowait()
            self._ready_projects.task_done()
        for job in queued_jobs:
            await self._mark_shutdown_job(job)

        if self._checkpointer_cm is not None:
            await self._checkpointer_cm.__aexit__(None, None, None)
            self._checkpointer_cm = None
        if self.redis is not None:
            await self.redis.aclose()
            self.redis = None

    def _start_workers(self) -> None:
        if self._workers:
            return
        self._shutting_down = False
        self._workers = [
            asyncio.create_task(self._worker(), name=f"workflow-worker-{index + 1}")
            for index in range(4)
        ]

    async def notify_concurrency_change(self) -> None:
        async with self._concurrency_condition:
            self._concurrency_condition.notify_all()

    def _schedule(self, job: _WorkflowJob) -> None:
        if self._shutting_down:
            raise RuntimeError("Cannot schedule workflow work while the server is shutting down.")
        if not job.project_id:
            raise ValueError("Workflow jobs require a project ID.")
        jobs = self._project_queues.setdefault(job.project_id, deque())
        jobs.append(job)
        self._queue_project_if_ready(job.project_id)

    def _queue_project_if_ready(self, project_id: str) -> None:
        if (
            self._shutting_down
            or project_id in self._active_jobs
            or project_id in self._reserved_projects
            or project_id in self._ready_project_ids
        ):
            return
        if self._project_queues.get(project_id):
            self._ready_project_ids.add(project_id)
            self._ready_projects.put_nowait(project_id)

    async def _worker(self) -> None:
        while True:
            project_id = await self._ready_projects.get()
            self._ready_project_ids.discard(project_id)
            self._reserved_projects.add(project_id)
            jobs = self._project_queues.get(project_id)
            job = jobs.popleft() if jobs else None
            acquired_slot = False
            try:
                if job is None:
                    continue
                async with self._concurrency_condition:
                    await self._concurrency_condition.wait_for(
                        lambda: self._shutting_down
                        or self._active_project_count < self.settings.max_concurrent_tasks
                    )
                    if self._shutting_down:
                        raise asyncio.CancelledError
                    self._active_project_count += 1
                    acquired_slot = True
                self._active_jobs[project_id] = job
                if job.kind == "start":
                    await self._run_start(job.item_id, job.notify_user_id)
                elif job.kind == "resume":
                    await self._run_resume(
                        job.item_id,
                        job.decision,
                        job.notify_user_id or 0,
                    )
                else:
                    await self._run_task_retry(job.item_id, job.notify_user_id)
            except asyncio.CancelledError:
                if job is not None:
                    shutdown_task = asyncio.create_task(self._mark_shutdown_job(job))
                    try:
                        await asyncio.shield(shutdown_task)
                    except asyncio.CancelledError:
                        await shutdown_task
                raise
            except Exception:
                logger.exception(
                    "workflow_worker_job_failed",
                    job_kind=job.kind if job else "unknown",
                    job_id=str(job.item_id) if job else "unknown",
                )
            finally:
                self._active_jobs.pop(project_id, None)
                self._reserved_projects.discard(project_id)
                if acquired_slot:
                    async with self._concurrency_condition:
                        self._active_project_count -= 1
                        self._concurrency_condition.notify_all()
                if jobs is not None and not jobs:
                    self._project_queues.pop(project_id, None)
                elif not self._shutting_down:
                    self._queue_project_if_ready(project_id)
                self._ready_projects.task_done()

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

    async def publish_event(self, payload: dict) -> None:
        await self._publish(payload)

    async def _notify_epic_task_finished(self, task_id: uuid.UUID) -> None:
        try:
            from app.services.epic_service import EpicService

            await EpicService(workflow_runner=self).handle_finished_task(task_id)
        except Exception:
            logger.exception("epic_task_finished_hook_failed", task_id=str(task_id))

    def schedule_start(
        self,
        task_id: uuid.UUID,
        notify_user_id: int | None,
        *,
        project_id: str,
    ) -> None:
        self._schedule(
            _WorkflowJob("start", task_id, project_id, notify_user_id)
        )

    def schedule_resume(
        self,
        approval_id: uuid.UUID,
        decision: Any,
        notify_user_id: int,
        *,
        project_id: str,
    ) -> None:
        self._schedule(
            _WorkflowJob(
                "resume",
                approval_id,
                project_id,
                notify_user_id,
                decision,
            )
        )

    def schedule_task_retry(
        self,
        task_id: uuid.UUID,
        notify_user_id: int | None,
        *,
        project_id: str,
    ) -> None:
        self._schedule(
            _WorkflowJob("retry", task_id, project_id, notify_user_id)
        )

    async def _mark_shutdown_job(self, job: _WorkflowJob) -> None:
        reason = "Workflow interrupted because the server is shutting down."
        async with AsyncSessionLocal() as db:
            if job.kind == "start":
                task = await db.get(Task, job.item_id)
                workflow = await db.scalar(
                    select(WorkflowRun)
                    .where(WorkflowRun.task_id == job.item_id)
                    .order_by(WorkflowRun.started_at.desc())
                )
            elif job.kind == "resume":
                approval = await db.get(ApprovalRequest, job.item_id)
                task = await db.get(Task, approval.task_id) if approval else None
                workflow = (
                    await db.get(WorkflowRun, approval.workflow_run_id)
                    if approval
                    else None
                )
            else:
                task = await db.get(Task, job.item_id)
                workflow = await db.scalar(
                    select(WorkflowRun)
                    .where(WorkflowRun.task_id == job.item_id)
                    .order_by(WorkflowRun.started_at.desc())
                )
            if task is None:
                return
            if task.status in {
                TaskStatus.COMPLETED.value,
                TaskStatus.FAILED.value,
                TaskStatus.CANCELLED.value,
                TaskStatus.ESCALATED.value,
            }:
                return
            task.status = TaskStatus.FAILED.value
            task.failure_reason = (
                f"{reason} Retry can continue from the last saved checkpoint."
            )
            if workflow is not None:
                workflow.status = WorkflowStatus.WF_FAILED.value
                workflow.current_node = "SERVER_SHUTDOWN"
            await db.commit()
        try:
            await self._publish(
                {
                    "type": "TASK_FAILED",
                    "task_id": str(task.id),
                    "status": TaskStatus.FAILED.value,
                    "error": task.failure_reason,
                }
            )
        except Exception:
            logger.exception(
                "workflow_shutdown_event_publish_failed",
                task_id=str(job.item_id),
            )
        await self._notify_epic_task_finished(task.id)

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

            task.failure_reason = None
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
                "plan_only": task.plan_only,
                "complexity": classify_task_complexity(goal_text),
                "goal": goal_text,
                "loop_count": 0,
                "max_loops": task.max_retries,
                "retry_count": 0,
                "max_retries": task.max_retries,
                "last_error_hash": "",
                "qa_feedback": "",
                "external_docs_context": "",
                "clarification_questions": [],
                "clarification_answers": None,
                "clarification_history": [],
                "clarification_round": 0,
                "max_clarification_rounds": 2,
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

    async def _run_resume(self, approval_id: uuid.UUID, decision: Any, notify_user_id: int) -> None:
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
            task.failure_reason = None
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

    async def _run_task_retry(
        self,
        task_id: uuid.UUID,
        notify_user_id: int | None,
    ) -> None:
        if self.graph is None:
            return
        async with AsyncSessionLocal() as db:
            task = await db.get(Task, task_id)
            if task is None:
                return
            project = await db.get(Project, task.project_id)
            wf = await db.scalar(
                select(WorkflowRun)
                .where(WorkflowRun.task_id == task_id)
                .order_by(WorkflowRun.started_at.desc())
            )
            if project is None or wf is None:
                raise RuntimeError("Failed workflow retry requires its project and workflow run.")
            previous_workflow_status = wf.status
            task.status = TaskStatus.RUNNING.value
            task.failure_reason = None
            wf.status = WorkflowStatus.WF_RUNNING.value
            await db.commit()
            goal_text = f"{task.title}\n{task.description}"
            init_state = {
                "project_id": str(project.id),
                "project_code": project.code,
                "task_id": str(task.id),
                "workflow_run_id": str(wf.id),
                "autonomy_mode": task.autonomy_mode_override or project.autonomy_mode,
                "plan_only": task.plan_only,
                "complexity": classify_task_complexity(goal_text),
                "goal": goal_text,
                "loop_count": 0,
                "max_loops": task.max_retries,
                "retry_count": 0,
                "max_retries": task.max_retries,
                "last_error_hash": "",
                "qa_feedback": "",
                "external_docs_context": "",
                "clarification_questions": [],
                "clarification_answers": None,
                "clarification_history": [],
                "clarification_round": 0,
                "max_clarification_rounds": 2,
            }
            thread_config = {"configurable": {"thread_id": wf.thread_id}}
            user_id = notify_user_id or project.created_by

        await self._publish(
            {
                "type": "TASK_STATUS",
                "task_id": str(task_id),
                "project_code": project.code,
                "status": TaskStatus.RUNNING.value,
                "message": "Retrying from the last saved workflow checkpoint.",
            }
        )
        try:
            snapshot = await self.graph.aget_state(thread_config)
            if not snapshot.values:
                graph_input = init_state
            elif previous_workflow_status == WorkflowStatus.WF_FAILED.value:
                graph_input = None
            elif snapshot.values.get("dev_error"):
                graph_input = Command(
                    update={"dev_error": {}, "approval_decision": ""},
                    goto="dev_implementation",
                )
            elif snapshot.values.get("test_status") == "FAIL":
                graph_input = Command(
                    update={
                        "approval_decision": "",
                        "last_error_hash": "",
                        "max_retries": max(task.max_retries, 1),
                        "max_loops": max(task.max_retries, 1),
                        "qa_retry_allowed": True,
                        "retry_count": 0,
                        "loop_count": 0,
                    },
                    goto="dev_implementation",
                )
            elif snapshot.values.get("test_status") == "UNVERIFIED":
                graph_input = Command(
                    update={"approval_decision": ""},
                    goto="test_execution",
                )
            elif (snapshot.values.get("git_delivery") or {}).get("status") == "FAILED":
                graph_input = Command(
                    update={"approval_decision": "", "git_delivery": {}},
                    goto="git_delivery_prepare",
                )
            else:
                raise RuntimeError(
                    "The saved workflow checkpoint has no supported retry stage."
                )
            result = await self.graph.ainvoke(graph_input, config=thread_config)
            await self._handle_graph_result(
                task.id,
                wf.id,
                project.id,
                project.code,
                user_id,
                result,
            )
        except Exception as exc:
            logger.exception("workflow_task_retry_failed", task_id=str(task_id))
            await self._mark_failed(task_id, wf.id, user_id, str(exc))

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
            task.srs_document = result.get("srs_document") or task.srs_document
            task.planned_files_json = result.get("planned_files", task.planned_files_json or [])
            task.api_contract_json = result.get("api_contract") or task.api_contract_json
            task.base_commit_sha = result.get("base_commit_sha") or task.base_commit_sha
            task.qa_status = result.get("test_status") or task.qa_status
            task.qa_summary = result.get("test_report") or task.qa_summary
            task.qa_profiles_json = result.get("qa_profiles") or task.qa_profiles_json
            task.browser_qa_json = result.get("browser_qa") or task.browser_qa_json
            task.git_delivery_json = result.get("git_delivery") or task.git_delivery_json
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
            plan_completed = bool(result.get("plan_only_completed"))
            task.status = (
                TaskStatus.PLAN_COMPLETED.value
                if plan_completed
                else TaskStatus.ESCALATED.value if escalated else TaskStatus.COMPLETED.value
            )
            wf.status = WorkflowStatus.WF_ESCALATED.value if escalated else WorkflowStatus.WF_COMPLETED.value
            await record_audit_log(
                db,
                actor_type="SYSTEM",
                actor_id="orchestrator",
                project_id=project_id,
                action="WORKFLOW_FINISHED",
                target_resource=f"task:{task_id}",
                details={
                    "escalated": escalated,
                    "plan_only": plan_completed,
                    "branch": result.get("git_branch", ""),
                },
            )
            await db.commit()

            await self._publish(
                {
                    "type": "TASK_COMPLETED",
                    "user_id": user_id,
                    "project_code": project_code,
                    "task_id": str(task_id),
                    "git_branch": result.get("git_branch", ""),
                    "status": task.status,
                    "plan_only": plan_completed,
                    "final_report": result.get("final_report", "")[:1200],
                    "git_delivery": result.get("git_delivery", {}),
                }
            )
            if not escalated:
                await self._discard_lite_checkpoint(wf.thread_id)
        await self._notify_epic_task_finished(task_id)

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
                task.failure_reason = error[:2000]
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
        await self._notify_epic_task_finished(task_id)

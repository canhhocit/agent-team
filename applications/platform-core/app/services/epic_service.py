import asyncio
import heapq
import json
import re
import uuid
from collections import defaultdict
from collections.abc import Awaitable, Callable
from html import escape
from pathlib import Path
from typing import Any, ClassVar

import httpx
import structlog
from app.core.config import get_settings
from app.db.session import AsyncSessionLocal
from app.models.enums import EpicStatus, EpicSubtaskStatus, TaskStatus
from app.models.tables import Epic, EpicSubtask, Project, Task
from app.services.llm_gateway import LLMGatewayClient
from app.services.repo_context import build_repo_context
from app.services.settings_service import SettingsService
from app.services.workspace import ensure_project_workspace
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = structlog.get_logger(__name__)

EventPublisher = Callable[[dict[str, Any]], Awaitable[None]]


class EpicPlanValidationError(ValueError):
    """Raised when an LLM-generated epic plan is malformed or unsafe to schedule."""


def _strip_json_fence(content: str) -> str:
    stripped = content.strip()
    match = re.fullmatch(
        r"```(?:json)?\s*(.*?)\s*```", stripped, flags=re.IGNORECASE | re.DOTALL
    )
    if match:
        return match.group(1).strip()
    return stripped


def _risk_level(
    title: str, prompt: str, proposed: Any, reasons: Any
) -> tuple[str, list[str]]:
    if not isinstance(proposed, str) or proposed.lower() not in {
        "low",
        "medium",
        "high",
    }:
        raise EpicPlanValidationError("risk_level must be one of low, medium, or high.")
    if not isinstance(reasons, list) or any(
        not isinstance(item, str) for item in reasons
    ):
        raise EpicPlanValidationError("risk_reasons must be a list of strings.")

    level = proposed.lower()
    normalized_reasons = [item.strip()[:300] for item in reasons if item.strip()][:8]
    content = f"{title}\n{prompt}".casefold()

    high_rules = (
        (r"(?<![\w])\.env(?:\b|$)", "Touches .env or environment secrets."),
        (r"\bsecret(?:s)?\b", "Touches secrets or secret material."),
        (
            r"\b(?:alembic|migration|migrations|schema migration)\b",
            "Touches database migrations.",
        ),
        (
            r"\b(?:delete|drop|truncate|remove|erase)\b",
            "May delete project data or files.",
        ),
        (
            (
                r"\bmcp\b.*\b(?:write|writes|modify|update|delete|create)\b"
                r"|\b(?:write|writes|modify|update|delete|create)\b.*\bmcp\b"
            ),
            "Writes through an MCP capability.",
        ),
    )
    medium_rules = (
        (r"\btoken(?:s)?\b", "Touches token handling or credential flow."),
        (
            r"\bauth(?:entication|orization)?\b",
            "Touches authentication or authorization.",
        ),
        (r"\bconfig(?:uration)?\b", "Touches runtime configuration."),
    )

    for pattern, reason in high_rules:
        if re.search(pattern, content):
            level = "high"
            if reason not in normalized_reasons:
                normalized_reasons.append(reason)
    for pattern, reason in medium_rules:
        if re.search(pattern, content):
            if level == "low":
                level = "medium"
            if reason not in normalized_reasons:
                normalized_reasons.append(reason)

    return level, normalized_reasons


def _dependency_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seq_orders = {item["seq_order"] for item in items}
    incoming = {item["seq_order"]: set(item["depends_on"]) for item in items}
    for seq_order, dependencies in incoming.items():
        missing = dependencies - seq_orders
        if missing:
            raise EpicPlanValidationError(
                f"Subtask {seq_order} depends on unknown seq_order(s): {sorted(missing)}."
            )
        if seq_order in dependencies:
            raise EpicPlanValidationError(
                f"Subtask {seq_order} cannot depend on itself."
            )

    dependents: dict[int, set[int]] = defaultdict(set)
    for seq_order, dependencies in incoming.items():
        for dependency in dependencies:
            dependents[dependency].add(seq_order)
    ready = [
        seq_order for seq_order, dependencies in incoming.items() if not dependencies
    ]
    heapq.heapify(ready)
    visited: list[int] = []
    while ready:
        seq_order = heapq.heappop(ready)
        visited.append(seq_order)
        for dependent in dependents[seq_order]:
            incoming[dependent].remove(seq_order)
            if not incoming[dependent]:
                heapq.heappush(ready, dependent)
    if len(visited) != len(items):
        cycle_nodes = sorted(seq_order for seq_order, deps in incoming.items() if deps)
        raise EpicPlanValidationError(
            f"Dependency cycle detected among subtask seq_order(s): {cycle_nodes}."
        )
    return sorted(items, key=lambda item: item["seq_order"])


def validate_epic_plan(
    raw_plan: str | dict[str, Any] | list[Any],
) -> list[dict[str, Any]]:
    if isinstance(raw_plan, str):
        try:
            plan = json.loads(_strip_json_fence(raw_plan))
        except json.JSONDecodeError as exc:
            raise EpicPlanValidationError(
                f"LLM returned invalid JSON: {exc.msg}."
            ) from exc
    else:
        plan = raw_plan

    if isinstance(plan, dict):
        plan = plan.get("subtasks")
    if not isinstance(plan, list) or not 1 <= len(plan) <= 8:
        raise EpicPlanValidationError(
            "Epic plan must contain between 1 and 8 subtasks."
        )

    normalized: list[dict[str, Any]] = []
    seen_orders: set[int] = set()
    for index, item in enumerate(plan, start=1):
        if not isinstance(item, dict):
            raise EpicPlanValidationError(f"Subtask {index} must be a JSON object.")
        seq_order = item.get("seq_order", index)
        if (
            isinstance(seq_order, bool)
            or not isinstance(seq_order, int)
            or seq_order < 1
        ):
            raise EpicPlanValidationError(f"Subtask {index} has an invalid seq_order.")
        if seq_order in seen_orders:
            raise EpicPlanValidationError(f"Duplicate seq_order: {seq_order}.")
        seen_orders.add(seq_order)

        title = item.get("title")
        prompt = item.get("prompt")
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 255:
            raise EpicPlanValidationError(
                f"Subtask {seq_order} title must be non-empty and <=255 characters."
            )
        if (
            not isinstance(prompt, str)
            or not prompt.strip()
            or len(prompt.strip()) > 12000
        ):
            raise EpicPlanValidationError(
                f"Subtask {seq_order} prompt must be non-empty and <=12000 characters."
            )

        raw_dependencies = item.get("depends_on", [])
        if not isinstance(raw_dependencies, list):
            raise EpicPlanValidationError(
                f"Subtask {seq_order} depends_on must be a list."
            )
        dependencies: list[int] = []
        for dependency in raw_dependencies:
            if isinstance(dependency, bool):
                raise EpicPlanValidationError(
                    f"Subtask {seq_order} has an invalid dependency."
                )
            if isinstance(dependency, int):
                dependency_order = dependency
            elif isinstance(dependency, str) and dependency.strip().isdigit():
                dependency_order = int(dependency.strip())
            else:
                raise EpicPlanValidationError(
                    f"Subtask {seq_order} dependencies must reference seq_order numbers."
                )
            if dependency_order in dependencies:
                raise EpicPlanValidationError(
                    f"Subtask {seq_order} has duplicate dependencies."
                )
            dependencies.append(dependency_order)

        risk, reasons = _risk_level(
            title.strip(),
            prompt.strip(),
            item.get("risk_level"),
            item.get("risk_reasons", []),
        )
        normalized.append(
            {
                "seq_order": seq_order,
                "title": title.strip(),
                "prompt": prompt.strip(),
                "depends_on": dependencies,
                "risk_level": risk,
                "risk_reasons": reasons,
            }
        )

    return _dependency_order(normalized)


class EpicService:
    _dispatch_locks: ClassVar[dict[tuple[int, uuid.UUID], asyncio.Lock]] = {}

    def __init__(
        self,
        *,
        gateway: Any | None = None,
        event_publisher: EventPublisher | None = None,
        workflow_runner: Any | None = None,
        repo_context_builder: Callable[[Path, str], str] = build_repo_context,
        telegram_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.gateway = gateway or LLMGatewayClient()
        self.event_publisher = event_publisher
        self.workflow_runner = workflow_runner
        self.repo_context_builder = repo_context_builder
        self.telegram_transport = telegram_transport
        self.settings_service = SettingsService()

    async def _publish(self, payload: dict[str, Any]) -> None:
        if self.event_publisher is not None:
            await self.event_publisher(payload)
            return
        runner = self.workflow_runner
        if runner is None:
            from app.services.workflow_runner import WorkflowRunner

            runner = WorkflowRunner.get()
        await runner.publish_event(payload)
        from app.services.workflow_runner import WorkflowRunner

        if isinstance(runner, WorkflowRunner) and runner.redis is None:
            await self._send_lite_telegram_notice(payload)

    async def _send_lite_telegram_notice(self, payload: dict[str, Any]) -> None:
        settings = get_settings()
        user_id = payload.get("user_id")
        if not settings.telegram_bot_token or not isinstance(user_id, int):
            return
        allowed_ids = {
            int(value.strip())
            for value in settings.telegram_allowed_user_ids.split(",")
            if value.strip().isdigit()
        }
        if user_id not in allowed_ids:
            return

        event_type = payload.get("type")
        title = str(payload.get("title") or payload.get("epic_title") or "Epic")[:180]
        project = str(payload.get("project_code") or "")[:64]
        if event_type == "EPIC_PLAN_READY":
            message = (
                "<b>Epic plan ready for approval</b>\n"
                f"Project: <code>{escape(project)}</code>\n"
                f"Epic: <code>{escape(title)}</code>\n"
                f"Subtasks: <code>{escape(str(payload.get('subtask_count', 0)))}</code>\n"
                f"Epic ID: <code>{escape(str(payload.get('epic_id', '')))}</code>"
            )
        elif event_type == "EPIC_SUBTASK_APPROVAL":
            reasons = "; ".join(
                str(reason)[:120] for reason in (payload.get("risk_reasons") or [])[:3]
            )[:300]
            message = (
                "<b>Epic subtask needs risk approval</b>\n"
                f"Project: <code>{escape(project)}</code>\n"
                f"Epic: <code>{escape(title)}</code>\n"
                f"Subtask: <code>{escape(str(payload.get('title', ''))[:160])}</code>\n"
                f"Risk: <b>{escape(str(payload.get('risk_level', 'high')).upper())}</b>\n"
                f"{escape(reasons)}\n"
                f"Epic ID: <code>{escape(str(payload.get('epic_id', '')))}</code>"
            )
        elif event_type == "EPIC_PAUSED":
            message = (
                "<b>Epic paused after subtask failure</b>\n"
                f"Project: <code>{escape(project)}</code>\n"
                f"Epic: <code>{escape(title)}</code>\n"
                f"Subtask: <code>{escape(str(payload.get('subtask_title', ''))[:160])}</code>\n"
                f"Reason: <code>{escape(str(payload.get('reason', 'Unknown error'))[:240])}</code>\n"
                f"Epic ID: <code>{escape(str(payload.get('epic_id', '')))}</code>"
            )
        elif event_type in {"EPIC_COMPLETED", "EPIC_CANCELLED"}:
            label = "Epic completed" if event_type == "EPIC_COMPLETED" else "Epic cancelled"
            message = (
                f"<b>{label}</b>\nProject: <code>{escape(project)}</code>\n"
                f"Epic: <code>{escape(title)}</code>"
            )
        else:
            return

        token = settings.telegram_bot_token
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        try:
            async with httpx.AsyncClient(
                timeout=5.0, transport=self.telegram_transport
            ) as client:
                response = await client.post(
                    url,
                    json={
                        "chat_id": user_id,
                        "text": message,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                )
            if response.status_code >= 400:
                logger.warning(
                    "epic_telegram_notification_failed",
                    event_type=event_type,
                    status_code=response.status_code,
                )
        except httpx.HTTPError:
            logger.warning(
                "epic_telegram_notification_failed",
                event_type=event_type,
                reason="Telegram Bot API request failed.",
            )

    async def _project_for_epic(self, db: AsyncSession, epic: Epic) -> Project:
        project = await db.get(Project, epic.project_id)
        if project is None:
            raise ValueError(
                f"Project {epic.project_id} for epic {epic.id} no longer exists."
            )
        return project

    async def split_epic(
        self, db: AsyncSession, epic_id: uuid.UUID
    ) -> list[EpicSubtask]:
        epic = await db.get(Epic, epic_id)
        if epic is None:
            raise ValueError("Epic not found.")
        if epic.status != EpicStatus.DRAFT.value:
            raise ValueError("Only a DRAFT epic can be split.")
        existing = await db.scalar(
            select(EpicSubtask.id).where(EpicSubtask.epic_id == epic.id).limit(1)
        )
        if existing is not None:
            raise ValueError("Epic already has a plan.")

        project = await self._project_for_epic(db, epic)
        project_dir = ensure_project_workspace(project.code)
        source_dir = (project_dir / "source").resolve()
        workspace_root = get_settings().workspace_root.resolve()
        if source_dir == workspace_root or not source_dir.is_relative_to(
            workspace_root
        ):
            raise ValueError("Invalid project workspace path.")
        repo_context = await asyncio.to_thread(
            self.repo_context_builder, source_dir, epic.raw_prompt
        )
        model_alias = await self.settings_service.model_for_role(db, "ba")
        response = await self.gateway.chat_completion(
            db,
            project_id=project.id,
            task_id=None,
            execution_id=None,
            model_alias=model_alias or "ba-qwen",
            fallback_alias=None,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "You are a senior technical planner. Return only valid JSON with a "
                        "'subtasks' array of 3-7 ordered, independently verifiable tasks. "
                        "Each item must contain seq_order (integer), title, prompt, "
                        "depends_on (array of seq_order integers), risk_level "
                        "(low/medium/high), and risk_reasons (array of strings). "
                        "Prefer dependencies on earlier items and conservative risk ratings."
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        f"Epic title: {epic.title}\n\nEpic request:\n{epic.raw_prompt[:12000]}"
                        f"\n\nCompact repository context:\n{repo_context[:7000]}"
                    ),
                },
            ],
            temperature=0.1,
            max_tokens=1600,
            role="ba",
        )
        plan = validate_epic_plan(response.get("content", ""))
        for item in plan:
            subtask = EpicSubtask(
                epic_id=epic.id,
                seq_order=item["seq_order"],
                title=item["title"],
                prompt=item["prompt"],
                depends_on_json=item["depends_on"],
                risk_level=item["risk_level"],
                risk_reasons_json=item["risk_reasons"],
                requires_approval=(
                    item["risk_level"] != "low" or epic.autonomy_mode == "C"
                ),
                status=EpicSubtaskStatus.PENDING.value,
            )
            db.add(subtask)
        epic.status = EpicStatus.WAITING_PLAN_APPROVAL.value
        await db.commit()
        subtasks = list(
            (
                await db.scalars(
                    select(EpicSubtask)
                    .where(EpicSubtask.epic_id == epic.id)
                    .order_by(EpicSubtask.seq_order)
                )
            ).all()
        )
        await self._publish(
            {
                "type": "EPIC_PLAN_READY",
                "user_id": project.created_by,
                "project_code": project.code,
                "epic_id": str(epic.id),
                "title": epic.title,
                "subtask_count": len(subtasks),
            }
        )
        return subtasks

    async def dispatch_next_ready_subtasks(
        self, db: AsyncSession, epic_id: uuid.UUID
    ) -> dict[str, Any]:
        loop_id = id(asyncio.get_running_loop())
        lock_key = (loop_id, epic_id)
        lock = self._dispatch_locks.setdefault(lock_key, asyncio.Lock())
        terminal_status = False
        try:
            async with lock:
                result = await self._dispatch_next_ready_subtasks_locked(db, epic_id)
                terminal_status = result["status"] in {
                    EpicStatus.COMPLETED.value,
                    EpicStatus.CANCELLED.value,
                }
            return result
        finally:
            if terminal_status and self._dispatch_locks.get(lock_key) is lock:
                self._dispatch_locks.pop(lock_key, None)

    async def _dispatch_next_ready_subtasks_locked(
        self, db: AsyncSession, epic_id: uuid.UUID
    ) -> dict[str, Any]:
        epic = await db.get(Epic, epic_id)
        if epic is None:
            raise ValueError("Epic not found.")
        if epic.status != EpicStatus.RUNNING.value:
            return {"status": epic.status, "dispatched": False}

        subtasks = list(
            (
                await db.scalars(
                    select(EpicSubtask)
                    .where(EpicSubtask.epic_id == epic.id)
                    .order_by(EpicSubtask.seq_order)
                )
            ).all()
        )
        if any(item.status == EpicSubtaskStatus.FAILED.value for item in subtasks):
            epic.status = EpicStatus.PAUSED.value
            await db.commit()
            return {"status": epic.status, "dispatched": False}
        if any(
            item.status
            in {
                EpicSubtaskStatus.QUEUED.value,
                EpicSubtaskStatus.RUNNING.value,
                EpicSubtaskStatus.WAITING_APPROVAL.value,
            }
            for item in subtasks
        ):
            return {"status": epic.status, "dispatched": False}
        if subtasks and all(
            item.status
            in {EpicSubtaskStatus.COMPLETED.value, EpicSubtaskStatus.SKIPPED.value}
            for item in subtasks
        ):
            epic.status = EpicStatus.COMPLETED.value
            project = await self._project_for_epic(db, epic)
            await db.commit()
            await self._publish(
                {
                    "type": "EPIC_COMPLETED",
                    "user_id": project.created_by,
                    "project_code": project.code,
                    "epic_id": str(epic.id),
                    "title": epic.title,
                }
            )
            return {"status": epic.status, "dispatched": False}

        completed_orders = {
            item.seq_order
            for item in subtasks
            if item.status == EpicSubtaskStatus.COMPLETED.value
        }
        ready = next(
            (
                item
                for item in subtasks
                if item.status == EpicSubtaskStatus.PENDING.value
                and set(item.depends_on_json or []).issubset(completed_orders)
            ),
            None,
        )
        if ready is None:
            return {"status": epic.status, "dispatched": False}

        project = await self._project_for_epic(db, epic)
        if ready.requires_approval:
            ready.status = EpicSubtaskStatus.WAITING_APPROVAL.value
            await db.commit()
            await self._publish(
                {
                    "type": "EPIC_SUBTASK_APPROVAL",
                    "user_id": project.created_by,
                    "project_code": project.code,
                    "epic_id": str(epic.id),
                    "epic_title": epic.title,
                    "subtask_id": str(ready.id),
                    "seq_order": ready.seq_order,
                    "title": ready.title,
                    "risk_level": ready.risk_level,
                    "risk_reasons": ready.risk_reasons_json or [],
                }
            )
            return {
                "status": epic.status,
                "dispatched": False,
                "waiting_approval": str(ready.id),
            }

        task = Task(
            project_id=epic.project_id,
            epic_id=epic.id,
            epic_seq_order=ready.seq_order,
            max_tokens_override=epic.max_tokens_per_subtask,
            title=ready.title,
            description=ready.prompt,
            status=TaskStatus.QUEUED.value,
            autonomy_mode_override=epic.autonomy_mode,
            max_retries=3,
        )
        db.add(task)
        await db.flush()
        ready.task_id = task.id
        ready.status = EpicSubtaskStatus.QUEUED.value
        await db.commit()

        runner = self.workflow_runner
        if runner is None:
            from app.services.workflow_runner import WorkflowRunner

            runner = WorkflowRunner.get()
        try:
            runner.schedule_start(
                task.id,
                project.created_by,
                project_id=str(project.id),
            )
        except Exception as exc:
            logger.exception("epic_subtask_schedule_failed", epic_id=str(epic.id))
            task.status = TaskStatus.FAILED.value
            task.failure_reason = f"Could not schedule epic subtask: {exc}"[:2000]
            ready.status = EpicSubtaskStatus.FAILED.value
            epic.status = EpicStatus.PAUSED.value
            await db.commit()
            await self._publish(
                {
                    "type": "EPIC_PAUSED",
                    "user_id": project.created_by,
                    "project_code": project.code,
                    "epic_id": str(epic.id),
                    "title": epic.title,
                    "subtask_title": ready.title,
                    "reason": "Could not schedule the subtask.",
                }
            )
            return {"status": epic.status, "dispatched": False}
        return {
            "status": epic.status,
            "dispatched": True,
            "task_id": str(task.id),
            "subtask_id": str(ready.id),
        }

    async def approve_plan(
        self, db: AsyncSession, epic_id: uuid.UUID
    ) -> dict[str, Any]:
        epic = await db.get(Epic, epic_id)
        if epic is None:
            raise ValueError("Epic not found.")
        if epic.status != EpicStatus.WAITING_PLAN_APPROVAL.value:
            raise ValueError("Epic is not waiting for plan approval.")
        epic.status = EpicStatus.RUNNING.value
        await db.commit()
        await self._publish(
            {
                "type": "EPIC_STARTED",
                "epic_id": str(epic.id),
                "title": epic.title,
            }
        )
        return await self.dispatch_next_ready_subtasks(db, epic.id)

    async def approve_subtask(
        self, db: AsyncSession, epic_id: uuid.UUID, subtask_id: uuid.UUID
    ) -> dict[str, Any]:
        subtask = await self._get_subtask(db, epic_id, subtask_id)
        epic = await db.get(Epic, epic_id)
        if epic is None:
            raise ValueError("Epic not found.")
        if epic.status != EpicStatus.RUNNING.value:
            raise ValueError("Epic must be RUNNING before a subtask can be approved.")
        if subtask.status != EpicSubtaskStatus.WAITING_APPROVAL.value:
            raise ValueError("Subtask is not waiting for approval.")
        subtask.requires_approval = False
        subtask.status = EpicSubtaskStatus.PENDING.value
        await db.commit()
        return await self.dispatch_next_ready_subtasks(db, epic.id)

    async def retry_subtask(
        self, db: AsyncSession, epic_id: uuid.UUID, subtask_id: uuid.UUID
    ) -> dict[str, Any]:
        subtask = await self._get_subtask(db, epic_id, subtask_id)
        epic = await db.get(Epic, epic_id)
        if epic is None:
            raise ValueError("Epic not found.")
        if (
            epic.status != EpicStatus.PAUSED.value
            or subtask.status != EpicSubtaskStatus.FAILED.value
        ):
            raise ValueError("Only a failed subtask of a PAUSED epic can be retried.")
        subtask.status = EpicSubtaskStatus.PENDING.value
        subtask.task_id = None
        subtask.requires_approval = (
            subtask.risk_level != "low" or epic.autonomy_mode == "C"
        )
        epic.status = EpicStatus.RUNNING.value
        await db.commit()
        return await self.dispatch_next_ready_subtasks(db, epic.id)

    async def skip_subtask(
        self, db: AsyncSession, epic_id: uuid.UUID, subtask_id: uuid.UUID
    ) -> dict[str, Any]:
        subtask = await self._get_subtask(db, epic_id, subtask_id)
        epic = await db.get(Epic, epic_id)
        if epic is None:
            raise ValueError("Epic not found.")
        if (
            epic.status != EpicStatus.PAUSED.value
            or subtask.status != EpicSubtaskStatus.FAILED.value
        ):
            raise ValueError("Only a failed subtask of a PAUSED epic can be skipped.")
        skipped_orders = {subtask.seq_order}
        subtask.status = EpicSubtaskStatus.SKIPPED.value
        changed = True
        subtasks = list(
            (
                await db.scalars(
                    select(EpicSubtask).where(EpicSubtask.epic_id == epic.id)
                )
            ).all()
        )
        while changed:
            changed = False
            for candidate in subtasks:
                if candidate.status == EpicSubtaskStatus.PENDING.value and set(
                    candidate.depends_on_json or []
                ).intersection(skipped_orders):
                    candidate.status = EpicSubtaskStatus.SKIPPED.value
                    skipped_orders.add(candidate.seq_order)
                    changed = True
        epic.status = EpicStatus.RUNNING.value
        await db.commit()
        return await self.dispatch_next_ready_subtasks(db, epic.id)

    async def pause_epic(self, db: AsyncSession, epic_id: uuid.UUID) -> Epic:
        epic = await db.get(Epic, epic_id)
        if epic is None:
            raise ValueError("Epic not found.")
        if epic.status != EpicStatus.RUNNING.value:
            raise ValueError("Only a RUNNING epic can be paused.")
        epic.status = EpicStatus.PAUSED.value
        await db.commit()
        return epic

    async def resume_epic(self, db: AsyncSession, epic_id: uuid.UUID) -> dict[str, Any]:
        epic = await db.get(Epic, epic_id)
        if epic is None:
            raise ValueError("Epic not found.")
        if epic.status != EpicStatus.PAUSED.value:
            raise ValueError("Only a PAUSED epic can be resumed.")
        failed = await db.scalar(
            select(EpicSubtask.id).where(
                EpicSubtask.epic_id == epic.id,
                EpicSubtask.status == EpicSubtaskStatus.FAILED.value,
            )
        )
        if failed is not None:
            raise ValueError(
                "Retry or skip the failed subtask before resuming the epic."
            )
        epic.status = EpicStatus.RUNNING.value
        await db.commit()
        return await self.dispatch_next_ready_subtasks(db, epic.id)

    async def cancel_epic(self, db: AsyncSession, epic_id: uuid.UUID) -> Epic:
        loop_id = id(asyncio.get_running_loop())
        lock_key = (loop_id, epic_id)
        lock = self._dispatch_locks.setdefault(lock_key, asyncio.Lock())
        epic = None
        try:
            async with lock:
                epic = await db.get(Epic, epic_id)
                if epic is None:
                    raise ValueError("Epic not found.")
                if epic.status in {
                    EpicStatus.COMPLETED.value,
                    EpicStatus.CANCELLED.value,
                }:
                    raise ValueError(f"Epic cannot be cancelled from {epic.status}.")
                subtasks = await db.scalars(
                    select(EpicSubtask).where(
                        EpicSubtask.epic_id == epic.id,
                        EpicSubtask.status.in_(
                            [
                                EpicSubtaskStatus.PENDING.value,
                                EpicSubtaskStatus.WAITING_APPROVAL.value,
                            ]
                        ),
                    )
                )
                for subtask in subtasks:
                    subtask.status = EpicSubtaskStatus.SKIPPED.value
                epic.status = EpicStatus.CANCELLED.value
                await db.commit()
                project = await self._project_for_epic(db, epic)
                await self._publish(
                    {
                        "type": "EPIC_CANCELLED",
                        "user_id": project.created_by,
                        "project_code": project.code,
                        "epic_id": str(epic.id),
                        "title": epic.title,
                    }
                )
            return epic
        finally:
            if (
                epic is not None
                and epic.status == EpicStatus.CANCELLED.value
                and self._dispatch_locks.get(lock_key) is lock
            ):
                self._dispatch_locks.pop(lock_key, None)

    async def on_task_finished(self, db: AsyncSession, task_id: uuid.UUID) -> None:
        task = await db.get(Task, task_id)
        if (
            task is None
            or task.epic_id is None
            or task.status
            not in {
                TaskStatus.COMPLETED.value,
                TaskStatus.PLAN_COMPLETED.value,
                TaskStatus.FAILED.value,
                TaskStatus.CANCELLED.value,
            }
        ):
            return
        epic = await db.get(Epic, task.epic_id)
        subtask = await db.scalar(
            select(EpicSubtask).where(
                EpicSubtask.epic_id == task.epic_id,
                EpicSubtask.task_id == task.id,
            )
        )
        if epic is None or subtask is None:
            return

        qa_failure = (task.qa_status or "").upper() in {
            "FAIL",
            "FAILED",
            "UNVERIFIED",
            "ERROR",
        }
        successful = (
            task.status
            in {
                TaskStatus.COMPLETED.value,
                TaskStatus.PLAN_COMPLETED.value,
            }
            and not qa_failure
        )
        if successful:
            subtask.status = EpicSubtaskStatus.COMPLETED.value
        else:
            subtask.status = EpicSubtaskStatus.FAILED.value
            if epic.status == EpicStatus.RUNNING.value:
                epic.status = EpicStatus.PAUSED.value
        await db.commit()

        if not successful and epic.status == EpicStatus.PAUSED.value:
            project = await self._project_for_epic(db, epic)
            await self._publish(
                {
                    "type": "EPIC_PAUSED",
                    "user_id": project.created_by,
                    "project_code": project.code,
                    "epic_id": str(epic.id),
                    "title": epic.title,
                    "subtask_title": subtask.title,
                    "reason": task.failure_reason or task.qa_status or task.status,
                }
            )
        elif epic.status == EpicStatus.RUNNING.value:
            await self.dispatch_next_ready_subtasks(db, epic.id)

    async def _get_subtask(
        self, db: AsyncSession, epic_id: uuid.UUID, subtask_id: uuid.UUID
    ) -> EpicSubtask:
        subtask = await db.scalar(
            select(EpicSubtask).where(
                EpicSubtask.id == subtask_id,
                EpicSubtask.epic_id == epic_id,
            )
        )
        if subtask is None:
            raise ValueError("Epic subtask not found.")
        return subtask

    async def handle_finished_task(self, task_id: uuid.UUID) -> None:
        async with AsyncSessionLocal() as db:
            await self.on_task_finished(db, task_id)

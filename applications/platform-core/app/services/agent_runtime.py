import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import PermissionTier
from app.models.tables import AgentDefinition, AgentExecution
from app.services.capability_service import CapabilityService
from app.services.event_bus import get_event_bus
from app.services.llm_gateway import LLMGatewayClient
from app.services.mcp_client import MCPClient
from app.services.settings_service import SettingsService
from app.services.usage_service import is_sqlite_session, run_sqlite_write

TIER_RANK: dict[str, int] = {
    PermissionTier.READ_WORKSPACE.value: 1,
    PermissionTier.WRITE_WORKSPACE.value: 2,
    PermissionTier.RUN_SANDBOX_CMD.value: 3,
    PermissionTier.GIT_LOCAL_OP.value: 4,
    PermissionTier.GIT_COMMIT.value: 5,
    PermissionTier.GIT_PUSH.value: 6,
    PermissionTier.DEPLOY_OP.value: 7,
}


class PermissionDeniedError(PermissionError):
    """Raised when an Agent attempts an action above its configured PermissionTier."""


def check_permission(agent_def: AgentDefinition, required_tier: PermissionTier) -> None:
    agent_rank = TIER_RANK.get(agent_def.permission_tier, 0)
    required_rank = TIER_RANK[required_tier.value]
    if agent_rank < required_rank:
        raise PermissionDeniedError(
            f"Agent {agent_def.code} ({agent_def.permission_tier}) lacks {required_tier.value}"
        )


class AgentRuntime:
    """Executes lightweight AsyncIO agent turns and records execution telemetry."""

    def __init__(
        self,
        gateway: LLMGatewayClient | None = None,
        event_publisher: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self.gateway = gateway or LLMGatewayClient()
        self.event_publisher = event_publisher or get_event_bus().publish
        self.capabilities = CapabilityService()
        self.settings_service = SettingsService()

    async def publish_event(self, payload: dict[str, Any]) -> None:
        await self.event_publisher(
            {"timestamp": datetime.now(UTC).isoformat(), **payload}
        )

    async def require_permission(
        self,
        db: AsyncSession,
        *,
        agent_code: str,
        required_tier: PermissionTier,
    ) -> AgentDefinition:
        agent_def = await db.scalar(
            select(AgentDefinition).where(
                AgentDefinition.code == agent_code,
                AgentDefinition.is_active.is_(True),
            )
        )
        if not agent_def:
            raise ValueError(f"Active agent definition not found: {agent_code}")
        check_permission(agent_def, required_tier)
        return agent_def

    async def run_agent(
        self,
        db: AsyncSession,
        *,
        agent_code: str,
        project_id: uuid.UUID,
        task_id: uuid.UUID,
        workflow_run_id: uuid.UUID,
        prompt: str,
        instance_label: str | None = None,
        model_override: str | None = None,
        max_tokens: int | None = None,
        commit_execution_before_call: bool = False,
    ) -> dict:
        agent_def = await self.require_permission(
            db,
            agent_code=agent_code,
            required_tier=PermissionTier.READ_WORKSPACE,
        )
        role = (
            "ba" if agent_code.startswith("ba_")
            else "dev" if agent_code.startswith("dev_")
            else "qa" if agent_code.startswith(("test_", "qa_"))
            else None
        )
        system_prompt = agent_def.system_prompt
        if role:
            skill_context = await self.capabilities.resolve_skill_context(
                db,
                project_id=str(project_id),
                role=role,
                task_context=prompt,
            )
            if skill_context:
                system_prompt = f"{system_prompt}\n\n[Applicable role skills]\n{skill_context}"

        dynamic_model = await self.settings_service.model_for_role(db, role) if role else None
        chosen_model = model_override or dynamic_model or agent_def.default_model_alias
        dynamic_fallback = (
            await self.settings_service.fallback_model_for_role(db, role) if role else None
        )
        fallback_model = dynamic_fallback or agent_def.fallback_model_alias
        execution_id = uuid.uuid4()
        independent_sqlite_writes = (
            commit_execution_before_call and is_sqlite_session(db)
        )
        execution = None
        if independent_sqlite_writes:
            async def create_execution(write_db: AsyncSession) -> None:
                write_db.add(
                    AgentExecution(
                        id=execution_id,
                        task_id=task_id,
                        agent_def_id=agent_def.id,
                        workflow_run_id=workflow_run_id,
                        instance_label=instance_label or f"{agent_code}#1",
                        model_used=chosen_model,
                        status="RUNNING",
                        input_summary=prompt[:500],
                    )
                )

            await run_sqlite_write(db, create_execution)
        else:
            execution = AgentExecution(
                id=execution_id,
                task_id=task_id,
                agent_def_id=agent_def.id,
                workflow_run_id=workflow_run_id,
                instance_label=instance_label or f"{agent_code}#1",
                model_used=chosen_model,
                status="RUNNING",
                input_summary=prompt[:500],
            )
            db.add(execution)
            await db.flush()
        if commit_execution_before_call and not independent_sqlite_writes:
            await db.commit()
        await self.publish_event(
            {
                "type": "EXECUTION_LOG",
                "task_id": str(task_id),
                "execution_id": str(execution_id),
                "agent_code": agent_code,
                "instance_label": instance_label or f"{agent_code}#1",
                "model_used": chosen_model,
                "status": "RUNNING",
                "message": f"{agent_code} started.",
            }
        )

        try:
            result = await self.gateway.chat_completion(
                db,
                project_id=project_id,
                task_id=task_id,
                execution_id=execution_id,
                model_alias=chosen_model,
                fallback_alias=fallback_model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt},
                ],
                max_tokens=max_tokens,
                role=role or "dev",
                independent_usage_write=independent_sqlite_writes,
            )
            finished_at = datetime.now(UTC)
            if independent_sqlite_writes:
                async def complete_execution(write_db: AsyncSession) -> None:
                    row = await write_db.get(AgentExecution, execution_id)
                    if row is None:
                        raise RuntimeError("Agent execution disappeared before completion.")
                    row.model_used = result["model_used"]
                    row.status = "COMPLETED"
                    row.output_summary = result["content"][:1000]
                    row.finished_at = finished_at

                await run_sqlite_write(db, complete_execution)
            else:
                execution.model_used = result["model_used"]
                execution.status = "COMPLETED"
                execution.output_summary = result["content"][:1000]
                execution.finished_at = finished_at
                await db.flush()
            if commit_execution_before_call and not independent_sqlite_writes:
                await db.commit()
            await self.publish_event(
                {
                    "type": "EXECUTION_LOG",
                    "task_id": str(task_id),
                    "execution_id": str(execution_id),
                    "agent_code": agent_code,
                    "instance_label": instance_label or f"{agent_code}#1",
                    "model_used": result["model_used"],
                    "status": "COMPLETED",
                    "message": result["content"][:240],
                    "prompt_tokens": int(result.get("prompt_tokens", 0)),
                    "completion_tokens": int(result.get("completion_tokens", 0)),
                    "cost_usd": float(result.get("cost_usd", 0)),
                    "latency_ms": int(result.get("latency_ms", 0)),
                }
            )
            return {
                "execution_id": str(execution_id),
                "agent_code": agent_code,
                "model_used": result["model_used"],
                "content": result["content"],
                "cost_usd": result["cost_usd"],
            }
        except Exception as exc:
            finished_at = datetime.now(UTC)
            if independent_sqlite_writes:
                error_message = str(exc)[:500]

                async def fail_execution(write_db: AsyncSession) -> None:
                    row = await write_db.get(AgentExecution, execution_id)
                    if row is None:
                        raise RuntimeError("Agent execution disappeared before failure.")
                    row.status = "FAILED"
                    row.output_summary = error_message
                    row.finished_at = finished_at

                await run_sqlite_write(db, fail_execution)
            else:
                execution.status = "FAILED"
                execution.output_summary = str(exc)[:500]
                execution.finished_at = finished_at
                await db.flush()
            if commit_execution_before_call and not independent_sqlite_writes:
                await db.commit()
            await self.publish_event(
                {
                    "type": "EXECUTION_LOG",
                    "task_id": str(task_id),
                    "execution_id": str(execution_id),
                    "agent_code": agent_code,
                    "instance_label": instance_label or f"{agent_code}#1",
                    "model_used": chosen_model,
                    "status": "FAILED",
                    "error_code": type(exc).__name__,
                    "message": f"Agent execution failed ({type(exc).__name__}).",
                }
            )
            raise

    async def call_mcp_tool(
        self,
        db: AsyncSession,
        *,
        project_id: uuid.UUID,
        role: str,
        slug: str,
        tool_name: str,
        arguments: dict[str, Any],
        autonomy_mode: str,
    ) -> dict:
        capabilities = await self.capabilities.list_effective(
            db,
            project_id=str(project_id),
            role=role,
        )
        selected = next(
            (
                capability
                for capability, enabled, roles in capabilities
                if capability.slug == slug and enabled and role in roles and capability.kind == "mcp"
            ),
            None,
        )
        if selected is None:
            raise PermissionDeniedError(
                f"MCP capability {slug} is not enabled for project role {role}."
            )
        async with MCPClient(
            selected.config_json,
            trust_level=selected.trust_level,
            environment=await self.settings_service.mcp_environment(
                db,
                slug=selected.slug,
                env_keys=(selected.config_json or {}).get("env_keys", []),
            ),
        ) as client:
            await client.list_tools()
            return await client.call_tool(
                tool_name,
                arguments,
                autonomy_mode=autonomy_mode,
            )

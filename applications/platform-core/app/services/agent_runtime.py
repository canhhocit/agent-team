import uuid
from datetime import datetime, timezone
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import PermissionTier
from app.models.tables import AgentDefinition, AgentExecution
from app.services.llm_gateway import LLMGatewayClient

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

    def __init__(self, gateway: LLMGatewayClient | None = None) -> None:
        self.gateway = gateway or LLMGatewayClient()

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
    ) -> dict:
        agent_def = await self.require_permission(
            db,
            agent_code=agent_code,
            required_tier=PermissionTier.READ_WORKSPACE,
        )

        chosen_model = model_override or agent_def.default_model_alias
        execution = AgentExecution(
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

        try:
            result = await self.gateway.chat_completion(
                db,
                project_id=project_id,
                task_id=task_id,
                execution_id=execution.id,
                model_alias=chosen_model,
                fallback_alias=agent_def.fallback_model_alias,
                messages=[
                    {"role": "system", "content": agent_def.system_prompt},
                    {"role": "user", "content": prompt},
                ],
            )
            execution.model_used = result["model_used"]
            execution.status = "COMPLETED"
            execution.output_summary = result["content"][:1000]
            execution.finished_at = datetime.now(timezone.utc)
            await db.flush()
            return {
                "execution_id": str(execution.id),
                "agent_code": agent_code,
                "model_used": result["model_used"],
                "content": result["content"],
                "cost_usd": result["cost_usd"],
            }
        except Exception as exc:
            execution.status = "FAILED"
            execution.output_summary = str(exc)[:500]
            execution.finished_at = datetime.now(timezone.utc)
            await db.flush()
            raise

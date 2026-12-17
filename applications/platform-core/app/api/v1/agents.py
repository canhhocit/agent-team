from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.models.tables import AgentDefinition
from app.services.agent_registry import ensure_default_agents
from app.services.audit import record_audit_log

router = APIRouter(prefix="/agents", tags=["agents"])


class AgentModelUpdate(BaseModel):
    default_model_alias: str
    fallback_model_alias: str | None = None
    actor_id: str = "system"


class AgentConfigUpdate(BaseModel):
    default_model_alias: str | None = None
    fallback_model_alias: str | None = None
    system_prompt: str | None = None
    is_active: bool | None = None
    actor_id: str = "web-owner"


@router.get("")
async def list_agents(db: AsyncSession = Depends(get_db)) -> list[dict]:
    agents = await ensure_default_agents(db)
    return [
        {
            "code": a.code,
            "team": a.team,
            "role_name": a.role_name,
            "permission_tier": a.permission_tier,
            "default_model_alias": a.default_model_alias,
            "fallback_model_alias": a.fallback_model_alias,
            "system_prompt": a.system_prompt,
            "allowed_tools": a.allowed_tools,
            "is_active": a.is_active,
        }
        for a in agents
    ]


@router.patch("/{code}")
async def update_agent_config(
    code: str,
    payload: AgentConfigUpdate,
    db: AsyncSession = Depends(get_db),
) -> dict:
    await ensure_default_agents(db)
    agent = await db.scalar(select(AgentDefinition).where(AgentDefinition.code == code))
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    changes: dict = {}
    if payload.default_model_alias is not None:
        changes["default_model_alias"] = [agent.default_model_alias, payload.default_model_alias]
        agent.default_model_alias = payload.default_model_alias
    if payload.fallback_model_alias is not None:
        changes["fallback_model_alias"] = [agent.fallback_model_alias, payload.fallback_model_alias]
        agent.fallback_model_alias = payload.fallback_model_alias
    if payload.system_prompt is not None:
        changes["system_prompt_updated"] = True
        agent.system_prompt = payload.system_prompt
    if payload.is_active is not None:
        changes["is_active"] = [agent.is_active, payload.is_active]
        agent.is_active = payload.is_active

    await record_audit_log(
        db,
        actor_type="USER",
        actor_id=payload.actor_id,
        action="AGENT_CONFIG_UPDATED",
        target_resource=f"agent:{agent.code}",
        details=changes,
    )
    await db.commit()
    return {
        "code": agent.code,
        "team": agent.team,
        "role_name": agent.role_name,
        "permission_tier": agent.permission_tier,
        "default_model_alias": agent.default_model_alias,
        "fallback_model_alias": agent.fallback_model_alias,
        "system_prompt": agent.system_prompt,
        "allowed_tools": agent.allowed_tools,
        "is_active": agent.is_active,
    }


@router.patch("/{code}/model")
async def update_agent_model(
    code: str,
    payload: AgentModelUpdate,
    db: AsyncSession = Depends(get_db),
) -> dict:
    await ensure_default_agents(db)
    agent = await db.scalar(select(AgentDefinition).where(AgentDefinition.code == code))
    if not agent:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    old_model = agent.default_model_alias
    agent.default_model_alias = payload.default_model_alias
    if payload.fallback_model_alias is not None:
        agent.fallback_model_alias = payload.fallback_model_alias

    await record_audit_log(
        db,
        actor_type="USER",
        actor_id=payload.actor_id,
        action="AGENT_MODEL_CHANGED",
        target_resource=f"agent:{agent.code}",
        details={"old_model": old_model, "new_model": agent.default_model_alias},
    )
    await db.commit()
    return {
        "code": agent.code,
        "default_model_alias": agent.default_model_alias,
        "fallback_model_alias": agent.fallback_model_alias,
    }

import asyncio
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.db.session import get_db
from app.models.tables import Capability, Project, ProjectCapabilityOverride
from app.schemas.capability import (
    CapabilityConfirmRequest,
    CapabilityPatchRequest,
    CapabilityPreviewRequest,
    ProjectCapabilityOverrideRequest,
)
from app.services.browser_qa_runner import _browser_installed
from app.services.capability_service import CapabilityInstallError, CapabilityService
from app.services.mcp_client import MCPClient, MCPError
from app.services.settings_service import SettingsService, is_loopback_host

router = APIRouter(prefix="/capabilities", tags=["capabilities"])
project_router = APIRouter(prefix="/projects", tags=["project-capabilities"])
capability_service = CapabilityService()
settings_service = SettingsService()


def _serialize(
    capability: Capability,
    *,
    enabled: bool | None = None,
    roles: list[str] | None = None,
    roles_override: list[str] | None = None,
) -> dict:
    config = dict(capability.config_json or {})
    if "args" in config:
        config["args"] = ["[configured]" for _ in config["args"]]
    return {
        "id": str(capability.id),
        "slug": capability.slug,
        "name": capability.name,
        "kind": capability.kind,
        "source_url": capability.source_url,
        "description": capability.description,
        "config": config,
        "default_roles": capability.default_roles_json,
        "global_enabled": capability.global_enabled,
        "trust_level": capability.trust_level,
        "installed_at": capability.installed_at.isoformat() if capability.installed_at else None,
        "enabled": capability.global_enabled if enabled is None else enabled,
        "roles": capability.default_roles_json if roles is None else roles,
        "roles_override": roles_override,
    }


@router.get("")
async def list_capabilities(
    project_id: uuid.UUID | None = None,
    role: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    try:
        capabilities = await capability_service.list_effective(
            db,
            project_id=str(project_id) if project_id else None,
            role=role,
        )
    except CapabilityInstallError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    overrides: dict[uuid.UUID, list[str] | None] = {}
    if project_id:
        rows = await db.scalars(
            select(ProjectCapabilityOverride).where(
                ProjectCapabilityOverride.project_id == project_id
            )
        )
        overrides = {row.capability_id: row.roles_json for row in rows}
    return [
        _serialize(
            capability,
            enabled=enabled,
            roles=roles,
            roles_override=overrides.get(capability.id),
        )
        for capability, enabled, roles in capabilities
    ]


@router.get("/catalog")
async def get_capability_catalog(db: AsyncSession = Depends(get_db)) -> list[dict]:
    installed = set(
        (await db.scalars(select(Capability.slug))).all()
    )
    try:
        return capability_service.catalog(installed)
    except CapabilityInstallError as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc


@router.post("/catalog/{slug}/preview")
async def preview_catalog_capability(slug: str) -> dict:
    try:
        return await capability_service.preview_catalog(slug)
    except CapabilityInstallError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/{capability_id}/test")
async def test_capability_connection(
    capability_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    host = request.client.host if request.client else None
    if not is_loopback_host(host):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="MCP connection tests are available only from the local machine.",
        )
    capability = await db.get(Capability, capability_id)
    if capability is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Capability not found.")
    if capability.kind != "mcp":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only MCP capabilities can be tested.")
    config = capability.config_json or {}
    env_keys = config.get("env_keys", [])
    environment = await settings_service.mcp_environment(
        db,
        slug=capability.slug,
        env_keys=env_keys if isinstance(env_keys, list) else [],
    )
    missing = [
        key for key in env_keys
        if isinstance(key, str) and not environment.get(key)
    ]
    if missing:
        return {
            "ok": False,
            "status": "ERROR",
            "reason": "Missing required environment values.",
            "missing_env_keys": missing,
        }
    settings = get_settings()
    requires_browser = config.get("requires_browser") is True
    if requires_browser and not _browser_installed(settings.browser_qa_browser_channel):
        return {
            "ok": False,
            "status": "UNVERIFIED",
            "reason": f"Browser {settings.browser_qa_browser_channel} is not installed or was not detected.",
            "missing_env_keys": [],
        }

    client = MCPClient(
        config,
        trust_level=capability.trust_level,
        environment=environment,
        timeout_seconds=10,
    )
    started = time.perf_counter()
    try:
        await client.__aenter__()
        tools = await client.list_tools()
        return {
            "ok": True,
            "status": "OK",
            "tools": [tool["name"] for tool in tools if isinstance(tool.get("name"), str)],
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    except asyncio.CancelledError:
        raise
    except Exception:
        return {
            "ok": False,
            "status": "ERROR",
            "reason": "MCP connection failed or timed out. Check the server configuration and required credentials.",
            "latency_ms": int((time.perf_counter() - started) * 1000),
        }
    finally:
        await client.close()


@router.post("/preview-install")
async def preview_capability_install(payload: CapabilityPreviewRequest) -> dict:
    try:
        return await capability_service.preview_install(payload.source_url)
    except CapabilityInstallError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/confirm-install", status_code=status.HTTP_201_CREATED)
async def confirm_capability_install(
    payload: CapabilityConfirmRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    try:
        capability = await capability_service.confirm_install(
            db,
            preview_token=payload.preview_token,
            roles=payload.roles,
            global_enabled=payload.global_enabled,
            project_id=str(payload.project_id) if payload.project_id else None,
        )
    except CapabilityInstallError as exc:
        code = status.HTTP_409_CONFLICT if "already exists" in str(exc) else status.HTTP_400_BAD_REQUEST
        raise HTTPException(status_code=code, detail=str(exc)) from exc
    return _serialize(capability)


@router.patch("/{capability_id}")
async def patch_capability(
    capability_id: uuid.UUID,
    payload: CapabilityPatchRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    capability = await db.get(Capability, capability_id)
    if capability is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Capability not found.")
    if payload.global_enabled is not None:
        capability.global_enabled = payload.global_enabled
    if payload.default_roles is not None:
        capability.default_roles_json = CapabilityService._validate_roles(payload.default_roles)
    if payload.trust_level is not None:
        capability.trust_level = payload.trust_level
    await db.commit()
    await db.refresh(capability)
    return _serialize(capability)


@router.delete("/{capability_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_capability(
    capability_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> None:
    capability = await db.get(Capability, capability_id)
    if capability is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Capability not found.")
    try:
        await capability_service.delete(db, capability)
    except CapabilityInstallError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@project_router.put("/{project_id}/capabilities/{capability_id}")
async def set_project_capability_override(
    project_id: uuid.UUID,
    capability_id: uuid.UUID,
    payload: ProjectCapabilityOverrideRequest,
    db: AsyncSession = Depends(get_db),
) -> dict:
    project = await db.get(Project, project_id)
    capability = await db.get(Capability, capability_id)
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found.")
    if capability is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Capability not found.")
    override = await db.scalar(
        select(ProjectCapabilityOverride).where(
            ProjectCapabilityOverride.project_id == project_id,
            ProjectCapabilityOverride.capability_id == capability_id,
        )
    )
    roles = (
        CapabilityService._validate_roles(payload.roles)
        if payload.roles is not None
        else None
    )
    if override is None:
        override = ProjectCapabilityOverride(
            project_id=project_id,
            capability_id=capability_id,
            enabled=payload.enabled,
            roles_json=roles,
        )
        db.add(override)
    else:
        override.enabled = payload.enabled
        override.roles_json = roles
    await db.commit()
    return {
        "project_id": str(project_id),
        "capability_id": str(capability_id),
        "enabled": override.enabled,
        "roles": override.roles_json,
    }

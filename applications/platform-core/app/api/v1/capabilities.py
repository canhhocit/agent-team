import uuid

from app.db.session import get_db
from app.models.tables import Capability, Project, ProjectCapabilityOverride
from app.schemas.capability import (
    CapabilityConfirmRequest,
    CapabilityPatchRequest,
    CapabilityPreviewRequest,
    ProjectCapabilityOverrideRequest,
)
from app.services.capability_service import CapabilityInstallError, CapabilityService
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/capabilities", tags=["capabilities"])
project_router = APIRouter(prefix="/projects", tags=["project-capabilities"])
capability_service = CapabilityService()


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

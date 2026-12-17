from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db
from app.models.enums import ProjectStatus
from app.models.tables import Project
from app.schemas.platform import ProjectCreate, ProjectModeUpdate, ProjectOut
from app.services.audit import record_audit_log
from app.services.workspace import ensure_project_workspace

router = APIRouter(prefix="/projects", tags=["projects"])


@router.post("", response_model=ProjectOut, status_code=status.HTTP_201_CREATED)
async def create_project(payload: ProjectCreate, db: AsyncSession = Depends(get_db)) -> Project:
    existing = await db.scalar(select(Project).where(Project.code == payload.code))
    if existing:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Project code already exists")

    ws_path = ensure_project_workspace(payload.code)
    project = Project(
        code=payload.code,
        name=payload.name,
        description=payload.description,
        autonomy_mode=payload.autonomy_mode.value,
        status=ProjectStatus.ACTIVE.value,
        workspace_path=str(ws_path),
        git_repo_url=payload.git_repo_url,
        budget_enforcement_enabled=payload.budget_enforcement_enabled,
        budget_limit_usd=payload.budget_limit_usd,
        created_by=payload.created_by,
    )
    db.add(project)
    await db.flush()

    await record_audit_log(
        db,
        actor_type="USER",
        actor_id=str(payload.created_by or "system"),
        project_id=project.id,
        action="PROJECT_CREATED",
        target_resource=f"project:{project.code}",
        details={"autonomy_mode": project.autonomy_mode},
    )
    await db.commit()
    await db.refresh(project)
    return project


@router.get("", response_model=list[ProjectOut])
async def list_projects(
    include_archived: bool = False,
    db: AsyncSession = Depends(get_db),
) -> list[Project]:
    stmt = select(Project).order_by(Project.created_at.desc())
    if not include_archived:
        stmt = stmt.where(Project.status != ProjectStatus.ARCHIVED.value)
    result = await db.scalars(stmt)
    return list(result.all())


@router.get("/{code}", response_model=ProjectOut)
async def get_project(code: str, db: AsyncSession = Depends(get_db)) -> Project:
    project = await db.scalar(select(Project).where(Project.code == code))
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")
    return project


@router.patch("/{code}/mode", response_model=ProjectOut)
async def update_project_mode(
    code: str,
    payload: ProjectModeUpdate,
    db: AsyncSession = Depends(get_db),
) -> Project:
    project = await db.scalar(select(Project).where(Project.code == code))
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    old_mode = project.autonomy_mode
    project.autonomy_mode = payload.autonomy_mode.value
    await record_audit_log(
        db,
        actor_type="USER",
        actor_id=payload.actor_id,
        project_id=project.id,
        action="PROJECT_MODE_CHANGED",
        target_resource=f"project:{project.code}",
        details={"old_mode": old_mode, "new_mode": project.autonomy_mode},
    )
    await db.commit()
    await db.refresh(project)
    return project


@router.post("/{code}/archive", response_model=ProjectOut)
async def archive_project(code: str, actor_id: str = "system", db: AsyncSession = Depends(get_db)) -> Project:
    project = await db.scalar(select(Project).where(Project.code == code))
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found")

    project.status = ProjectStatus.ARCHIVED.value
    await record_audit_log(
        db,
        actor_type="USER",
        actor_id=actor_id,
        project_id=project.id,
        action="PROJECT_ARCHIVED",
        target_resource=f"project:{project.code}",
    )
    await db.commit()
    await db.refresh(project)
    return project

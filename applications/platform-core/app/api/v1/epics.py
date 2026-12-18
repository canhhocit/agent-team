import uuid
from typing import Annotated, Literal

from app.db.session import get_db
from app.models.enums import EpicStatus
from app.models.tables import Epic, EpicSubtask, Project
from app.services.epic_service import (
    EpicPlanValidationError,
    EpicService,
    validate_epic_plan,
)
from app.services.llm_gateway import LLMGatewayError
from app.services.repo_context import RepoContextError
from app.services.settings_service import is_loopback_host
from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/epics", tags=["epics"])
epic_service = EpicService()


class EpicCreate(BaseModel):
    project_id: uuid.UUID
    title: str = Field(min_length=2, max_length=255)
    raw_prompt: str = Field(min_length=2, max_length=20000)
    autonomy_mode: Literal["A", "B", "C"] | None = None
    max_tokens_per_subtask: StrictInt | None = Field(default=None, ge=1, le=10_000_000)
    auto_split: bool = True


class EpicSubtaskPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    prompt: str | None = Field(default=None, min_length=1, max_length=12000)
    depends_on: list[StrictInt] | None = None


def _require_loopback(request: Request) -> None:
    host = request.client.host if request.client else None
    if not is_loopback_host(host):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Epic endpoints are available only from the local machine.",
        )


def _subtask_payload(subtask: EpicSubtask) -> dict:
    return {
        "id": str(subtask.id),
        "seq_order": subtask.seq_order,
        "title": subtask.title,
        "prompt": subtask.prompt,
        "depends_on": subtask.depends_on_json or [],
        "risk_level": subtask.risk_level,
        "risk_reasons": subtask.risk_reasons_json or [],
        "requires_approval": subtask.requires_approval,
        "task_id": str(subtask.task_id) if subtask.task_id else None,
        "status": subtask.status,
    }


def _epic_payload(epic: Epic, subtasks: list[EpicSubtask]) -> dict:
    return {
        "id": str(epic.id),
        "project_id": str(epic.project_id),
        "title": epic.title,
        "raw_prompt": epic.raw_prompt,
        "status": epic.status,
        "autonomy_mode": epic.autonomy_mode,
        "max_tokens_per_subtask": epic.max_tokens_per_subtask,
        "created_at": epic.created_at.isoformat() if epic.created_at else None,
        "updated_at": epic.updated_at.isoformat() if epic.updated_at else None,
        "subtasks": [_subtask_payload(item) for item in subtasks],
    }


async def _load_epic(db: AsyncSession, epic_id: uuid.UUID) -> dict:
    epic = await db.get(Epic, epic_id)
    if epic is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Epic not found."
        )
    subtasks = list(
        (
            await db.scalars(
                select(EpicSubtask)
                .where(EpicSubtask.epic_id == epic.id)
                .order_by(EpicSubtask.seq_order)
            )
        ).all()
    )
    return _epic_payload(epic, subtasks)


def _raise_service_error(exc: ValueError) -> None:
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_epic(
    payload: EpicCreate,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    project = await db.get(Project, payload.project_id)
    if project is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Project not found."
        )
    if not payload.title.strip() or not payload.raw_prompt.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Epic title and request must not be blank.",
        )
    epic = Epic(
        project_id=project.id,
        title=payload.title.strip(),
        raw_prompt=payload.raw_prompt.strip(),
        autonomy_mode=payload.autonomy_mode or project.autonomy_mode,
        max_tokens_per_subtask=payload.max_tokens_per_subtask,
        status=EpicStatus.DRAFT.value,
    )
    db.add(epic)
    await db.flush()
    try:
        if payload.auto_split:
            await epic_service.split_epic(db, epic.id)
        else:
            await db.commit()
    except (
        EpicPlanValidationError,
        LLMGatewayError,
        RepoContextError,
        ValueError,
    ) as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not split epic plan: {exc}",
        ) from exc
    return await _load_epic(db, epic.id)


@router.get("")
async def list_epics(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    project_id: uuid.UUID | None = None,
) -> list[dict]:
    _require_loopback(request)
    stmt = select(Epic).order_by(Epic.created_at.desc())
    if project_id is not None:
        stmt = stmt.where(Epic.project_id == project_id)
    epics = list((await db.scalars(stmt)).all())
    result = []
    for epic in epics:
        subtasks = list(
            (
                await db.scalars(
                    select(EpicSubtask)
                    .where(EpicSubtask.epic_id == epic.id)
                    .order_by(EpicSubtask.seq_order)
                )
            ).all()
        )
        result.append(_epic_payload(epic, subtasks))
    return result


@router.get("/{epic_id}")
async def get_epic(
    epic_id: uuid.UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    return await _load_epic(db, epic_id)


@router.post("/{epic_id}/split")
async def split_epic(
    epic_id: uuid.UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    try:
        await epic_service.split_epic(db, epic_id)
    except ValueError as exc:
        if isinstance(exc, EpicPlanValidationError):
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)
            ) from exc
        _raise_service_error(exc)
    except (LLMGatewayError, RepoContextError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not split epic plan: {exc}",
        ) from exc
    return await _load_epic(db, epic_id)


@router.patch("/{epic_id}/subtasks/{subtask_id}")
async def update_epic_subtask(
    epic_id: uuid.UUID,
    subtask_id: uuid.UUID,
    payload: EpicSubtaskPatch,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    epic = await db.get(Epic, epic_id)
    if epic is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Epic not found."
        )
    if epic.status != EpicStatus.WAITING_PLAN_APPROVAL.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Subtasks can only be edited while the plan awaits approval.",
        )
    try:
        subtask = await epic_service._get_subtask(db, epic_id, subtask_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    updates = payload.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="No fields to update.",
        )
    if any(value is None for value in updates.values()):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Updated fields cannot be null.",
        )
    if "title" in updates:
        subtask.title = updates["title"].strip()
    if "prompt" in updates:
        subtask.prompt = updates["prompt"].strip()
    if "depends_on" in updates:
        subtask.depends_on_json = updates["depends_on"]

    all_subtasks = list(
        (
            await db.scalars(
                select(EpicSubtask)
                .where(EpicSubtask.epic_id == epic.id)
                .order_by(EpicSubtask.seq_order)
            )
        ).all()
    )
    try:
        validated = validate_epic_plan(
            [
                {
                    "seq_order": item.seq_order,
                    "title": item.title,
                    "prompt": item.prompt,
                    "depends_on": item.depends_on_json or [],
                    "risk_level": item.risk_level,
                    "risk_reasons": item.risk_reasons_json or [],
                }
                for item in all_subtasks
            ]
        )
    except EpicPlanValidationError as exc:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    for item, normalized in zip(all_subtasks, validated, strict=True):
        item.risk_level = normalized["risk_level"]
        item.risk_reasons_json = normalized["risk_reasons"]
        item.requires_approval = item.risk_level != "low" or epic.autonomy_mode == "C"
    await db.commit()
    return await _load_epic(db, epic_id)


@router.post("/{epic_id}/approve-plan")
async def approve_epic_plan(
    epic_id: uuid.UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    try:
        await epic_service.approve_plan(db, epic_id)
    except ValueError as exc:
        _raise_service_error(exc)
    return await _load_epic(db, epic_id)


@router.post("/{epic_id}/subtasks/{subtask_id}/approve")
async def approve_epic_subtask(
    epic_id: uuid.UUID,
    subtask_id: uuid.UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    try:
        await epic_service.approve_subtask(db, epic_id, subtask_id)
    except ValueError as exc:
        _raise_service_error(exc)
    return await _load_epic(db, epic_id)


@router.post("/{epic_id}/subtasks/{subtask_id}/retry")
async def retry_epic_subtask(
    epic_id: uuid.UUID,
    subtask_id: uuid.UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    try:
        await epic_service.retry_subtask(db, epic_id, subtask_id)
    except ValueError as exc:
        _raise_service_error(exc)
    return await _load_epic(db, epic_id)


@router.post("/{epic_id}/subtasks/{subtask_id}/skip")
async def skip_epic_subtask(
    epic_id: uuid.UUID,
    subtask_id: uuid.UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    try:
        await epic_service.skip_subtask(db, epic_id, subtask_id)
    except ValueError as exc:
        _raise_service_error(exc)
    return await _load_epic(db, epic_id)


@router.post("/{epic_id}/pause")
async def pause_epic(
    epic_id: uuid.UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    try:
        await epic_service.pause_epic(db, epic_id)
    except ValueError as exc:
        _raise_service_error(exc)
    return await _load_epic(db, epic_id)


@router.post("/{epic_id}/resume")
async def resume_epic(
    epic_id: uuid.UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    try:
        await epic_service.resume_epic(db, epic_id)
    except ValueError as exc:
        _raise_service_error(exc)
    return await _load_epic(db, epic_id)


@router.post("/{epic_id}/cancel")
async def cancel_epic(
    epic_id: uuid.UUID,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    _require_loopback(request)
    try:
        await epic_service.cancel_epic(db, epic_id)
    except ValueError as exc:
        _raise_service_error(exc)
    return await _load_epic(db, epic_id)

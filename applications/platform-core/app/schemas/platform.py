import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.models.enums import AutonomyMode


class ProjectCreate(BaseModel):
    code: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str = Field(..., min_length=2, max_length=200)
    description: str | None = None
    autonomy_mode: AutonomyMode = AutonomyMode.MODE_A
    git_repo_url: str | None = None
    budget_enforcement_enabled: bool = False
    budget_limit_usd: Decimal = Field(default=Decimal("20.00"), ge=0)
    created_by: int | None = None


class ProjectModeUpdate(BaseModel):
    autonomy_mode: AutonomyMode
    actor_id: str = "system"


class ProjectGitRepositoryUpdate(BaseModel):
    git_repo_url: str | None = Field(default=None, max_length=512)
    actor_id: str = "system"


class ProjectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    description: str | None
    autonomy_mode: str
    status: str
    workspace_path: str
    git_repo_url: str | None
    budget_enforcement_enabled: bool
    budget_limit_usd: Decimal
    created_by: int | None
    created_at: datetime


class TaskCreate(BaseModel):
    project_code: str
    title: str = Field(..., min_length=2, max_length=255)
    description: str = Field(..., min_length=2)
    autonomy_mode_override: AutonomyMode | None = None
    assigned_team: str | None = None
    max_retries: int = Field(default=3, ge=0, le=5)
    plan_only: bool = False
    actor_id: str = "system"


class TaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    project_id: uuid.UUID
    epic_id: uuid.UUID | None = None
    epic_seq_order: int | None = None
    max_tokens_override: int | None = None
    parent_task_id: uuid.UUID | None
    title: str
    description: str
    status: str
    failure_reason: str | None = None
    plan_only: bool = False
    base_commit_sha: str | None = None
    api_contract_json: dict | None = None
    qa_profiles_json: dict | None = None
    git_delivery_json: dict | None = None
    autonomy_mode_override: str | None
    assigned_team: str | None
    retry_count: int
    max_retries: int
    created_at: datetime

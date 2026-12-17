import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

CapabilityRole = Literal["ba", "dev", "qa"]
CapabilityTrust = Literal["read_only", "write_requires_approval"]


class CapabilityPreviewRequest(BaseModel):
    source_url: str = Field(min_length=8, max_length=2048)


class CapabilityConfirmRequest(BaseModel):
    preview_token: str = Field(min_length=16, max_length=128)
    roles: list[CapabilityRole] = Field(min_length=1)
    global_enabled: bool = False
    project_id: uuid.UUID | None = None


class CapabilityPatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    global_enabled: bool | None = None
    default_roles: list[CapabilityRole] | None = None
    trust_level: CapabilityTrust | None = None


class ProjectCapabilityOverrideRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    roles: list[CapabilityRole] | None = None

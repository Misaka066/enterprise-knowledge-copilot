import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator


class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class WorkspaceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=120)

    @field_validator("name")
    @classmethod
    def strip_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("workspace name must not be blank")
        return value


class WorkspaceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    name: str
    owner_id: uuid.UUID
    workspace_type: Literal["personal", "team", "legacy"]
    created_at: datetime
    current_user_role: Literal[
        "owner", "admin", "member", "viewer", "platform_admin"
    ] = "member"


class WorkspaceMemberUpsert(BaseModel):
    # owner/admin 无权限枚举平台用户，按邮箱添加成员；user_id 与 email 二选一。
    user_id: uuid.UUID | None = None
    email: EmailStr | None = None
    role: Literal["owner", "admin", "member", "viewer"] = "member"

    @model_validator(mode="after")
    def _require_exactly_one_target(self) -> "WorkspaceMemberUpsert":
        if (self.user_id is None) == (self.email is None):
            raise ValueError("user_id 与 email 必须提供且只能提供一个。")
        return self


class WorkspaceOwnershipTransfer(BaseModel):
    user_id: uuid.UUID


class WorkspaceMemberOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    user_id: uuid.UUID
    email: str
    display_name: str
    role: Literal["owner", "admin", "member", "viewer"]


class WorkspaceAiPolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    daily_budget: float | None = Field(default=None, ge=0)
    soft_threshold_percent: int | None = Field(default=None, ge=1, le=100)
    hard_threshold_percent: int | None = Field(default=None, ge=101, le=300)
    primary_provider: str | None = None
    primary_model: str | None = None
    fallback_provider: str | None = None
    fallback_model: str | None = None
    primary_connection_id: uuid.UUID | None = None
    fallback_connection_id: uuid.UUID | None = None
    max_prompt_tokens: int | None = Field(default=None, ge=1024, le=32000)
    max_output_tokens: int | None = Field(default=None, ge=256, le=16384)


class WorkspaceAiPolicyOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    workspace_id: uuid.UUID
    daily_budget: float
    soft_threshold_percent: int
    hard_threshold_percent: int
    primary_provider: str
    primary_model: str
    fallback_provider: str
    fallback_model: str
    primary_connection_id: uuid.UUID | None
    fallback_connection_id: uuid.UUID | None
    max_prompt_tokens: int
    max_output_tokens: int
    override_until: datetime | None
    override_reason: str | None


class BudgetOverrideRequest(BaseModel):
    reason: str = Field(min_length=3, max_length=500)

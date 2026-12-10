import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.settings import RedactionAllowlistIn


class KnowledgeBaseCreate(BaseModel):
    workspace_id: uuid.UUID | None = None
    name: str
    description: str = ""
    embedding_model: str = ""


class KnowledgeBaseUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    status: str | None = None
    # auto: indexed versions serve users immediately; review: an owner must
    # accept each indexed version before it replaces the current one.
    publish_policy: Literal["auto", "review"] | None = None
    # Owner only; applies to versions parsed afterwards (Q-01).
    redaction_allowlist: RedactionAllowlistIn | None = None


class KnowledgeBaseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    description: str
    embedding_model: str
    status: str
    publish_policy: Literal["auto", "review"] = "auto"
    created_at: datetime
    updated_at: datetime
    workspace_name: str
    document_count: int
    current_user_permission: Literal["read", "write", "owner"]
    enabled_tools: list[Literal["retrieval_debug", "evaluation", "graph"]]
    can_manage_members: bool
    # Visible to owners and admins; other members get an empty object.
    redaction_allowlist: dict[str, list[str]] = Field(default_factory=dict)


class PermissionGrant(BaseModel):
    user_id: uuid.UUID
    level: Literal["read", "write", "owner"] = "read"
    # None means "preserve the existing capability" when updating a grant.
    # New grants default to false and must opt in explicitly.
    can_consume_ai: bool | None = None


class PermissionOut(BaseModel):
    user_id: uuid.UUID
    email: str
    display_name: str
    role: str
    level: Literal["read", "write", "owner"]
    can_consume_ai: bool


class ReparseAllOut(BaseModel):
    queued: int
    skipped: int
    job_ids: list[uuid.UUID]

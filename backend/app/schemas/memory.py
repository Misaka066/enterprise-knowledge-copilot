import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class MemoryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    scope: Literal["global_private", "workspace_shared"]
    workspace_id: uuid.UUID | None
    memory_type: str
    memory_key: str
    value: str
    confidence: float
    status: str
    source_message_id: uuid.UUID | None
    source_agent_run_id: uuid.UUID | None
    expires_at: datetime | None
    created_at: datetime

    metadata: dict = Field(default_factory=dict, validation_alias="metadata_json")

    @field_validator("metadata", mode="before")
    @classmethod
    def public_metadata(cls, value):
        return {
            key: item
            for key, item in (value or {}).items()
            if key in {
                "version",
                "entity_kind",
                "entity",
                "attribute",
                "confirmed",
                "scope_kind",
                "condition_label",
                "condition_specificity",
                "excluded_conditions",
                "evidence_quote",
                "effective_from",
                "stale_warning",
            }
        }

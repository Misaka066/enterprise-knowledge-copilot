import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class AssistantTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: str = Field(min_length=1, max_length=4000)
    handling: Literal["auto", "answer", "task"] = "auto"
    conversation_id: uuid.UUID | None = None
    knowledge_base_ids: list[uuid.UUID] | None = None
    task_knowledge_base_id: uuid.UUID | None = None
    # The ticket the user named when answering a "which ticket?" clarification
    # (U-01). It names the object only; the action still comes from ``input``.
    resolved_ticket_key: str | None = Field(
        default=None,
        max_length=40,
        pattern=r"^(?:[A-Z][A-Z0-9]{1,15}-\d{1,12}|IT-[A-F0-9]{8})$",
    )

    @field_validator("resolved_ticket_key", mode="before")
    @classmethod
    def normalise_ticket_key(cls, value):
        if isinstance(value, str):
            value = value.strip().upper()
            return value or None
        return value

    @field_validator("input")
    @classmethod
    def strip_input(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("input must not be blank")
        return value


class AssistantConfigOut(BaseModel):
    assistant_entry_mode: Literal["auto", "explicit"]

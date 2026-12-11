import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


AgentRunStatus = Literal[
    "pending",
    "planning",
    "running",
    "awaiting_approval",
    "completed",
    "denied",
    "failed",
    "cancelled",
]


class AgentRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=4000)


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "rejected"]


class AgentStepOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    sequence: int
    tool_name: str
    status: str
    arguments: dict[str, Any]
    result: dict[str, Any]
    error: str | None
    duration_ms: int | None = None


class ApprovalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    agent_step_id: uuid.UUID
    requester_id: uuid.UUID
    approver_id: uuid.UUID | None
    self_approval: bool
    expires_at: datetime | None
    status: str
    decided_by: uuid.UUID | None
    decided_at: datetime | None
    created_at: datetime


class AgentRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    knowledge_base_id: uuid.UUID
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    source_conversation_id: uuid.UUID | None = None
    execution_mode: Literal["normal", "simulated"] = "normal"
    simulated: bool = False
    routing_mode: str = "explicit"
    routing_reason: str = "legacy_explicit_task"
    input: str
    status: AgentRunStatus
    trace_id: str
    result: dict[str, Any]
    error: str | None
    model_cost: float = 0
    created_at: datetime
    updated_at: datetime
    total_duration_ms: int | None = None
    steps: list[AgentStepOut] = Field(default_factory=list)
    approvals: list[ApprovalOut] = Field(default_factory=list)


class AgentRunSummaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    knowledge_base_id: uuid.UUID
    workspace_id: uuid.UUID
    source_conversation_id: uuid.UUID | None = None
    execution_mode: Literal["normal", "simulated"] = "normal"
    simulated: bool = False
    routing_mode: str = "explicit"
    routing_reason: str = "legacy_explicit_task"
    input: str
    status: AgentRunStatus
    trace_id: str
    result: dict[str, Any]
    error: str | None
    pending_approval: bool
    pending_approval_id: uuid.UUID | None = None
    pending_approval_tool: str | None = None
    pending_approval_expires_at: datetime | None = None
    model_cost: float = 0
    created_at: datetime
    updated_at: datetime


class ExternalWriteOperationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    agent_run_id: uuid.UUID
    agent_step_id: uuid.UUID
    approval_id: uuid.UUID
    provider: str
    operation: str
    status: str
    request_hash: str
    idempotency_key: str
    external_id: str | None
    result: dict[str, Any]
    reconciliation_note: str | None
    reconciled_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ExternalWriteReconcileOut(BaseModel):
    operation: ExternalWriteOperationOut
    reconciliation_state: str
    replacement_approval_id: uuid.UUID | None = None

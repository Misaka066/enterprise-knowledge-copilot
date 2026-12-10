"""IT 服务台 Agent Run、步骤和人工审批的持久化状态。"""
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDMixin


class AgentRun(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "agent_runs"

    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    source_conversation_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("conversations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    demo_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # normal | simulated. Demo runs never create a ServiceTicket or call an
    # external provider, even after an approval has been granted.
    execution_mode: Mapped[str] = mapped_column(String(16), default="normal", nullable=False)
    routing_mode: Mapped[str] = mapped_column(String(16), default="explicit")
    routing_reason: Mapped[str] = mapped_column(String(128), default="legacy_explicit_task")
    input: Mapped[str] = mapped_column(Text)
    # pending|planning|running|awaiting_approval|completed|denied|failed|cancelled
    status: Mapped[str] = mapped_column(default="pending", index=True)
    trace_id: Mapped[str] = mapped_column(String(64), index=True)
    result: Mapped[dict] = mapped_column(JSONB, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    steps: Mapped[list["AgentStep"]] = relationship(
        back_populates="run", cascade="all, delete-orphan", order_by="AgentStep.sequence"
    )
    approvals: Mapped[list["Approval"]] = relationship(
        back_populates="run", cascade="all, delete-orphan", order_by="Approval.created_at"
    )


class AgentStep(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "agent_steps"
    __table_args__ = (UniqueConstraint("agent_run_id", "sequence"),)

    agent_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True
    )
    sequence: Mapped[int] = mapped_column(Integer)
    tool_name: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(default="planned", index=True)
    # 加密后的短期执行载荷；不由 API schema 或审计日志返回。
    execution_payload: Mapped[str | None] = mapped_column(Text, nullable=True)
    arguments: Mapped[dict] = mapped_column(JSONB, default=dict)
    result: Mapped[dict] = mapped_column(JSONB, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    run: Mapped[AgentRun] = relationship(back_populates="steps")
    approvals: Mapped[list["Approval"]] = relationship(
        back_populates="step", order_by="Approval.created_at"
    )
    external_write_operations: Mapped[list["ExternalWriteOperation"]] = relationship(
        back_populates="step", cascade="all, delete-orphan", order_by="ExternalWriteOperation.created_at"
    )


class Approval(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "approvals"
    __table_args__ = (UniqueConstraint("idempotency_key"),)

    agent_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True
    )
    agent_step_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agent_steps.id", ondelete="CASCADE"),
        unique=True,
        index=True,
    )
    requester_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # 治理指派的复核者（真复核）。与 decided_by 的区别：decided_by 记实际决策人，
    # approver_id 记「谁有权审批」。单人 KB 场景下为 requester_id 并置
    # self_approval=True（逃生口，审计日志显式标注）；orphan KB 保持 NULL，只有
    # 平台 admin 可作治理兜底，不能把 NULL 回落成 requester 自审。
    approver_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    # 审批 TTL：过期后由后台清理任务转 expired，防止 pending 无限期滞留。
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    # 单人 KB 豁免标志：无其他复核者时发起人可自审批准写操作。
    self_approval: Mapped[bool] = mapped_column(default=False, nullable=False)
    status: Mapped[str] = mapped_column(default="pending", index=True)
    idempotency_key: Mapped[str] = mapped_column(String(64))
    decided_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    run: Mapped[AgentRun] = relationship(back_populates="approvals")
    step: Mapped[AgentStep] = relationship(back_populates="approvals")


class ExternalWriteOperation(UUIDMixin, TimestampMixin, Base):
    """Durable reconciliation record for a single external write attempt.

    The encrypted execution payload remains owned by ``AgentStep``. This ledger
    stores only a canonical request hash, idempotency key, sanitized outcome and
    external identifier, so it is safe to expose through a restricted admin API.
    """

    __tablename__ = "external_write_operations"

    agent_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True
    )
    agent_step_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agent_steps.id", ondelete="CASCADE"), index=True
    )
    approval_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("approvals.id", ondelete="CASCADE"), unique=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(32))
    operation: Mapped[str] = mapped_column(String(64))
    # prepared | inflight | succeeded | indeterminate | reconciled
    status: Mapped[str] = mapped_column(String(24), default="prepared", index=True)
    request_hash: Mapped[str] = mapped_column(String(64), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    external_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    result: Mapped[dict] = mapped_column(JSONB, default=dict)
    reconciliation_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    step: Mapped[AgentStep] = relationship(back_populates="external_write_operations")

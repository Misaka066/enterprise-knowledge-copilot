"""本地可测的 IT 服务台工单；也作为外部工单 Adapter 的统一投影。"""
import uuid

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class ServiceTicket(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "service_tickets"
    __table_args__ = (
        UniqueConstraint("knowledge_base_id", "ticket_key"),
        UniqueConstraint("idempotency_key"),
    )

    knowledge_base_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("knowledge_bases.id", ondelete="CASCADE"), index=True
    )
    requester_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    ticket_key: Mapped[str] = mapped_column(String(64), index=True)
    summary: Mapped[str] = mapped_column(String(160))
    description: Mapped[str] = mapped_column(Text)
    priority: Mapped[str] = mapped_column(String(16), default="normal")
    status: Mapped[str] = mapped_column(String(32), default="open")
    idempotency_key: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str] = mapped_column(String(32), default="local")
    provider_payload: Mapped[dict] = mapped_column(JSONB, default=dict)

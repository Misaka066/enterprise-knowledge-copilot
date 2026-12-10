import uuid

from sqlalchemy import ForeignKey, String, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class KnowledgeBase(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "knowledge_bases"

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id"), nullable=False
    )
    # Optional stable identity for system-provisioned knowledge bases. Normal
    # user-created KBs keep using their UUID as the public API identity.
    slug: Mapped[str | None] = mapped_column(String(96), unique=True, nullable=True, index=True)
    name: Mapped[str]
    description: Mapped[str] = mapped_column(default="")
    embedding_model: Mapped[str] = mapped_column(default="")
    status: Mapped[str] = mapped_column(default="active")  # active | archived
    # auto: an indexed version is promoted immediately.
    # review: an indexed version waits for an owner to accept it (publish_status).
    publish_policy: Mapped[str] = mapped_column(String(16), default="auto")
    # Corporate contact details kept verbatim by redaction (Q-01); merged with
    # the platform default. Takes effect for versions parsed afterwards.
    redaction_allowlist: Mapped[dict] = mapped_column(
        JSONB, default=dict, server_default=text("'{}'::jsonb"), nullable=False
    )

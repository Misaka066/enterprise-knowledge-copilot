import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class ProviderConnection(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "provider_connections"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('openai_compatible','ark_multimodal','ollama','cohere','local_bge','dev')",
            name="ck_provider_connections_kind",
        ),
        CheckConstraint(
            "credential_source IN ('none','database','environment')",
            name="ck_provider_connections_credential_source",
        ),
        CheckConstraint(
            "status IN ('untested','ready','auth_failed','unreachable','incompatible','timeout')",
            name="ck_provider_connections_status",
        ),
    )

    name: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    base_url: Mapped[str] = mapped_column(String(500), default="")
    capabilities: Mapped[list[str]] = mapped_column(JSONB, default=list)
    credential_ciphertext: Mapped[str | None] = mapped_column(Text, nullable=True)
    api_key_hint: Mapped[str | None] = mapped_column(String(8), nullable=True)
    credential_source: Mapped[str] = mapped_column(String(16), default="none")
    environment_key_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="untested", index=True)
    last_tested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_test_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    available_models: Mapped[list[str]] = mapped_column(JSONB, default=list)
    discovered_models: Mapped[list[str]] = mapped_column(JSONB, default=list)
    verified_models: Mapped[list[str]] = mapped_column(JSONB, default=list)
    model_discovery_status: Mapped[str] = mapped_column(String(32), default="untested")
    model_discovery_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    models_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    catalog_provider_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    configuration_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_read_only: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Numeric, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class User(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(unique=True, index=True)
    hashed_password: Mapped[str]
    display_name: Mapped[str] = mapped_column(default="")
    role: Mapped[str] = mapped_column(default="user")  # admin | user
    is_active: Mapped[bool] = mapped_column(default=True)
    # Demo is an account property, not a role. Its short-lived session id is
    # carried by the JWT and checked at each temporary-data boundary.
    is_evaluation_fixture: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # NULL inherits DEFAULT_USER_DAILY_BUDGET. Zero explicitly pauses calls.
    daily_budget_override: Mapped[float | None] = mapped_column(
        Numeric(20, 10), nullable=True
    )
    # 密码重置时自增；JWT 携带签发时的值，不一致即视为已撤销。
    token_version: Mapped[int] = mapped_column(default=0)


class UserPreference(UUIDMixin, TimestampMixin, Base):
    """Per-user preferences, scoped to a demo sid when one is present."""

    __tablename__ = "user_preferences"
    __table_args__ = (UniqueConstraint("user_id", "session_id", "key"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # Empty string represents normal persistent user preferences. A demo sid
    # makes the preference expire with the same temporary session.
    session_id: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    key: Mapped[str] = mapped_column(String(96), nullable=False)
    value: Mapped[dict] = mapped_column(JSONB, default=dict)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

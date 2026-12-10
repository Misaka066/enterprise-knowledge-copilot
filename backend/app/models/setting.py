from sqlalchemy import CheckConstraint, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDMixin


class AppSetting(UUIDMixin, TimestampMixin, Base):
    __tablename__ = "app_settings"
    __table_args__ = (
        UniqueConstraint("key", name="uq_app_settings_key"),
        CheckConstraint(
            "NOT (value ?| ARRAY['llm_api_key', 'embedding_api_key', 'rerank_api_key'])",
            name="ck_app_settings_no_secret_keys",
        ),
    )

    key: Mapped[str] = mapped_column(index=True)
    value: Mapped[dict] = mapped_column(JSONB, default=dict)

"""专用验收工作区的持久总预算；费用沿用ModelCostEntry，不另建账本。"""
import uuid
from decimal import Decimal
from sqlalchemy import CheckConstraint, ForeignKey, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base


class WorkspaceAcceptanceBudget(Base):
    __tablename__ = 'workspace_acceptance_budgets'
    __table_args__ = (CheckConstraint(
        "(purpose = 'quality' AND cap_usd > 0 AND cap_usd <= 5) OR "
        "(purpose = 'performance' AND cap_usd > 0 AND cap_usd <= 10)", name='ck_acceptance_cap'),)
    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey('workspaces.id', ondelete='RESTRICT'), primary_key=True)
    cap_usd: Mapped[Decimal] = mapped_column(Numeric(20, 10), nullable=False)
    purpose: Mapped[str] = mapped_column(String(16), nullable=False, default='quality', server_default='quality')

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import require_admin
from app.models.audit import AuditLog
from app.models.user import User
from app.schemas.audit import AuditLogOut

router = APIRouter()


@router.get("/audit-logs", response_model=list[AuditLogOut])
async def list_audit_logs(
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[AuditLog]:
    rows = await db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(200))
    return list(rows)

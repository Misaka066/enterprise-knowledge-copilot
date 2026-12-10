"""Online answer-quality samples (Q-12): platform-admin read only.

Samples hold redacted snapshots from every workspace, so only a platform
admin lists them; low scores reach workspace handlers as feedback cases.
"""

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import require_admin
from app.models.quality_sample import QualitySample
from app.models.user import User
from app.schemas.quality_sample import QualitySampleOut

router = APIRouter(prefix="/admin/quality-samples")


@router.get("", response_model=list[QualitySampleOut])
async def list_quality_samples(
    sample_date: date | None = Query(default=None),
    low_score: bool | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    _: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(QualitySample)
    if sample_date is not None:
        stmt = stmt.where(QualitySample.sample_date == sample_date)
    if low_score is not None:
        stmt = stmt.where(QualitySample.low_score.is_(low_score))
    rows = await db.scalars(stmt.order_by(QualitySample.created_at.desc()).limit(limit))
    return list(rows)

"""授权范围内的数据治理与不可变知识快照。"""
import uuid
from datetime import date, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import accessible_kb_ids, get_current_user, require_kb_permission
from app.models.evaluation_platform import KnowledgeSnapshot
from app.models.user import User
from app.services import data_platform_service as service

router = APIRouter(prefix="/data", tags=["data-platform"])


async def platform_user(user: User = Depends(get_current_user)) -> User:
    if user.is_demo:
        raise HTTPException(403, "demo_capability_denied")
    return user


class SnapshotCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    knowledge_base_id: uuid.UUID
    name: str = Field(default="", max_length=200)
    business_date: date | None = None


class SnapshotOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    knowledge_base_id: uuid.UUID
    name: str
    business_date: date
    manifest: dict
    content_hash: str
    status: str
    unavailable_reason: str | None = None
    created_at: datetime


@router.get("/overview")
async def overview(
    workspace_id: uuid.UUID | None = None,
    knowledge_base_id: uuid.UUID | None = None,
    user: User = Depends(platform_user),
    db: AsyncSession = Depends(get_db),
):
    scope = service.scoped_kbs(await accessible_kb_ids(user, db), workspace_id, knowledge_base_id)
    can_snapshot = False
    if knowledge_base_id is not None:
        try:
            await require_kb_permission(knowledge_base_id, user, db, levels=("owner",))
            can_snapshot = True
        except HTTPException:
            can_snapshot = False
    return await service.get_data_overview(db, scope, kb_id=knowledge_base_id, can_snapshot=can_snapshot)


@router.get("/assets")
@router.get("/governance")
async def assets(
    request: Request,
    workspace_id: uuid.UUID | None = None,
    knowledge_base_id: uuid.UUID | None = None,
    q: str = Query(default="", max_length=200),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    governance_only: bool = False,
    facet: Literal["all", "feedback", "eval", "candidate", "publication", "non_applicable"] = "all",
    user: User = Depends(platform_user),
    db: AsyncSession = Depends(get_db),
):
    scope = service.scoped_kbs(await accessible_kb_ids(user, db), workspace_id, knowledge_base_id)
    return await service.list_assets(
        db,
        scope,
        q,
        limit,
        offset,
        governance_only or request.url.path.endswith("/governance"),
        facet=facet,
    )


@router.get("/jobs")
async def jobs(workspace_id: uuid.UUID | None = None, knowledge_base_id: uuid.UUID | None = None,
               limit: int = Query(default=100, ge=1, le=200), offset: int = Query(default=0, ge=0), user: User = Depends(platform_user), db: AsyncSession = Depends(get_db)):
    scope = service.scoped_kbs(await accessible_kb_ids(user, db), workspace_id, knowledge_base_id)
    return await service.list_data_jobs(db, scope, limit, offset)


@router.post("/snapshots", response_model=SnapshotOut, status_code=201)
async def create_snapshot(payload: SnapshotCreate, user: User = Depends(platform_user), db: AsyncSession = Depends(get_db)):
    await require_kb_permission(payload.knowledge_base_id, user, db, levels=("owner",))
    return await service.create_snapshot(db, payload.knowledge_base_id, user.id, payload.name, payload.business_date)


@router.get("/snapshots", response_model=list[SnapshotOut])
async def snapshots(knowledge_base_id: uuid.UUID, user: User = Depends(platform_user), db: AsyncSession = Depends(get_db)):
    await require_kb_permission(knowledge_base_id, user, db, levels=("owner",))
    rows = list(await db.scalars(select(KnowledgeSnapshot).where(KnowledgeSnapshot.knowledge_base_id == knowledge_base_id)
        .order_by(KnowledgeSnapshot.created_at.desc()).limit(200)))
    result: list[SnapshotOut] = []
    for row in rows:
        status_val, reason_code = await service.diagnose_snapshot(db, row)
        result.append(
            SnapshotOut(
                id=row.id,
                knowledge_base_id=row.knowledge_base_id,
                name=row.name,
                business_date=row.business_date,
                manifest=row.manifest,
                content_hash=row.content_hash,
                status=status_val,
                unavailable_reason=service.SNAPSHOT_REASON_CODES.get(reason_code, reason_code) if reason_code else None,
                created_at=row.created_at,
            )
        )
    return result


@router.get("/supply")
async def supply(
    knowledge_base_id: uuid.UUID,
    user: User = Depends(platform_user),
    db: AsyncSession = Depends(get_db),
):
    return await service.get_data_supply_summary(db, user, knowledge_base_id)


@router.post("/supply/{knowledge_base_id}/repair-draft")
async def repair_supply_draft(
    knowledge_base_id: uuid.UUID,
    user: User = Depends(platform_user),
    db: AsyncSession = Depends(get_db),
):
    from app.services import evaluation_operations_service as operations

    return await operations.repair_online_draft(db, user, knowledge_base_id)

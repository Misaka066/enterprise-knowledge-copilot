"""评测工作台运营接口；实验、预算、Prompt 接口由独立 router 负责。"""
import uuid

from fastapi import APIRouter, Body, Depends, HTTPException

from app.db import get_db
from app.deps import get_current_user
from app.schemas.evaluation_platform import IssueInput, IssueUpdate, ReviewInput, SamplingPolicyInput
from app.services import evaluation_operations_service as operations

router = APIRouter(prefix="/eval/workbench")


async def _call(operation, *args):
    try:
        return await operation(*args)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/samples")
async def samples(knowledge_base_id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    return await _call(operations.list_samples, db, user, knowledge_base_id)


@router.get("/sampling")
async def get_sampling(knowledge_base_id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    return await _call(operations.get_sampling_policy, db, user, knowledge_base_id)


@router.post("/sampling")
async def sampling(p: SamplingPolicyInput, user=Depends(get_current_user), db=Depends(get_db)):
    return await _call(operations.configure_sampling, db, user, p)


@router.post("/sampling/{kbId}/collect")
async def collect(kbId: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    return await _call(operations.collect_samples, db, user, kbId)


@router.put("/samples/{id}")
async def annotate(id: uuid.UUID, p: dict = Body(...), user=Depends(get_current_user), db=Depends(get_db)):
    if set(p) != {"annotation"} or not isinstance(p["annotation"], dict):
        raise HTTPException(422, "annotation_object_required")
    return await _call(operations.annotate_sample, db, user, id, p["annotation"])


@router.get("/issues")
async def issues(knowledge_base_id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    return await _call(operations.list_issues, db, user, knowledge_base_id)


@router.post("/tasks/{taskId}/issues")
async def create_issue(taskId: uuid.UUID, p: IssueInput, user=Depends(get_current_user), db=Depends(get_db)):
    return await _call(operations.create_issue, db, user, taskId, p)


@router.put("/issues/{id}")
async def update_issue(id: uuid.UUID, p: IssueUpdate, user=Depends(get_current_user), db=Depends(get_db)):
    return await _call(operations.update_issue, db, user, id, p)


@router.get("/tasks/{taskId}/reviews")
async def reviews(taskId: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    return await _call(operations.get_reviews, db, user, taskId)


@router.post("/tasks/{taskId}/reviews")
async def create_review(taskId: uuid.UUID, p: ReviewInput, user=Depends(get_current_user), db=Depends(get_db)):
    return await _call(operations.create_review, db, user, taskId, p)

"""评测工作台实验、不可变 Prompt 和共享预算 API。"""
import uuid
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, ConfigDict, model_validator
from sqlalchemy import select
from app.db import get_db
from app.deps import get_current_user
from app.evaluation.provenance import sha256
from app.models.evaluation_platform import EvaluationBudgetDomain, EvaluationPromptRevision, EvaluationExperiment
from app.schemas.evaluation_platform import PromptRevisionInput, ExperimentInput
from app.services.evaluation_operations_service import check_operations_access
from app.services import evaluation_experiment_service as service

router = APIRouter(prefix="/eval/workbench")


class BudgetInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    knowledge_base_id: uuid.UUID
    name: str = Field(min_length=1, max_length=200)
    cap_usd: float = Field(default=100, gt=0, le=100)
    acceptance_reserve_usd: float = Field(default=30, ge=0, le=100)

    @model_validator(mode="after")
    def within_cap(self):
        if self.acceptance_reserve_usd > self.cap_usd:
            raise ValueError("reserve_exceeds_cap")
        return self


class AcceptanceInput(BaseModel):
    knowledge_base_id: uuid.UUID
    task_ids: list[uuid.UUID] = Field(min_length=1, max_length=4)


def columns(row):
    return {col.name: getattr(row, col.name) for col in row.__table__.columns}


@router.get("/budgets")
async def budgets(knowledge_base_id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    kb = await check_operations_access(db, user, knowledge_base_id)
    rows = list(await db.scalars(select(EvaluationBudgetDomain).where(
        EvaluationBudgetDomain.workspace_id == kb.workspace_id).order_by(EvaluationBudgetDomain.created_at.desc())))
    return [{**columns(row), **await service.budget_totals(db, row)} for row in rows]


@router.post("/budgets")
async def create_budget(p: BudgetInput, user=Depends(get_current_user), db=Depends(get_db)):
    kb = await check_operations_access(db, user, p.knowledge_base_id)
    row = EvaluationBudgetDomain(workspace_id=kb.workspace_id, created_by_id=user.id,
        **p.model_dump(exclude={"knowledge_base_id"}))
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return {**columns(row), **await service.budget_totals(db, row)}


@router.get("/prompts")
async def prompts(knowledge_base_id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    await check_operations_access(db, user, knowledge_base_id)
    return list(await db.scalars(select(EvaluationPromptRevision).where(
        EvaluationPromptRevision.knowledge_base_id == knowledge_base_id).order_by(EvaluationPromptRevision.created_at.desc())))


@router.post("/prompts")
async def create_prompt(p: PromptRevisionInput, user=Depends(get_current_user), db=Depends(get_db)):
    await check_operations_access(db, user, p.knowledge_base_id)
    row = EvaluationPromptRevision(**p.model_dump(), created_by_id=user.id, content_hash=sha256(p.content))
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


@router.get("/experiments")
async def experiments(knowledge_base_id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    await check_operations_access(db, user, knowledge_base_id)
    rows = list(await db.scalars(select(EvaluationExperiment).where(
        EvaluationExperiment.knowledge_base_id == knowledge_base_id).order_by(EvaluationExperiment.created_at.desc())))
    states = await service.experiment_states(db, rows)
    return [{**columns(row), "status": states[row.id]} for row in rows]


async def call(db, operation, *args):
    try:
        return await operation(db, *args)
    except ValueError as exc:
        await db.rollback()
        raise HTTPException(422, getattr(exc, "detail", str(exc))) from exc


@router.post("/experiments")
async def create_experiment(p: ExperimentInput, user=Depends(get_current_user), db=Depends(get_db)):
    return await call(db, service.create_experiment, user, p)


@router.post("/experiments/{id}/start")
async def start(id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    return await call(db, service.start_experiment, user, id)


@router.get("/experiments/{id}/comparison")
async def comparison(id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    row = await db.get(EvaluationExperiment, id)
    if not row:
        raise HTTPException(404, "experiment_not_found")
    return await call(db, service.compare_experiment, user, row)


@router.post("/acceptance")
async def acceptance(p: AcceptanceInput, user=Depends(get_current_user), db=Depends(get_db)):
    from app.evaluation.acceptance import acceptance_report
    from app.models.evaluation_platform import EvaluationTask, EvaluationReview
    from app.services.evaluation_operations_service import review_selection, validate_source_cases
    await check_operations_access(db, user, p.knowledge_base_id)
    tasks = list(await db.scalars(select(EvaluationTask).where(EvaluationTask.id.in_(p.task_ids))))
    if len(tasks) != len(set(p.task_ids)) or any(t.knowledge_base_id != p.knowledge_base_id for t in tasks):
        raise HTTPException(422, "acceptance_task_scope_mismatch")
    domains = {t.budget_domain_id for t in tasks}
    if len(domains) != 1 or None in domains:
        raise HTTPException(422, "acceptance_requires_shared_budget_domain")
    for task in tasks:
        await validate_source_cases(db, user, task.config.get('cases', []), task.knowledge_base_id)
    from app.evaluation.eligibility import development_conflicts, validate_frozen_task
    for task in tasks:
        try:
            validate_frozen_task(task)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
    records = list(await db.scalars(select(EvaluationReview).where(EvaluationReview.task_id.in_(p.task_ids))
                                    .order_by(EvaluationReview.created_at, EvaluationReview.id)))
    reviews = {str(task.id): {r.case_id: r.quality for r in records if r.task_id == task.id} for task in tasks}
    conflicts = await development_conflicts(db, p.knowledge_base_id,
        [case for t in tasks for case in t.config.get('cases', [])], viewer=user)
    return acceptance_report(tasks, reviews=reviews, selections={str(t.id): review_selection(t) for t in tasks},
                             conflicts=conflicts)

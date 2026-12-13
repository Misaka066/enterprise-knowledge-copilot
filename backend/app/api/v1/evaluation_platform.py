"""版本化评测管理API。"""

import uuid
import json
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import PlainTextResponse
from sqlalchemy import select, and_
from app.db import get_db
from app.deps import get_current_user, require_kb_permission
from app.models.evaluation_platform import (
    EvalDataset,
    EvalDatasetVersion,
    EvaluationTask,
    RegressionPolicy,
    EvaluationEvent,
    KnowledgeSnapshot,
)
from app.models.eval import EvalQuestion
from app.models.user import User
from app.schemas.evaluation_platform import CIImportInput, DatasetInput, PublishInput, TaskInput, PolicyInput
from app.services.evaluation_platform_service import dataset_requires_snapshot, publish_dataset, submit_task
from app.services.evaluation_operations_service import validate_source_cases

router = APIRouter(prefix="/eval")


async def check(db, user, kb, owner=False):
    if user.is_demo:
        raise HTTPException(403, "demo_capability_denied")
    await require_kb_permission(
        kb, user, db, levels=("owner",) if owner else ("read", "write", "owner")
    )


@router.get("/datasets")
async def datasets(
    knowledge_base_id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)
):
    await check(db, user, knowledge_base_id)
    rows = list(
        await db.scalars(
            select(EvalDataset).where(EvalDataset.knowledge_base_id == knowledge_base_id)
        )
    )
    visible = []
    for row in rows:
        try:
            await validate_source_cases(db, user, row.draft_cases, knowledge_base_id)
        except (HTTPException, ValueError):
            continue
        visible.append(row)
    return visible


@router.post("/datasets")
async def create_dataset(p: DatasetInput, user=Depends(get_current_user), db=Depends(get_db)):
    await check(db, user, p.knowledge_base_id, True)
    cases = p.draft_cases
    await validate_source_cases(db, user, cases, p.knowledge_base_id)
    if p.copy_live:
        qs = list(
            await db.scalars(
                select(EvalQuestion).where(EvalQuestion.knowledge_base_id == p.knowledge_base_id)
            )
        )
        cases = [
            {
                "case_id": q.case_id or str(q.id),
                "question": q.question,
                "question_type": q.question_type,
                "expected_answer": q.expected_answer,
                "evidence_anchors": q.evidence_anchors,
                "scoring_rubric": q.scoring_rubric,
            }
            for q in qs
        ]
    obj = EvalDataset(**p.model_dump(exclude={"copy_live", "draft_cases"}), draft_cases=cases)
    db.add(obj)
    await db.commit()
    await db.refresh(obj)
    return obj


@router.put("/datasets/{id}")
async def update_dataset(
    id: uuid.UUID, p: DatasetInput, user=Depends(get_current_user), db=Depends(get_db)
):
    obj = await db.get(EvalDataset, id)
    if not obj:
        raise HTTPException(404)
    await check(db, user, obj.knowledge_base_id, True)
    if p.kind != obj.kind or p.knowledge_base_id != obj.knowledge_base_id:
        raise HTTPException(422, "dataset_identity_immutable")
    await validate_source_cases(db, user, p.draft_cases, obj.knowledge_base_id)
    obj.name = p.name
    obj.draft_cases = p.draft_cases
    obj.evaluation_config = p.evaluation_config.model_dump()
    await db.commit()
    await db.refresh(obj)
    return obj


@router.get("/datasets/{id}/versions")
async def versions(id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    obj = await db.get(EvalDataset, id)
    if not obj:
        raise HTTPException(404)
    await check(db, user, obj.knowledge_base_id)
    rows = list(
        await db.scalars(
            select(EvalDatasetVersion)
            .where(EvalDatasetVersion.dataset_id == id)
            .order_by(EvalDatasetVersion.version_no.desc())
        )
    )
    visible = []
    for row in rows:
        try:
            await validate_source_cases(db, user, row.cases, obj.knowledge_base_id)
        except (HTTPException, ValueError):
            continue
        visible.append(row)
    return visible


@router.post("/datasets/{id}/publish")
async def publish(
    id: uuid.UUID, p: PublishInput, user=Depends(get_current_user), db=Depends(get_db)
):
    obj = await db.get(EvalDataset, id)
    if not obj:
        raise HTTPException(404)
    await check(db, user, obj.knowledge_base_id, True)
    try:
        return await publish_dataset(db, obj, p.snapshot_id, user=user)
    except ValueError as e:
        raise HTTPException(409 if str(e) == "idempotency_conflict" else 422, getattr(e, "detail", str(e))) from e


@router.get("/tasks")
async def tasks(knowledge_base_id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    await check(db, user, knowledge_base_id)
    rows = list(
        await db.scalars(
            select(EvaluationTask)
            .where(EvaluationTask.knowledge_base_id == knowledge_base_id)
            .order_by(EvaluationTask.created_at.desc())
            .limit(100)
        )
    )
    visible = []
    for row in rows:
        try:
            await validate_source_cases(db, user, row.config.get("cases", []), knowledge_base_id)
        except (HTTPException, ValueError):
            continue
        visible.append(row)
    return visible


@router.post("/tasks", status_code=202)
async def create_task(
    p: TaskInput,
    idempotency_key: str = Header(min_length=1, max_length=200),
    user=Depends(get_current_user),
    db=Depends(get_db),
):
    if user.is_demo:
        raise HTTPException(403)
    try:
        return await submit_task(db, user, p, idempotency_key)
    except ValueError as e:
        raise HTTPException(409 if str(e) == "idempotency_conflict" else 422, getattr(e, "detail", str(e))) from e


async def get_checked(db, user, id, owner=False):
    obj = await db.get(EvaluationTask, id, with_for_update=owner, populate_existing=True)
    if not obj or not obj.knowledge_base_id:
        raise HTTPException(404)
    await check(db, user, obj.knowledge_base_id, owner)
    try:
        await validate_source_cases(db, user, obj.config.get("cases", []), obj.knowledge_base_id)
    except ValueError as exc:
        raise HTTPException(403, "evaluation_source_unavailable") from exc
    return obj


@router.get("/tasks/{id}")
async def task(id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    return await get_checked(db, user, id)


@router.post("/tasks/{id}/cancel")
async def cancel(id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    obj = await get_checked(db, user, id, True)
    if obj.status == "queued":
        obj.status = "cancelled"
    elif obj.status == "running":
        obj.status = "cancel_requested"
    else:
        raise HTTPException(409, "task_not_cancellable")
    from app.services.evaluation_experiment_service import sync_experiment
    await sync_experiment(db, obj.experiment_id)
    await db.commit()
    await db.refresh(obj)
    return obj


@router.post("/tasks/{id}/review")
async def review(id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    obj = await get_checked(db, user, id, True)
    if obj.status in {"queued", "running", "cancel_requested"}:
        raise HTTPException(409, "task_not_finished")
    obj.summary = {**obj.summary, "reviewed_by": str(user.id)}
    await db.commit()
    await db.refresh(obj)
    return obj


@router.get("/tasks/{id}/report")
async def report(
    id: uuid.UUID, format: str = "json", user=Depends(get_current_user), db=Depends(get_db)
):
    obj = await get_checked(db, user, id)
    if format == "markdown":
        return PlainTextResponse(markdown_report(obj), media_type="text/markdown; charset=utf-8")
    return obj


@router.get("/policies")
async def policies(
    knowledge_base_id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)
):
    await check(db, user, knowledge_base_id, True)
    rows = (await db.execute(
        select(RegressionPolicy, EvalDataset.name, EvalDatasetVersion.kind,
               EvalDatasetVersion.version_no, KnowledgeSnapshot.name, User.email)
        .join(EvalDatasetVersion, EvalDatasetVersion.id == RegressionPolicy.version_id)
        .join(EvalDataset, EvalDataset.id == EvalDatasetVersion.dataset_id)
        .join(User, User.id == RegressionPolicy.created_by_id)
        .outerjoin(KnowledgeSnapshot, and_(KnowledgeSnapshot.id == RegressionPolicy.snapshot_id,
                                           KnowledgeSnapshot.knowledge_base_id == RegressionPolicy.knowledge_base_id))
        .where(RegressionPolicy.knowledge_base_id == knowledge_base_id)
        .order_by(RegressionPolicy.created_at.desc(), RegressionPolicy.id)
    )).all()
    return [{**{column.name: getattr(policy, column.name) for column in RegressionPolicy.__table__.columns},
             "dataset_name": dataset_name, "dataset_kind": dataset_kind,
             "dataset_version_no": version_no, "snapshot_name": snapshot_name, "owner_email": owner_email}
            for policy, dataset_name, dataset_kind, version_no, snapshot_name, owner_email in rows]


async def validate_policy_snapshot(db, payload, version):
    from app.evaluation.eligibility import validate_execution
    try:
        validate_execution(version.kind, version.cases, payload.run_generation)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    snapshot_id = payload.snapshot_id or version.snapshot_id
    if dataset_requires_snapshot(version.kind, version.cases) and snapshot_id is None:
        raise HTTPException(422, "snapshot_required")
    if snapshot_id is not None:
        snapshot = await db.get(KnowledgeSnapshot, snapshot_id)
        if snapshot is None or snapshot.knowledge_base_id != payload.knowledge_base_id:
            raise HTTPException(422, "snapshot_scope_mismatch")


@router.post("/policies")
async def policy(p: PolicyInput, user=Depends(get_current_user), db=Depends(get_db)):
    await check(db, user, p.knowledge_base_id, True)
    v = await db.get(EvalDatasetVersion, p.version_id)
    d = await db.get(EvalDataset, v.dataset_id) if v else None
    if not d or d.knowledge_base_id != p.knowledge_base_id:
        raise HTTPException(422, "dataset_scope_mismatch")
    await validate_policy_snapshot(db, p, v)
    obj = RegressionPolicy(**p.model_dump(), created_by_id=user.id)
    db.add(obj)
    await db.commit()
    await db.refresh(obj)
    return obj


@router.put("/policies/{id}")
async def update_policy(
    id: uuid.UUID, p: PolicyInput, user=Depends(get_current_user), db=Depends(get_db)
):
    obj = await db.get(RegressionPolicy, id)
    if not obj:
        raise HTTPException(404)
    await check(db, user, obj.knowledge_base_id, True)
    if obj.knowledge_base_id != p.knowledge_base_id:
        raise HTTPException(422)
    v = await db.get(EvalDatasetVersion, p.version_id)
    d = await db.get(EvalDataset, v.dataset_id) if v else None
    if not d or d.knowledge_base_id != obj.knowledge_base_id:
        raise HTTPException(422)
    await validate_policy_snapshot(db, p, v)
    for k, v in p.model_dump().items():
        setattr(obj, k, v)
    await db.commit()
    await db.refresh(obj)
    return obj


@router.delete("/policies/{id}", status_code=204)
async def delete_policy(
    id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)
):
    obj = await db.get(RegressionPolicy, id)
    if not obj:
        raise HTTPException(404)
    await check(db, user, obj.knowledge_base_id, True)
    await db.delete(obj)
    await db.commit()
    return None


@router.get("/datasets/{id}/export")
async def export_dataset(id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    obj = await db.get(EvalDataset, id)
    if not obj:
        raise HTTPException(404)
    await check(db, user, obj.knowledge_base_id, True)
    try:
        await validate_source_cases(db, user, obj.draft_cases, obj.knowledge_base_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {
        "name": obj.name,
        "kind": obj.kind,
        "evaluation_config": obj.evaluation_config,
        "requires_snapshot": dataset_requires_snapshot(obj.kind, obj.draft_cases),
        "draft_cases": obj.draft_cases,
    }


def markdown_report(task):
    def value(v):
        if v is None:
            return "未知"
        if isinstance(v, (dict, list)):
            return json.dumps(v, ensure_ascii=False)
        return str(v)

    def cell(v):
        return value(v).replace("|", "\\|").replace("\n", " ")

    lines = [
        f"# 评测 {task.id}",
        "",
        f"状态：{task.status}",
        f"类型：{task.kind}",
        f"数据集版本：{task.dataset_version_id}",
        f"知识快照：{task.snapshot_id or '不适用'}",
        "",
        "## 费用（USD）",
        "",
        "| 项目 | 金额 |",
        "| --- | --- |",
        f"| 任务预算 | {cell(task.max_cost_usd)} |",
        f"| 已结算 | {cell(task.spent_cost_usd)} |",
        f"| 未决预留 | {cell(task.reserved_cost_usd)} |",
        "",
        "## 指标",
        "",
        "| 指标 | 结果 |",
        "| --- | --- |",
    ]
    metrics = (task.summary or {}).get("metrics") or {}
    lines.extend(f"| {cell(k)} | {cell(v)} |" for k, v in metrics.items())
    if not metrics:
        lines.append("| 无已完成评分 | 未知 |")
    for title, key in (
        ("评分覆盖与分母", "scoring_coverage"),
        ("门禁判定", "gate"),
        ("对比分析", "comparison"),
        ("执行来源", "provenance"),
    ):
        lines.extend(
            [
                "",
                f"## {title}",
                "",
                "```json",
                json.dumps(
                    (task.summary or {}).get(key), ensure_ascii=False, indent=2, default=str
                ),
                "```",
            ]
        )
    lines.extend(["", "## 逐题结果", ""])
    for index, case in enumerate(task.results or [], 1):
        lines.extend(
            [
                f"### 第 {index} 题",
                "",
                "```json",
                json.dumps(case, ensure_ascii=False, indent=2, default=str),
                "```",
                "",
            ]
        )
    if not task.results:
        lines.append("尚无逐题结果。")
    if task.error:
        lines.extend(["", "## 执行错误", "", cell(task.error)])
    return "\n".join(lines) + "\n"


@router.get("/events")
async def events(
    knowledge_base_id: uuid.UUID,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user=Depends(get_current_user),
    db=Depends(get_db),
):
    await check(db, user, knowledge_base_id, True)
    rows = list(
        await db.scalars(
            select(EvaluationEvent)
            .where(EvaluationEvent.knowledge_base_id == knowledge_base_id)
            .order_by(EvaluationEvent.created_at.desc(), EvaluationEvent.id.desc())
            .limit(limit)
            .offset(offset)
        )
    )
    from app.worker.evaluation import DISPATCH_ERROR_CODES

    result = []
    for row in rows:
        errors = {
            str(policy): code if code in DISPATCH_ERROR_CODES else "dispatch_failed"
            for policy, code in (row.payload or {}).get("dispatch_errors", {}).items()
        }
        result.append(
            {
                "id": row.id,
                "event_type": row.event_type,
                "identity": row.identity,
                "created_at": row.created_at,
                "processed_at": row.processed_at,
                "dispatch_errors": errors,
                "status": "pending"
                if row.processed_at is None
                else ("failed" if errors else "dispatched"),
            }
        )
    return result


@router.post('/ci-reports', status_code=201)
async def import_ci_report(payload: CIImportInput,
                           user=Depends(get_current_user), db=Depends(get_db)):
    """导入现有 CI report.json 为独立历史证据，不创建模型消费或正式基线。"""
    from decimal import Decimal
    from sqlalchemy.exc import IntegrityError
    from app.models.knowledge_base import KnowledgeBase
    from app.evaluation.provenance import sha256
    from datetime import datetime, timezone

    await check(db, user, payload.knowledge_base_id, True)
    kb = await db.get(KnowledgeBase, payload.knowledge_base_id)
    artifact = payload.report.model_dump(mode='json')
    # Import only typed, credential-free fields. Raw payloads and arbitrary
    # diagnostic objects from uploaded files are never persisted.
    suite = {k: v for k, v in artifact['suite'].items() if k in {'name', 'version', 'dataset_hash', 'corpus_sha256'}}
    content = {'suite': suite, 'run_id': artifact['run_id'], 'status': artifact['status'],
               'metrics': artifact['metrics'], 'cases': artifact['cases'],
               'metric_observations': artifact['metric_observations']}
    digest = sha256(content)
    key = f"ci:{sha256(artifact['run_id'])}"
    kb_id, user_id = kb.id, user.id
    async def existing():
        prior = await db.scalar(select(EvaluationTask).where(
            EvaluationTask.knowledge_base_id == kb_id, EvaluationTask.requested_by_id == user_id,
            EvaluationTask.idempotency_key == key))
        if prior and prior.config.get('artifact_hash') != digest:
            raise HTTPException(409, 'ci_report_identity_conflict')
        return prior
    prior = await existing()
    if prior:
        return prior
    task = EvaluationTask(knowledge_base_id=kb_id, workspace_id=kb.workspace_id, requested_by_id=user_id,
        kind='ci_report', status='completed', max_cost_usd=Decimal(0), idempotency_key=key,
        config={'source_kind': 'ci_import', 'source_run_id': artifact['run_id'], 'suite': suite,
                'dataset_hash': suite.get('dataset_hash'), 'artifact_hash': digest},
        results=artifact['cases'], summary={'metrics': artifact['metrics'],
            'gate': {'passed': artifact['status'] == 'passed'},
            'scoring_coverage': {'observations': artifact['metric_observations']},
            'provenance': {'source_kind': 'ci_import', 'source_run_id': artifact['run_id'],
                           'source_verified': False, 'suite': suite}}, finished_at=datetime.now(timezone.utc))
    db.add(task)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        prior = await existing()
        if prior:
            return prior
        raise
    await db.refresh(task)
    return task


@router.get('/datasets/{id}/versions/{version_id}/export')
async def export_dataset_version(id: uuid.UUID, version_id: uuid.UUID, user=Depends(get_current_user), db=Depends(get_db)):
    dataset = await db.get(EvalDataset, id)
    if not dataset:
        raise HTTPException(404)
    await check(db, user, dataset.knowledge_base_id, True)
    version = await db.get(EvalDatasetVersion, version_id)
    if not version or version.dataset_id != dataset.id:
        raise HTTPException(404)
    try:
        await validate_source_cases(db, user, version.cases, dataset.knowledge_base_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return {
        'name': dataset.name,
        'kind': version.kind,
        'version_no': version.version_no,
        'dataset_hash': version.dataset_hash,
        'snapshot_id': version.snapshot_id,
        'evaluation_config': version.evaluation_config,
        'requires_snapshot': dataset_requires_snapshot(version.kind, version.cases),
        'cases': version.cases,
    }

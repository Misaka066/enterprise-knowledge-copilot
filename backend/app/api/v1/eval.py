import uuid
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.api_errors import api_error
from app.deps import get_current_user, require_kb_ai_consume, require_kb_permission
from app.models.agent import AgentRun, Approval
from app.models.conversation import Conversation, Message
from app.models.document import Document, DocumentVersion
from app.models.eval import EvalQuestion, EvalRun
from app.models.knowledge_base import KnowledgeBase
from app.models.feedback import Feedback, FeedbackCase
from app.models.service_ticket import ServiceTicket
from app.models.user import User
from app.observability.budget import (
    ModelBudgetExceededError,
    UserBudgetExceededError,
    preflight_user_budget,
)
from app.observability.cost_context import (
    CostAttribution,
    reset_cost_attribution,
    set_cost_attribution,
)
from app.schemas.eval import (
    EvalQuestionCreate,
    EvalQuestionOut,
    EvalQuestionUpdate,
    EvalRunOut,
    EvalRunRequest,
)
from app.schemas.chat import ExperienceMetricsOut, MetricWindow
from app.services.audit_service import record_audit_log
from app.services.eval_service import EvalJudgeConfigurationError, run_eval
from app.services.experience_metrics import (
    AnswerRow,
    CaseRow,
    FeedbackRow,
    answer_metrics,
    business_outcome,
    ratio,
)
from app.services.workspace_service import MANAGE_ROLES, require_workspace_role
from app.services.settings_service import get_effective_settings
from app.services.workspace_ai_policy import resolve_workspace_runtime_settings

router = APIRouter()


def _require_non_demo(user: User) -> None:
    if getattr(user, "is_demo", False):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "demo_capability_denied",
            "演示会话不能访问评测。",
        )


def _window_bounds(
    date_from: date | None, date_to: date | None
) -> tuple[datetime | None, datetime | None]:
    """Half-open [from, to + 1 day) bounds as naive datetimes: ``created_at``
    columns are naive server time."""

    lower = datetime.combine(date_from, time.min) if date_from else None
    upper = datetime.combine(date_to + timedelta(days=1), time.min) if date_to else None
    return lower, upper


def _within(column, lower: datetime | None, upper: datetime | None):
    conditions = []
    if lower is not None:
        conditions.append(column >= lower)
    if upper is not None:
        conditions.append(column < upper)
    return conditions


@router.get(
    "/workspaces/{workspace_id}/experience-metrics",
    response_model=ExperienceMetricsOut,
)
async def experience_metrics(
    workspace_id: uuid.UUID,
    date_from: date | None = None,
    date_to: date | None = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ExperienceMetricsOut:
    _require_non_demo(user)
    if user.role != "admin":
        await require_workspace_role(db, workspace_id, user.id, MANAGE_ROLES)
    if date_from is not None and date_to is not None and date_to < date_from:
        raise api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "invalid_window",
            "date_to 不能早于 date_from。",
        )
    lower, upper = _window_bounds(date_from, date_to)

    # Every population is keyed on the answer's own timestamp so ratings,
    # reports and cases fall into the same window as the answer they judge.
    answer_filter = [
        Conversation.workspace_id == workspace_id,
        Conversation.demo_session_id.is_(None),
        Message.role == "assistant",
        Message.message_kind == "chat",
        *_within(Message.created_at, lower, upper),
    ]
    assistant_rows = (
        await db.execute(
            select(
                Message.id,
                Message.verification_status,
                Message.verification_reason,
                Message.latency_ms,
            )
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(*answer_filter)
        )
    ).all()
    feedback_rows = (
        await db.execute(
            select(Feedback.message_id, Feedback.kind, Feedback.rating)
            .join(Message, Message.id == Feedback.message_id)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(*answer_filter)
            .order_by(Feedback.updated_at.asc())
        )
    ).all()
    case_rows = (
        await db.execute(
            select(FeedbackCase.message_id, FeedbackCase.status)
            .join(Message, Message.id == FeedbackCase.message_id)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(*answer_filter)
        )
    ).all()
    answers = answer_metrics(
        (
            AnswerRow(row[0], row[1], row[2], int(row[3] or 0))
            for row in assistant_rows
        ),
        (FeedbackRow(row[0], row[1], row[2]) for row in feedback_rows),
        (CaseRow(row[0], row[1]) for row in case_rows),
    )

    agent_statuses = list(
        await db.scalars(
            select(AgentRun.status).where(
                AgentRun.workspace_id == workspace_id,
                AgentRun.demo_session_id.is_(None),
                *_within(AgentRun.created_at, lower, upper),
            )
        )
    )
    ticket_statuses = list(
        await db.scalars(
            select(ServiceTicket.status)
            .join(KnowledgeBase, KnowledgeBase.id == ServiceTicket.knowledge_base_id)
            .where(
                KnowledgeBase.workspace_id == workspace_id,
                *_within(ServiceTicket.created_at, lower, upper),
            )
        )
    )
    pending_approvals = int(
        await db.scalar(
            select(func.count(Approval.id))
            .join(AgentRun, AgentRun.id == Approval.agent_run_id)
            .where(
                AgentRun.workspace_id == workspace_id,
                AgentRun.demo_session_id.is_(None),
                Approval.status == "pending",
            )
        )
        or 0
    )
    execution = ratio(agent_statuses.count("completed"), len(agent_statuses))

    return ExperienceMetricsOut(
        workspace_id=workspace_id,
        window=MetricWindow(date_from=date_from, date_to=date_to),
        question_count=answers.question_count,
        verified_answer_rate=answers.verified,
        no_context=answers.no_context,
        helpful=answers.helpful,
        feedback_coverage=answers.coverage,
        resolution=answers.resolution,
        agent_execution_success=execution,
        business_outcome=business_outcome(agent_statuses, ticket_statuses),
        median_latency_ms=answers.median_latency_ms,
        pending_approval_count=pending_approvals,
    )


async def _require_anchor_documents_in_kb(
    db: AsyncSession, kb_id: uuid.UUID, anchors: list | None
) -> None:
    """A document anchor must point at a document of this knowledge base."""

    document_ids = {
        uuid.UUID(anchor["document_id"]) for anchor in anchors or [] if isinstance(anchor, dict)
    }
    if not document_ids:
        return
    found = set(await db.scalars(
        select(Document.id).where(
            Document.id.in_(document_ids), Document.knowledge_base_id == kb_id
        )
    ))
    if found != document_ids:
        raise api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "evidence_anchor_document_outside_kb",
            "证据锚点引用的文档不属于该知识库。",
        )


async def _require_previewable_versions(
    db: AsyncSession, kb_id: uuid.UUID, version_ids: list[uuid.UUID]
) -> None:
    """Pre-publish evaluation: indexed, pending versions of this knowledge
    base, at most one per document."""

    rows = list((await db.execute(
        select(DocumentVersion.id, DocumentVersion.document_id, DocumentVersion.index_status,
               DocumentVersion.publish_status, Document.knowledge_base_id)
        .join(Document, Document.id == DocumentVersion.document_id)
        .where(DocumentVersion.id.in_(version_ids))
    )).all())
    valid = [
        row for row in rows
        if row.knowledge_base_id == kb_id
        and row.index_status == "indexed"
        and row.publish_status == "pending"
    ]
    if len(valid) != len(set(version_ids)) or len({row.document_id for row in valid}) != len(valid):
        raise api_error(
            status.HTTP_409_CONFLICT,
            "version_not_previewable",
            "只有本知识库中已索引、等待验收的版本可以做发布前评测，且每个文档只能选一个版本。",
        )


@router.get(
    "/knowledge-bases/{kb_id}/eval/questions",
    response_model=list[EvalQuestionOut],
)
async def list_eval_questions(
    kb_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[EvalQuestion]:
    _require_non_demo(user)
    await require_kb_permission(kb_id, user, db, levels=("write", "owner"))
    rows = await db.scalars(
        select(EvalQuestion)
        .where(EvalQuestion.knowledge_base_id == kb_id)
        .order_by(EvalQuestion.created_at.desc())
    )
    return list(rows)


@router.post(
    "/knowledge-bases/{kb_id}/eval/questions",
    response_model=EvalQuestionOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_eval_question(
    kb_id: uuid.UUID,
    payload: EvalQuestionCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EvalQuestion:
    _require_non_demo(user)
    await require_kb_permission(kb_id, user, db, levels=("write", "owner"))
    await _require_anchor_documents_in_kb(db, kb_id, payload.evidence_anchors)
    question = EvalQuestion(
        knowledge_base_id=kb_id,
        question=payload.question,
        question_type=payload.question_type,
        case_id=payload.case_id,
        suite_name=payload.suite_name,
        dataset_version=payload.dataset_version,
        evidence_anchors=payload.evidence_anchors,
        expected_doc_id=payload.expected_doc_id,
        expected_chunk_ids=payload.expected_chunk_ids,
        expected_answer=payload.expected_answer,
    )
    db.add(question)
    await db.commit()
    await db.refresh(question)
    return question


@router.patch("/eval/questions/{question_id}", response_model=EvalQuestionOut)
async def update_eval_question(
    question_id: uuid.UUID,
    payload: EvalQuestionUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EvalQuestion:
    """Complete a question's gold evidence and expected answer (W-05). A
    feedback-case question stays out of recall metrics until it has anchors."""

    _require_non_demo(user)
    question = await db.get(EvalQuestion, question_id)
    if question is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Eval question not found")
    await require_kb_permission(question.knowledge_base_id, user, db, levels=("write", "owner"))
    fields = payload.model_fields_set
    if "evidence_anchors" in fields:
        await _require_anchor_documents_in_kb(db, question.knowledge_base_id, payload.evidence_anchors)
        question.evidence_anchors = payload.evidence_anchors
        if any(isinstance(anchor, dict) for anchor in payload.evidence_anchors or []):
            # Document anchors replace stored chunk ids, which re-indexing breaks.
            question.expected_chunk_ids = None
    if "question" in fields and payload.question is not None:
        question.question = payload.question
    if "expected_answer" in fields:
        question.expected_answer = payload.expected_answer
    if "expected_doc_id" in fields:
        question.expected_doc_id = payload.expected_doc_id
    await record_audit_log(
        db,
        actor_id=user.id,
        action="eval_question.updated",
        resource_type="eval_question",
        resource_id=question.id,
        metadata={"fields": sorted(fields)},
        commit=False,
    )
    await db.commit()
    await db.refresh(question)
    return question


@router.delete("/eval/questions/{question_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_eval_question(
    question_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    _require_non_demo(user)
    question = await db.get(EvalQuestion, question_id)
    if question is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Eval question not found")
    await require_kb_permission(question.knowledge_base_id, user, db, levels=("write", "owner"))
    await db.delete(question)
    await db.commit()


@router.post(
    "/knowledge-bases/{kb_id}/eval/run",
    response_model=EvalRunOut,
    status_code=status.HTTP_201_CREATED,
)
async def run_eval_endpoint(
    kb_id: uuid.UUID,
    payload: EvalRunRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EvalRun:
    _require_non_demo(user)
    await require_kb_ai_consume(kb_id, user, db)
    preview_version_ids = list(dict.fromkeys(payload.preview_version_ids or []))
    if preview_version_ids:
        # Pending versions are visible to the knowledge base owner only.
        await require_kb_permission(kb_id, user, db, levels=("owner",))
        await _require_previewable_versions(db, kb_id, preview_version_ids)
    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.commit()
    try:
        await preflight_user_budget(db, user.id)
    except UserBudgetExceededError as exc:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            exc.code,
            "模型预算已用尽或暂时不可用，请稍后重试。",
        ) from exc
    kb = await db.get(KnowledgeBase, kb_id)
    if kb is None or kb.workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge base not found",
        )
    runtime_settings, budget_state = await resolve_workspace_runtime_settings(
        db, kb.workspace_id, await get_effective_settings(db)
    )
    if budget_state["state"] in {"circuit_open", "fallback_unavailable"}:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "workspace_budget_circuit_open",
            "工作区模型预算当前不可用于评测。",
        )
    eval_key = f"eval:{kb_id}:{user.id}:{uuid.uuid4()}"
    attribution_token = set_cost_attribution(
        CostAttribution(
            workspace_id=kb.workspace_id,
            user_id=user.id,
            request_id=eval_key,
            logical_request_key=eval_key,
        )
    )
    try:
        run = await run_eval(
            db,
            kb_id,
            top_k=payload.top_k,
            run_generation=payload.run_generation,
            suite_name=payload.suite_name or "kb-live",
            dataset_version=payload.dataset_version,
            runtime_settings_override=runtime_settings,
            business_date=payload.business_date,
            **({"preview_version_ids": preview_version_ids} if preview_version_ids else {}),
        )
        if preview_version_ids:
            await record_audit_log(
                db,
                actor_id=user.id,
                action="eval.preview_run",
                resource_type="eval_run",
                resource_id=run.id,
                metadata={
                    "knowledge_base_id": str(kb_id),
                    "version_ids": [str(item) for item in preview_version_ids],
                },
                commit=True,
            )
        return run
    except EvalJudgeConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": str(exc),
                "message": "评估 Judge 配置不完整或缺失，请补齐 EVAL_JUDGE_* 环境变量后重试。",
            },
        ) from exc
    except ModelBudgetExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": exc.code,
                "budget_date": exc.budget_date,
                "message": str(exc),
            },
        ) from exc
    finally:
        reset_cost_attribution(attribution_token)


@router.get("/knowledge-bases/{kb_id}/eval/runs", response_model=list[EvalRunOut])
async def list_eval_runs(
    kb_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[EvalRun]:
    _require_non_demo(user)
    await require_kb_permission(kb_id, user, db)
    rows = await db.scalars(
        select(EvalRun)
        .where(EvalRun.knowledge_base_id == kb_id)
        .order_by(EvalRun.created_at.desc())
    )
    from app.models.evaluation_platform import EvaluationTask
    from app.services.evaluation_operations_service import validate_source_cases
    visible = []
    for row in rows:
        task_id = (row.config or {}).get("evaluation_task_id")
        if task_id:
            task = await db.get(EvaluationTask, uuid.UUID(task_id))
            if not task:
                continue
            try:
                await validate_source_cases(db, user, task.config.get("cases", []), kb_id)
            except (HTTPException, ValueError):
                continue
        visible.append(row)
    return visible

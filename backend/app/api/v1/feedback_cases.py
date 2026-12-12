"""Feedback intake queue (O-02): triage, transition, regression, hand-off."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy import cast, select
from sqlalchemy.dialects.postgresql import ARRAY, array
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.types import Text

from app.api.v1.retrieval_debug import (
    _pricing_configuration_error,
    _provider_configuration_error,
    _provider_credential_error,
    _rollback_active_transaction,
)
from app.api_errors import api_error
from app.db import get_db
from app.deps import get_current_user, require_kb_ai_consume, require_kb_permission
from app.models.conversation import MessageTrace
from app.models.document import Document, DocumentVersion
from app.models.eval import EvalQuestion
from app.models.feedback import FeedbackCase
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.user import User
from app.models.workspace import WorkspaceMember
from app.observability.budget import (
    ModelBudgetExceededError,
    ModelPricingConfigurationError,
    UserBudgetExceededError,
    preflight_user_budget,
)
from app.observability.cost_context import (
    CostAttribution,
    reset_cost_attribution,
    set_cost_attribution,
)
from app.rag.execution import RagExecutionEngine
from app.schemas.chat import MessageTraceOut
from app.schemas.eval import EvalQuestionOut
from app.schemas.feedback import (
    FeedbackCaseEvalQuestionRequest,
    FeedbackCaseOut,
    FeedbackCaseRegressionRequest,
    FeedbackCaseTransition,
    FeedbackCaseUpdate,
)
from app.services import feedback_case_service
from app.services.feedback_case_service import InvalidFeedbackCaseTransition
from app.services.provider_connection_service import (
    ProviderConnectionConfigurationError,
    ProviderCredentialError,
)
from app.services.settings_service import get_effective_settings
from app.services.workspace_service import MANAGE_ROLES
from app.services.workspace_ai_policy import resolve_workspace_runtime_settings

from app.services.public_diagnostics import public_payload

router = APIRouter()
# Regression re-asks through the same engine as chat, without a conversation.
regression_engine = RagExecutionEngine()

_VALIDATION_CODES = frozenset(
    {
        "invalid_category",
        "assignee_not_eligible",
        "linked_version_not_in_workspace",
        "invalid_idempotency_key",
        "invalid_regression_question",
    }
)
_CASE_ERROR_MESSAGES = {
    "invalid_transition": "受理单当前状态不能进入目标状态。",
    "linked_version_not_in_scope": "修复版本不属于原问题可用范围，或已被拒绝、替代。",
    "eval_target_mismatch": "目标知识库与修复文档或已关联的评测题不一致。",
    "regression_superseded": "受理单或资料已变化，本次结果未采用，请刷新后重新回归。",
    "regression_evidence_changed": "原回归依据不完整、已失效或被替代，请重新回归。",
    "evidence_incomplete": "未记录完整的回答回归依据，请重新回归。",
    "evidence_question_changed": "回归问题已变化，请重新回归。",
    "evidence_scope_changed": "原知识库范围已变化，请核对后重新回归。",
    "evidence_version_changed": "回归引用的版本已不再提供服务，请重新回归。",
    "evidence_superseded": "回归引用的制度已被后继制度替代，请重新回归。",
    "evidence_not_effective": "回归引用的制度尚未生效，请在生效后重新回归。",
    "evidence_expired": "回归引用的制度已过期，请更新依据后重新回归。",
    "regression_required": "回归尚未通过，不能标记为已解决。",
    "dismiss_reason_required": "驳回受理单必须填写原因。",
    "invalid_category": "不支持的问题类别。",
    "assignee_not_eligible": "负责人必须是该工作区的 owner/admin 或平台管理员。",
    "linked_version_not_in_workspace": "关联的文档版本不属于该工作区。",
    "invalid_idempotency_key": "Idempotency-Key 无效。",
    "regression_not_allowed": "已解决或已驳回的受理单不能再回归。",
    "regression_question_unavailable": "受理单没有可用于回归的原问题。",
    "regression_question_needs_completion": "被反馈的是追问，原话离开上下文无法单独回归。请先补全回归问题。",
    "invalid_regression_question": "回归问题不能为空，且不超过 2000 字。",
    "fix_link_required": "关联的修复文档已被删除，请重新关联修复版本后再回归。",
    "regression_scope_unavailable": "报告时的知识库已不可用，无法回归。",
    "idempotency_key_reused": "同一 Idempotency-Key 不能用于不同的目标状态。",
    "case_closed": "已解决或已驳回的受理单不能再修改类别、负责人、关联版本或回归问题。",
    "feedback_case_gone": "受理单在回归期间已被删除。",
}


def _case_error(exc: InvalidFeedbackCaseTransition) -> HTTPException:
    code = str(exc)
    http_status = (
        status.HTTP_422_UNPROCESSABLE_CONTENT
        if code in _VALIDATION_CODES
        else status.HTTP_409_CONFLICT
    )
    if exc.stale_reason:
        return api_error(
            http_status,
            code,
            _CASE_ERROR_MESSAGES.get(
                exc.stale_reason,
                _CASE_ERROR_MESSAGES.get(code, "原回归依据已失效，请重新回归。"),
            ),
            stale_reason=exc.stale_reason,
        )
    return api_error(http_status, code, _CASE_ERROR_MESSAGES.get(code, "受理单操作无效。"))


def _require_non_demo(user: User) -> None:
    if getattr(user, "is_demo", False):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "demo_capability_denied",
            "演示会话不能访问反馈受理。",
        )


async def _owned_kb_ids(db: AsyncSession, user_id: uuid.UUID, workspace_id: uuid.UUID) -> set[uuid.UUID]:
    rows = await db.scalars(
        select(Permission.knowledge_base_id)
        .join(KnowledgeBase, KnowledgeBase.id == Permission.knowledge_base_id)
        .where(
            Permission.user_id == user_id,
            Permission.level == "owner",
            KnowledgeBase.workspace_id == workspace_id,
        )
    )
    return set(rows)


async def _workspace_view(
    db: AsyncSession, workspace_id: uuid.UUID, user: User
) -> tuple[str, set[uuid.UUID]]:
    """Who the caller is for this workspace's queue: a handler (workspace
    owner/admin or platform admin) or a read-only knowledge-base owner."""

    _require_non_demo(user)
    if user.role == "admin":
        return "handler", set()
    member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace_id,
            WorkspaceMember.user_id == user.id,
        )
    )
    if member is not None and member.role in MANAGE_ROLES:
        return "handler", set()
    owned = await _owned_kb_ids(db, user.id, workspace_id) if member is not None else set()
    if not owned:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "feedback_case_access_denied",
            "只有工作区 owner/admin、平台管理员或相关知识库的 owner 可以查看反馈受理。",
        )
    return "kb_owner", owned


def _case_scope(case: FeedbackCase) -> set[uuid.UUID]:
    scope: set[uuid.UUID] = set()
    if case.knowledge_base_id is not None:
        scope.add(case.knowledge_base_id)
    for value in case.scope_knowledge_base_ids or []:
        try:
            scope.add(uuid.UUID(str(value)))
        except (ValueError, TypeError):
            continue
    return scope


async def _load_case(db: AsyncSession, case_id: uuid.UUID, user: User) -> tuple[FeedbackCase, str]:
    """Load a case the caller may see. Cases of other workspaces are 404 so
    ids stay non-enumerable."""

    _require_non_demo(user)
    case = await db.get(FeedbackCase, case_id)
    if case is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feedback case not found")
    if user.role == "admin":
        return case, "handler"
    member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == case.workspace_id,
            WorkspaceMember.user_id == user.id,
        )
    )
    if member is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feedback case not found")
    if member.role in MANAGE_ROLES:
        return case, "handler"
    owned = await _owned_kb_ids(db, user.id, case.workspace_id)
    if owned & _case_scope(case):
        return case, "kb_owner"
    raise api_error(
        status.HTTP_403_FORBIDDEN,
        "feedback_case_access_denied",
        "只有工作区 owner/admin、平台管理员或相关知识库的 owner 可以查看该受理单。",
    )


async def _load_handler_case(db: AsyncSession, case_id: uuid.UUID, user: User, *, lock=True) -> FeedbackCase:
    case, role = await _load_case(db, case_id, user)
    if role != "handler":
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "feedback_case_handler_required",
            "知识库 owner 只能查看受理单，处理需要工作区 owner/admin 或平台管理员。",
        )
    if lock and isinstance(db, AsyncSession):
        await db.refresh(case, with_for_update=True)
    return case


def regression_request_key(case_id: uuid.UUID) -> str:
    """Cost-ledger request id for one regression run. ``model_cost_entries.
    request_id`` holds 128 characters; the actor is attributed separately."""

    return f"feedback-regression:{case_id}:{uuid.uuid4()}"


def _out(case: FeedbackCase, role: str) -> FeedbackCaseOut:
    return FeedbackCaseOut.model_validate(case).model_copy(update={"viewer_role": role})


@router.get("/workspaces/{workspace_id}/feedback-cases", response_model=list[FeedbackCaseOut])
async def list_feedback_cases(
    workspace_id: uuid.UUID,
    case_status: str | None = Query(default=None, alias="status"),
    category: str | None = None,
    assignee_id: uuid.UUID | None = None,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[FeedbackCaseOut]:
    role, owned = await _workspace_view(db, workspace_id, user)
    stmt = select(FeedbackCase).where(FeedbackCase.workspace_id == workspace_id)
    if case_status:
        stmt = stmt.where(FeedbackCase.status == case_status)
    if category is not None:
        stmt = stmt.where(FeedbackCase.category == category)
    if assignee_id is not None:
        stmt = stmt.where(FeedbackCase.assignee_id == assignee_id)
    if role == "kb_owner":
        owned_ids = sorted(str(kb_id) for kb_id in owned)
        stmt = stmt.where(
            FeedbackCase.knowledge_base_id.in_(list(owned))
            | FeedbackCase.scope_knowledge_base_ids.has_any(cast(array(owned_ids), ARRAY(Text)))
        )
    rows = await db.scalars(
        stmt.order_by(FeedbackCase.created_at.desc(), FeedbackCase.id.desc()).offset(offset).limit(limit)
    )
    return await _with_link_targets(db, list(rows), role)


async def _with_link_targets(db, cases, role):
    # A fix can target a document the original answer never cited.
    items = [_out(case, role) for case in cases]
    if role != "handler":
        return items
    for model, field, target in (
        (Document, "linked_document_id", "linked_document_knowledge_base_id"),
        (EvalQuestion, "linked_eval_question_id", "linked_eval_knowledge_base_id"),
    ):
        ids = {getattr(item, field) for item in items} - {None}
        if ids:
            mapping = dict((await db.execute(select(model.id, model.knowledge_base_id)
                                            .where(model.id.in_(ids)))).all())
            for item in items:
                setattr(item, target, mapping.get(getattr(item, field)))
    return items


@router.get("/feedback-cases/{case_id}", response_model=FeedbackCaseOut)
async def get_feedback_case(
    case_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FeedbackCaseOut:
    case, role = await _load_case(db, case_id, user)
    return (await _with_link_targets(db, [case], role))[0]


@router.get("/feedback-cases/{case_id}/trace", response_model=MessageTraceOut)
async def get_feedback_case_trace(
    case_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MessageTraceOut:
    """G-11: a handler reads the reported answer's trace through the case,
    without access to the reporter's conversation."""

    case = await _load_handler_case(db, case_id, user, lock=False)
    trace = (
        await db.scalar(select(MessageTrace).where(MessageTrace.message_id == case.message_id))
        if case.message_id is not None else None
    )
    if trace is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "message_trace_not_found", "这条回答没有可查看的执行记录。")
    out = MessageTraceOut.model_validate(trace)
    if user.role == "admin":
        return out
    body = public_payload(out.trace)
    body.pop("calls", None)
    return out.model_copy(update={"trace": body})


@router.patch("/feedback-cases/{case_id}", response_model=FeedbackCaseOut)
async def update_feedback_case(
    case_id: uuid.UUID,
    payload: FeedbackCaseUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FeedbackCaseOut:
    case = await _load_handler_case(db, case_id, user)
    fields = {name: getattr(payload, name) for name in payload.model_fields_set}
    if fields.get("linked_document_version_id"):
        kb_id = await db.scalar(select(Document.knowledge_base_id).join(DocumentVersion, DocumentVersion.document_id == Document.id).where(
            DocumentVersion.id == fields["linked_document_version_id"]))
        if kb_id is None or kb_id not in _case_scope(case):
            raise _case_error(InvalidFeedbackCaseTransition("linked_version_not_in_scope"))
        await require_kb_permission(kb_id, user, db)
    try:
        updated = await feedback_case_service.update_case(
            db, case, actor_id=user.id, fields=fields
        )
    except InvalidFeedbackCaseTransition as exc:
        raise _case_error(exc) from exc
    return (await _with_link_targets(db, [updated], "handler"))[0]


@router.post("/feedback-cases/{case_id}/transition", response_model=FeedbackCaseOut)
async def transition_feedback_case(
    case_id: uuid.UUID,
    payload: FeedbackCaseTransition,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", max_length=200)],
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FeedbackCaseOut:
    case = await _load_handler_case(db, case_id, user)
    try:
        updated = await feedback_case_service.transition_case(
            db,
            case,
            to_status=payload.status,
            actor_id=user.id,
            idempotency_key=idempotency_key,
            reason=payload.reason,
            user_visible_reply=payload.user_visible_reply,
        )
    except InvalidFeedbackCaseTransition as exc:
        raise _case_error(exc) from exc
    return (await _with_link_targets(db, [updated], "handler"))[0]


@router.post("/feedback-cases/{case_id}/regression", response_model=FeedbackCaseOut)
async def run_feedback_case_regression(
    case_id: uuid.UUID,
    payload: FeedbackCaseRegressionRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> FeedbackCaseOut:
    case = await _load_handler_case(db, case_id, user)
    if case.status not in feedback_case_service.REGRESSION_ALLOWED_STATUSES:
        raise _case_error(InvalidFeedbackCaseTransition("regression_not_allowed"))
    scope = await feedback_case_service.regression_scope(db, case)
    if not scope:
        raise _case_error(InvalidFeedbackCaseTransition("regression_scope_unavailable"))
    # A workspace role is not a cost grant: the handler needs the same KB
    # read + AI-consume capability as retrieval debugging and evaluation.
    for kb_id in scope:
        await require_kb_ai_consume(kb_id, user, db)
    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.commit()
    try:
        await preflight_user_budget(db, user.id)
    except UserBudgetExceededError as exc:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            exc.code,
            "今日个人模型额度已用尽，暂不能运行回归。",
        ) from exc
    try:
        runtime_settings, budget_state = await resolve_workspace_runtime_settings(
            db, case.workspace_id, await get_effective_settings(db)
        )
    except ProviderConnectionConfigurationError as exc:
        await _rollback_active_transaction(db)
        raise _provider_configuration_error(exc) from exc
    except ProviderCredentialError as exc:
        await _rollback_active_transaction(db)
        raise _provider_credential_error(exc) from exc
    except ModelPricingConfigurationError as exc:
        await _rollback_active_transaction(db)
        raise _pricing_configuration_error(exc) from exc
    if budget_state["state"] in {"circuit_open", "fallback_unavailable"}:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "workspace_budget_circuit_open",
            "工作区模型预算当前不可用于回归。",
        )
    regression_key = regression_request_key(case.id)
    attribution_token = set_cost_attribution(
        CostAttribution(
            workspace_id=case.workspace_id,
            user_id=user.id,
            request_id=regression_key,
            logical_request_key=regression_key,
        )
    )
    try:
        updated = await feedback_case_service.run_case_regression(
            db,
            case,
            mode=payload.mode,
            runtime_settings=runtime_settings,
            engine=regression_engine,
            actor_id=user.id,
        )
    except InvalidFeedbackCaseTransition as exc:
        raise _case_error(exc) from exc
    except ModelBudgetExceededError as exc:
        await _rollback_active_transaction(db)
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": exc.code, "budget_date": exc.budget_date, "message": str(exc)},
        ) from exc
    except ProviderConnectionConfigurationError as exc:
        await _rollback_active_transaction(db)
        raise _provider_configuration_error(exc) from exc
    except ProviderCredentialError as exc:
        await _rollback_active_transaction(db)
        raise _provider_credential_error(exc) from exc
    except ModelPricingConfigurationError as exc:
        await _rollback_active_transaction(db)
        raise _pricing_configuration_error(exc) from exc
    finally:
        reset_cost_attribution(attribution_token)
    return (await _with_link_targets(db, [updated], "handler"))[0]


@router.post(
    "/feedback-cases/{case_id}/eval-question",
    response_model=EvalQuestionOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_feedback_case_eval_question(
    case_id: uuid.UUID,
    payload: FeedbackCaseEvalQuestionRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> EvalQuestionOut:
    case = await _load_handler_case(db, case_id, user)
    scope = _case_scope(case)
    kb_id = payload.knowledge_base_id
    if kb_id is None:
        if case.knowledge_base_id is not None:
            kb_id = case.knowledge_base_id
        elif len(scope) == 1:
            kb_id = next(iter(scope))
        else:
            raise api_error(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                "knowledge_base_required",
                "该受理单涉及多个知识库，请指定评测问题所属的知识库。",
            )
    if kb_id not in scope:
        raise api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "knowledge_base_not_in_scope",
            "评测问题只能加入报告时涉及的知识库。",
        )
    await require_kb_permission(kb_id, user, db, levels=("write", "owner"))
    try:
        question = await feedback_case_service.create_eval_question_for_case(
            db, case, knowledge_base_id=kb_id, actor_id=user.id
        )
    except InvalidFeedbackCaseTransition as exc:
        raise _case_error(exc) from exc
    return EvalQuestionOut.model_validate(question)

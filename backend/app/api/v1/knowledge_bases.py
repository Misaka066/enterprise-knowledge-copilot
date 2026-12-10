import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import delete, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db
from app.deps import accessible_kb_ids, get_current_user, require_kb_permission
from app.models.conversation import (
    Citation,
    Conversation,
    ConversationKnowledgeBase,
    Message,
)
from app.models.agent import AgentRun, ExternalWriteOperation
from app.models.document import Document, DocumentVersion
from app.models.eval import EvalQuestion, EvalRun
from app.models.feedback import Feedback
from app.models.graph import Entity, EntityMention, Relation
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.service_ticket import ServiceTicket
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.knowledge_base import (
    KnowledgeBaseCreate,
    KnowledgeBaseOut,
    KnowledgeBaseUpdate,
    PermissionGrant,
    PermissionOut,
    ReparseAllOut,
)
from app.services.document_service import (
    PUBLISH_POLICIES,
    delete_document_with_dependencies,
    delete_uploaded_files,
    reparse_document,
)
from app.services.audit_service import record_audit_log
from app.services.permission_service import grant_kb_permission
from app.services.graph_job_service import (
    GraphJobEnqueueError,
    create_and_enqueue_graph_job,
)
from app.services.workspace_service import get_or_create_personal_workspace, require_workspace_role
from app.api_errors import allowlist_error_detail, api_error
from app.ingestion.redaction import AllowlistError, RedactionAllowlist, normalize_allowlist
from app.services.settings_service import get_feature_flags
from app.services.demo_scope import resolve_demo_scope
from app.services.demo_service import is_demo_knowledge_base
from app.observability.budget import UserBudgetExceededError, preflight_user_budget

router = APIRouter()

# AgentRun.status 中尚未结束的状态；删除 KB 会级联清掉这些任务的全部记录。
AGENT_RUN_ACTIVE_STATUSES = ("pending", "planning", "running", "awaiting_approval")
# ExternalWriteOperation.status 中尚未确认结果的状态；删除后将失去对账依据。
EXTERNAL_WRITE_UNSETTLED_STATUSES = ("prepared", "inflight", "indeterminate")


async def _deletion_impact(db: AsyncSession, kb_id: uuid.UUID) -> dict[str, int]:
    scoped_conversation_ids = select(
        ConversationKnowledgeBase.conversation_id
    ).where(ConversationKnowledgeBase.knowledge_base_id == kb_id)
    conversation_filter = or_(
        Conversation.knowledge_base_id == kb_id,
        Conversation.id.in_(scoped_conversation_ids),
    )
    kb_run_ids = select(AgentRun.id).where(AgentRun.knowledge_base_id == kb_id)

    async def _count(stmt) -> int:
        return int(await db.scalar(stmt) or 0)

    return {
        "documents": await _count(
            select(func.count()).select_from(Document).where(
                Document.knowledge_base_id == kb_id
            )
        ),
        "conversations": await _count(
            select(func.count()).select_from(Conversation).where(conversation_filter)
        ),
        "agent_runs": await _count(
            select(func.count()).select_from(AgentRun).where(
                AgentRun.knowledge_base_id == kb_id
            )
        ),
        "active_agent_runs": await _count(
            select(func.count()).select_from(AgentRun).where(
                AgentRun.knowledge_base_id == kb_id,
                AgentRun.status.in_(AGENT_RUN_ACTIVE_STATUSES),
            )
        ),
        "service_tickets": await _count(
            select(func.count()).select_from(ServiceTicket).where(
                ServiceTicket.knowledge_base_id == kb_id
            )
        ),
        "unreconciled_external_writes": await _count(
            select(func.count()).select_from(ExternalWriteOperation).where(
                ExternalWriteOperation.agent_run_id.in_(kb_run_ids),
                ExternalWriteOperation.status.in_(EXTERNAL_WRITE_UNSETTLED_STATUSES),
            )
        ),
    }


def _knowledge_base_out_stmt(user: User):
    workspace_name = (
        select(Workspace.name)
        .where(Workspace.id == KnowledgeBase.workspace_id)
        .correlate(KnowledgeBase)
        .scalar_subquery()
    )
    document_count = (
        select(func.count(Document.id))
        .where(Document.knowledge_base_id == KnowledgeBase.id)
        .correlate(KnowledgeBase)
        .scalar_subquery()
    )
    permission_level = literal("owner") if user.role == "admin" else (
        select(Permission.level)
        .where(
            Permission.knowledge_base_id == KnowledgeBase.id,
            Permission.user_id == user.id,
        )
        .correlate(KnowledgeBase)
        .scalar_subquery()
    )
    return select(
        KnowledgeBase,
        workspace_name.label("workspace_name"),
        document_count.label("document_count"),
        permission_level.label("current_user_permission"),
    )


def _knowledge_base_out(
    row, *, is_admin: bool, is_demo: bool, enable_graphrag: bool
) -> KnowledgeBaseOut:
    kb, workspace_name, document_count, permission = row
    effective_permission = "owner" if is_admin else permission
    enabled_tools = [] if is_demo else ["retrieval_debug", "evaluation"]
    if not is_demo and enable_graphrag:
        enabled_tools.append("graph")
    return KnowledgeBaseOut(
        id=kb.id,
        workspace_id=kb.workspace_id,
        name=kb.name,
        description=kb.description,
        # Model configuration belongs to platform administration. Keeping the
        # field blank preserves the existing response shape for clients while
        # preventing regular users from discovering internal model IDs.
        embedding_model=kb.embedding_model if is_admin else "",
        status=kb.status,
        publish_policy=(
            getattr(kb, "publish_policy", None)
            if getattr(kb, "publish_policy", None) in PUBLISH_POLICIES
            else "auto"
        ),
        created_at=kb.created_at,
        updated_at=kb.updated_at,
        workspace_name=workspace_name,
        document_count=int(document_count or 0),
        current_user_permission=effective_permission,
        enabled_tools=enabled_tools,
        can_manage_members=is_admin or effective_permission == "owner",
        redaction_allowlist=(
            normalize_allowlist(getattr(kb, "redaction_allowlist", None), strict=False)
            if is_admin or effective_permission == "owner"
            else {}
        ),
    )


def _require_non_demo_for_graph(user: User) -> None:
    """Graph data is outside the deliberately narrow Demo capability allowlist."""

    if getattr(user, "is_demo", False):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "demo_capability_denied",
            "演示会话不能访问知识图谱。",
        )


async def _get_knowledge_base_out(
    db: AsyncSession, kb_id: uuid.UUID, user: User
) -> KnowledgeBaseOut | None:
    row = (await db.execute(
        _knowledge_base_out_stmt(user).where(KnowledgeBase.id == kb_id)
    )).one_or_none()
    flags = await get_feature_flags(db)
    return _knowledge_base_out(
        row,
        is_admin=user.role == "admin",
        is_demo=getattr(user, "is_demo", False),
        enable_graphrag=flags["enable_graphrag"],
    ) if row else None


@router.get("", response_model=list[KnowledgeBaseOut])
async def list_kbs(
    q: Annotated[str | None, Query(max_length=200)] = None,
    workspace_id: uuid.UUID | None = None,
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int | None = None,
    offset: int = 0,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[KnowledgeBaseOut]:
    allowed = await accessible_kb_ids(user, db)
    flags = await get_feature_flags(db)
    stmt = _knowledge_base_out_stmt(user).where(
        KnowledgeBase.workspace_id.in_(select(Workspace.id).where(Workspace.workspace_type != "evaluation"))
    )
    if allowed is not None:
        stmt = stmt.where(KnowledgeBase.id.in_(allowed))
    if q and q.strip():
        # finding-19: cap ilike input to prevent cheap CPU/IO DoS via huge
        # wildcard scans on un-indexed name column.
        stmt = stmt.where(KnowledgeBase.name.ilike(f"%{q.strip()[:200]}%"))
    if workspace_id is not None:
        stmt = stmt.where(KnowledgeBase.workspace_id == workspace_id)
    if status_filter:
        stmt = stmt.where(KnowledgeBase.status == status_filter)
    stmt = stmt.order_by(KnowledgeBase.updated_at.desc(), KnowledgeBase.created_at.desc())
    if limit is not None:
        stmt = stmt.limit(max(1, min(limit, 100)))
    if offset:
        stmt = stmt.offset(max(0, offset))
    rows = (await db.execute(stmt)).all()
    return [
        _knowledge_base_out(
            row,
            is_admin=user.role == "admin",
            is_demo=getattr(user, "is_demo", False),
            enable_graphrag=flags["enable_graphrag"],
        )
        for row in rows
    ]


@router.post("", response_model=KnowledgeBaseOut, status_code=status.HTTP_201_CREATED)
async def create_kb(
    payload: KnowledgeBaseCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeBaseOut:
    if getattr(user, "is_demo", False):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "demo_capability_denied",
            "演示会话不能创建知识库。",
        )
    if payload.workspace_id:
        if user.role != "admin":
            await require_workspace_role(db, payload.workspace_id, user.id, ("owner", "admin", "member"))
        workspace_id = payload.workspace_id
    else:
        workspace_id = (await get_or_create_personal_workspace(db, user.id)).id
    kb = KnowledgeBase(
        workspace_id=workspace_id,
        name=payload.name,
        description=payload.description,
        embedding_model=payload.embedding_model,
    )
    db.add(kb)
    await db.flush()
    # 创建者获得 owner 权限
    db.add(
        Permission(
            user_id=user.id,
            knowledge_base_id=kb.id,
            level="owner",
            can_consume_ai=True,
        )
    )
    await db.commit()
    await db.refresh(kb)
    result = await _get_knowledge_base_out(db, kb.id, user)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="KB not found")
    return result


@router.get("/{kb_id}", response_model=KnowledgeBaseOut)
async def get_kb(
    kb_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeBaseOut:
    await require_kb_permission(kb_id, user, db)
    kb = await _get_knowledge_base_out(db, kb_id, user)
    if kb is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="KB not found")
    return kb


@router.patch("/{kb_id}", response_model=KnowledgeBaseOut)
async def update_kb(
    kb_id: uuid.UUID,
    payload: KnowledgeBaseUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeBaseOut:
    await require_kb_permission(kb_id, user, db, levels=("write", "owner"))
    kb = (
        await db.get(KnowledgeBase, kb_id, with_for_update=True)
        if isinstance(db, AsyncSession)
        else await db.get(KnowledgeBase, kb_id)
    )
    if kb is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="KB not found")
    # finding-09: 演示 KB 的名称/描述/embedding_model 由 bootstrap 维护，禁止在
    # 页面上改名或归档，避免演示数据与外部引用不一致。
    if is_demo_knowledge_base(kb):
        raise api_error(
            status.HTTP_409_CONFLICT,
            "demo_kb_protected",
            "演示知识库由系统维护，不能修改。",
        )
    changes = payload.model_dump(exclude_unset=True)
    if changes.get("publish_policy", "auto") is None:
        raise api_error(
            status.HTTP_400_BAD_REQUEST,
            "invalid_publish_policy",
            "发布策略必须是 auto 或 review。",
        )
    if "publish_policy" in changes or "redaction_allowlist" in changes:
        # Who may serve users, and which contact details stay verbatim, are
        # ownership decisions; editors keep name and description.
        await require_kb_permission(kb_id, user, db, levels=("owner",))
    if "redaction_allowlist" in changes:
        try:
            changes["redaction_allowlist"] = normalize_allowlist(changes["redaction_allowlist"] or {})
        except AllowlistError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=allowlist_error_detail(exc),
            ) from exc
    for field, value in changes.items():
        setattr(kb, field, value)
    if "redaction_allowlist" in changes:
        allowlist = changes["redaction_allowlist"]
        # Counts and a digest only: the entries are on the knowledge base itself.
        await record_audit_log(
            db,
            actor_id=user.id,
            action="knowledge_base.redaction_allowlist",
            resource_type="knowledge_base",
            resource_id=kb.id,
            metadata={
                "counts": {key: len(values) for key, values in allowlist.items()},
                "allowlist_sha256": RedactionAllowlist.from_mappings(allowlist).digest(),
            },
            commit=False,
        )
    if "publish_policy" in changes:
        await record_audit_log(
            db,
            actor_id=user.id,
            action="knowledge_base.publish_policy",
            resource_type="knowledge_base",
            resource_id=kb.id,
            metadata={"publish_policy": changes["publish_policy"]},
            commit=False,
        )
    await db.commit()
    await db.refresh(kb)
    result = await _get_knowledge_base_out(db, kb.id, user)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="KB not found")
    return result


REPARSE_ALL_MAX_DOCUMENTS = 200


@router.post("/{kb_id}/reparse-all", response_model=ReparseAllOut)
async def reparse_all_documents(
    kb_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> ReparseAllOut:
    """Re-parse every served document, e.g. after the redaction allowlist changed (Q-01).

    Each document gets a new version through the normal re-parse path, so the
    knowledge base's publish policy decides whether it serves right away.
    """

    await require_kb_permission(kb_id, user, db, levels=("owner",))
    kb = await db.get(KnowledgeBase, kb_id)
    if kb is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="KB not found")
    if is_demo_knowledge_base(kb):
        raise api_error(status.HTTP_409_CONFLICT, "demo_kb_protected", "演示知识库由系统维护，不能修改。")
    documents = list(
        await db.scalars(
            select(Document)
            .where(Document.knowledge_base_id == kb_id, Document.current_version_id.is_not(None))
            .order_by(Document.created_at.asc())
        )
    )
    if len(documents) > REPARSE_ALL_MAX_DOCUMENTS:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "reparse_all_too_many_documents",
            f"知识库里在用的文档超过 {REPARSE_ALL_MAX_DOCUMENTS} 份，请逐个重新解析。",
        )
    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.commit()
    try:
        await preflight_user_budget(db, user.id)
    except UserBudgetExceededError as exc:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            exc.code,
            "今日个人模型额度已用尽，暂不能启动新的处理任务。",
        ) from exc
    job_ids: list[uuid.UUID] = []
    skipped = 0
    for document in documents:
        current = await db.get(DocumentVersion, document.current_version_id)
        try:
            job = await reparse_document(
                db,
                document,
                parser_profile=(current.parser_profile if current is not None else None) or "auto",
                actor_id=user.id,
            )
        except (RuntimeError, ValueError):
            await db.rollback()
            skipped += 1
            continue
        job_ids.append(job.id)
    return ReparseAllOut(queued=len(job_ids), skipped=skipped, job_ids=job_ids)


@router.get("/{kb_id}/deletion-impact")
async def get_deletion_impact(
    kb_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    await require_kb_permission(kb_id, user, db, levels=("owner",))
    kb = await db.get(KnowledgeBase, kb_id)
    if kb is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="KB not found")
    return {"knowledge_base_id": str(kb_id), **await _deletion_impact(db, kb_id)}


@router.delete("/{kb_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_kb(
    kb_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    await require_kb_permission(kb_id, user, db, levels=("owner",))
    # REV-106: 与 update_kb 一致加行锁，避免并发 update 与 delete 之间产生
    # 中间态（update 拿锁后改 demo 标志，delete 读到旧值绕过保护）。
    kb = (
        await db.get(KnowledgeBase, kb_id, with_for_update=True)
        if isinstance(db, AsyncSession)
        else await db.get(KnowledgeBase, kb_id)
    )
    if kb is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="KB not found")
    # finding-09: demo KB 是系统维护的只读演示数据，删除会级联清空文档/会话，
    # 破坏演示体验；bootstrap 重建会更换 UUID 使外部引用断裂。禁止页面上删除。
    if is_demo_knowledge_base(kb):
        raise api_error(
            status.HTTP_409_CONFLICT,
            "demo_kb_protected",
            "演示知识库由系统维护，不能删除。",
        )
    impact = await _deletion_impact(db, kb_id)
    if impact["active_agent_runs"] > 0:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "knowledge_base_active_agent_runs",
            f"该知识库还有 {impact['active_agent_runs']} 个进行中或待审批的任务，"
            "请先完成、拒绝或取消这些任务后再删除。",
        )
    if impact["unreconciled_external_writes"] > 0:
        raise api_error(
            status.HTTP_409_CONFLICT,
            "knowledge_base_unreconciled_external_writes",
            f"该知识库存在 {impact['unreconciled_external_writes']} 条尚未完成对账的外部写入记录，"
            "请先完成对账后再删除。",
        )
    documents = list(
        await db.scalars(select(Document).where(Document.knowledge_base_id == kb_id))
    )
    file_paths: list[str] = []
    for document in documents:
        file_paths.extend(
            await delete_document_with_dependencies(db, document, actor_id=user.id)
        )

    scoped_conversation_ids = select(
        ConversationKnowledgeBase.conversation_id
    ).where(ConversationKnowledgeBase.knowledge_base_id == kb_id)
    conversation_ids = select(Conversation.id).where(
        or_(
            Conversation.knowledge_base_id == kb_id,
            Conversation.id.in_(scoped_conversation_ids),
        )
    )
    message_ids = select(Message.id).where(Message.conversation_id.in_(conversation_ids))
    entity_ids = select(Entity.id).where(Entity.knowledge_base_id == kb_id)

    await db.execute(delete(Feedback).where(Feedback.message_id.in_(message_ids)))
    await db.execute(delete(Citation).where(Citation.message_id.in_(message_ids)))
    await db.execute(delete(Message).where(Message.conversation_id.in_(conversation_ids)))
    await db.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
    await db.execute(delete(EvalQuestion).where(EvalQuestion.knowledge_base_id == kb_id))
    await db.execute(delete(EvalRun).where(EvalRun.knowledge_base_id == kb_id))
    if isinstance(db, AsyncSession):
        from app.models.evaluation_platform import (EvaluationTask, EvaluationReview, EvaluationIssue,
            EvaluationSamplingPolicy, EvaluationSample, EvaluationExperiment, EvaluationPromptRevision)
        task_ids = select(EvaluationTask.id).where(EvaluationTask.knowledge_base_id == kb_id)
        await db.execute(delete(EvaluationReview).where(EvaluationReview.task_id.in_(task_ids)))
        await db.execute(delete(EvaluationIssue).where(EvaluationIssue.knowledge_base_id == kb_id))
        await db.execute(delete(EvaluationSamplingPolicy).where(EvaluationSamplingPolicy.knowledge_base_id == kb_id))
        await db.execute(delete(EvaluationSample).where(EvaluationSample.knowledge_base_id == kb_id))
        await db.execute(update(EvaluationTask).where(EvaluationTask.knowledge_base_id == kb_id).values(experiment_id=None))
        await db.execute(delete(EvaluationExperiment).where(EvaluationExperiment.knowledge_base_id == kb_id))
        await db.execute(delete(EvaluationPromptRevision).where(EvaluationPromptRevision.knowledge_base_id == kb_id))
        await db.execute(update(EvaluationTask).where(EvaluationTask.knowledge_base_id == kb_id).values(
            results=[], config={}, summary={}, status="input_unavailable", error="input_unavailable",
            dataset_version_id=None, snapshot_id=None,
            execution_token=EvaluationTask.execution_token + 1))
    await db.execute(delete(EntityMention).where(EntityMention.entity_id.in_(entity_ids)))
    await db.execute(delete(Relation).where(Relation.knowledge_base_id == kb_id))
    await db.execute(delete(Entity).where(Entity.knowledge_base_id == kb_id))
    await db.execute(delete(Permission).where(Permission.knowledge_base_id == kb_id))
    await record_audit_log(
        db,
        actor_id=user.id,
        action="knowledge_base.deleted",
        resource_type="knowledge_base",
        resource_id=kb_id,
        metadata={"name": kb.name, **impact},
        commit=False,
    )
    await db.delete(kb)
    await db.commit()
    delete_uploaded_files(file_paths)


@router.post("/{kb_id}/permissions", status_code=status.HTTP_201_CREATED)
async def grant_permission(
    kb_id: uuid.UUID,
    payload: PermissionGrant,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    # finding-13: the grant workflow is centralised in permission_service so
    # handlers stay thin. ACL/lock/membership/owner-count/upsert/audit live
    # in one place and can be reused by future handlers (e.g. workspace
    # ownership transfer) without re-implementing the pattern.
    result = await grant_kb_permission(
        db,
        kb_id=kb_id,
        target_user_id=payload.user_id,
        level=payload.level,
        can_consume_ai=payload.can_consume_ai,
        actor=user,
    )
    return {"status": "granted", **result}


@router.get("/{kb_id}/permissions", response_model=list[PermissionOut])
async def list_permissions(
    kb_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> list[PermissionOut]:
    await require_kb_permission(kb_id, user, db, levels=("owner",))
    result = await db.execute(
        select(Permission, User)
        .join(User, User.id == Permission.user_id)
        .where(Permission.knowledge_base_id == kb_id)
        .order_by(User.email.asc())
    )
    return [
        PermissionOut(
            user_id=target.id,
            email=target.email,
            display_name=target.display_name,
            role=target.role,
            level=permission.level,
            can_consume_ai=bool(getattr(permission, "can_consume_ai", False)),
        )
        for permission, target in result.all()
    ]


@router.get("/{kb_id}/graph")
async def get_graph_stats(
    kb_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    _require_non_demo_for_graph(user)
    await require_kb_permission(kb_id, user, db)
    entity_count = await db.scalar(
        select(func.count()).select_from(Entity).where(Entity.knowledge_base_id == kb_id)
    )
    relation_count = await db.scalar(
        select(func.count()).select_from(Relation).where(Relation.knowledge_base_id == kb_id)
    )
    return {
        "knowledge_base_id": str(kb_id),
        "entities": int(entity_count or 0),
        "relations": int(relation_count or 0),
    }


@router.post("/{kb_id}/graph/build", status_code=status.HTTP_202_ACCEPTED)
async def build_graph_endpoint(
    kb_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    _require_non_demo_for_graph(user)
    await require_kb_permission(kb_id, user, db, levels=("write", "owner"))
    if isinstance(db, AsyncSession) and db.in_transaction():
        await db.commit()
    try:
        await preflight_user_budget(db, user.id)
    except UserBudgetExceededError as exc:
        raise api_error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            exc.code,
            "今日个人模型额度已用尽，暂不能启动图谱构建。",
        ) from exc
    kb = await db.get(KnowledgeBase, kb_id)
    if kb is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="KB not found")
    try:
        job, created = await create_and_enqueue_graph_job(
            db,
            kb_id,
            initiating_user_id=user.id,
            allow_user_budget_overdraft=True,
        )
    except GraphJobEnqueueError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Failed to enqueue graph build",
        ) from exc
    return {
        "status": "queued" if created else "already_queued",
        "knowledge_base_id": str(kb_id),
        "job_id": str(job.id),
    }


@router.delete(
    "/{kb_id}/permissions/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_permission(
    kb_id: uuid.UUID,
    user_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    kb = (
        await db.get(KnowledgeBase, kb_id, with_for_update=True)
        if isinstance(db, AsyncSession)
        else await db.get(KnowledgeBase, kb_id)
    )
    if isinstance(db, AsyncSession) and kb is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge base not found")
    await require_kb_permission(kb_id, user, db, levels=("owner",))
    permission_stmt = select(Permission).where(
        Permission.user_id == user_id,
        Permission.knowledge_base_id == kb_id,
    )
    if isinstance(db, AsyncSession):
        permission_stmt = permission_stmt.with_for_update()
    permission = await db.scalar(permission_stmt)
    if permission is None:
        raise api_error(
            status.HTTP_404_NOT_FOUND,
            "permission_not_found",
            "权限记录不存在。",
        )
    target_user = await db.get(User, user_id)
    if target_user is not None and getattr(target_user, "is_demo", False):
        scope = await resolve_demo_scope(db, target_user.id)
        if scope is not None and scope.knowledge_base_id == kb_id:
            raise api_error(
                status.HTTP_403_FORBIDDEN,
                "demo_capability_denied",
                "不能移除系统维护的演示知识库读权限。",
            )
    owner_count = await db.scalar(
        select(func.count()).select_from(Permission).where(
            Permission.knowledge_base_id == kb_id,
            Permission.level == "owner",
        )
    )
    if permission.level == "owner" and int(owner_count or 0) <= 1:
        raise api_error(
            status.HTTP_400_BAD_REQUEST,
            "last_owner_required",
            "知识库必须保留至少一名所有者。",
        )
    old_level = permission.level
    await db.delete(permission)
    await record_audit_log(
        db,
        actor_id=user.id,
        action="permission.revoke",
        resource_type="knowledge_base",
        resource_id=kb_id,
        metadata={"target_user_id": str(user_id), "old_level": old_level},
        commit=False,
    )
    await db.commit()

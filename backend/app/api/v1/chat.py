import contextlib
import json
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import api_error
from app.db import detached_session, get_db
from app.deps import AuthContext, accessible_kb_ids, get_auth_context, require_kb_permission
from app.models.chunk import Chunk
from app.models.conversation import (
    Citation,
    Conversation,
    ConversationKnowledgeBase,
    Message,
    MessageTrace,
)
from app.models.document import Document, DocumentVersion
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.models.workspace import Workspace
from app.rag.execution import RagExecutionEngine
from app.retrieval.applicability import possible_conflicts
from app.schemas.chat import (
    ChatRequest,
    CitationApplicabilityOut,
    CitationOut,
    ConversationOut,
    ConversationUpdate,
    KnowledgeBaseSummary,
    MessageOut,
    MessageTraceOut,
)
from app.schemas.feedback import FeedbackCaseReporterOut
from app.services import applicability_service, chat_service
from app.services.chat_turn_coordinator import (
    ChatTurnCoordinator,
    ChatTurnRequest,
    default_chat_turn_dependencies,
)
from app.services.chat_event_buffer import (
    InvalidLastEventId,
    StreamAccessDenied,
    StreamResumeUnavailable,
    chat_event_buffer,
    parse_last_event_id,
)
from app.services.feedback_case_service import cases_for_messages
from app.services.workspace_service import require_workspace_role
from app.services.demo_scope import resolve_demo_scope

router = APIRouter()
chat_turn_coordinator = ChatTurnCoordinator(default_chat_turn_dependencies(RagExecutionEngine()))


def _sse(payload: dict) -> str:
    event_id = payload.get("event_id")
    prefix = f"id: {event_id}\n" if event_id else ""
    return f"{prefix}data: {json.dumps(payload, ensure_ascii=False)}\n\n"


_ADMIN_ONLY_EXECUTION_KEYS = frozenset(
    {
        "latency_ms",
        "ttft_ms",
        "provider_ttft_ms",
        "provider_tpot_ms",
        "cost",
        "invocations",
        "failover_events",
        "failover_count",
        "stages",
        "model_calls",
        "call_limit",
        "calls_by_purpose",
        "corrections",
        "token_in",
        "token_out",
    }
)


def _sanitize_sse_event(payload: dict, *, include_admin_metrics: bool) -> dict:
    if include_admin_metrics or not isinstance(payload, dict):
        return payload
    cleaned = dict(payload)
    cleaned.pop("latency_ms", None)
    cleaned.pop("cost", None)
    execution = cleaned.get("execution")
    if isinstance(execution, dict):
        filtered_exec = {
            k: v for k, v in execution.items() if k not in _ADMIN_ONLY_EXECUTION_KEYS
        }
        if filtered_exec:
            cleaned["execution"] = filtered_exec
        else:
            cleaned.pop("execution", None)
    return cleaned


async def _encode_sse(
    events: AsyncIterator[dict],
    first_event: dict,
    *,
    include_admin_metrics: bool = True,
) -> AsyncIterator[str]:
    try:
        yield _sse(_sanitize_sse_event(first_event, include_admin_metrics=include_admin_metrics))
        async for event in events:
            yield _sse(_sanitize_sse_event(event, include_admin_metrics=include_admin_metrics))
    finally:
        await events.aclose()


def _stream_resume_error(exc: Exception) -> HTTPException:
    if isinstance(exc, InvalidLastEventId):
        return api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            exc.code,
            "Last-Event-ID 格式无效。",
        )
    if isinstance(exc, StreamAccessDenied):
        return api_error(
            status.HTTP_403_FORBIDDEN,
            exc.code,
            "无权恢复该流式响应。",
        )
    return api_error(
        status.HTTP_409_CONFLICT,
        StreamResumeUnavailable.code,
        "流式事件缓冲已不可用，请查询最终会话状态。",
    )


async def _streaming_response(
    events: AsyncIterator[dict],
    *,
    include_admin_metrics: bool = True,
) -> StreamingResponse:
    try:
        first_event = await anext(events)
    except StopAsyncIteration as exc:
        await events.aclose()
        raise _stream_resume_error(StreamResumeUnavailable()) from exc
    except (InvalidLastEventId, StreamAccessDenied, StreamResumeUnavailable) as exc:
        await events.aclose()
        raise _stream_resume_error(exc) from exc
    except BaseException:
        await events.aclose()
        raise
    return StreamingResponse(
        _encode_sse(events, first_event, include_admin_metrics=include_admin_metrics),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


async def _resume_buffered_stream(
    *,
    last_event_id: str,
    workspace_id: uuid.UUID,
    context: AuthContext,
) -> StreamingResponse:
    try:
        turn_id, sequence = parse_last_event_id(last_event_id)
    except InvalidLastEventId as exc:
        raise _stream_resume_error(exc) from exc
    events = chat_event_buffer.subscribe(
        turn_id=turn_id,
        after_sequence=sequence,
        user_id=context.user.id,
        workspace_id=workspace_id,
        demo_session_id=context.demo_session_id,
    )
    return await _streaming_response(
        events,
        include_admin_metrics=(context.user.role == "admin" and not context.is_demo),
    )


async def _require_workspace_access(
    workspace_id: uuid.UUID, user: User, db: AsyncSession
) -> Workspace:
    workspace = await db.get(Workspace, workspace_id)
    if workspace is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found")
    if getattr(user, "is_demo", False):
        scope = await resolve_demo_scope(db, user.id)
        if scope is None or scope.workspace_id != workspace_id:
            raise api_error(
                status.HTTP_403_FORBIDDEN,
                "workspace_access_denied",
                "演示会话只能访问演示工作区。",
            )
        return workspace
    if user.role != "admin":
        await require_workspace_role(db, workspace_id, user.id)
    return workspace


async def _resolve_new_scope(
    workspace_id: uuid.UUID,
    requested_ids: list[uuid.UUID] | None,
    user: User,
    db: AsyncSession,
) -> list[uuid.UUID]:
    await _require_workspace_access(workspace_id, user, db)
    requested = list(dict.fromkeys(requested_ids or []))
    if requested_ids is not None and not requested:
        raise api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "no_accessible_knowledge_bases",
            "至少选择一个知识库。",
        )

    stmt = select(KnowledgeBase.id).where(
        KnowledgeBase.workspace_id == workspace_id,
        KnowledgeBase.status == "active",
    )
    allowed = await accessible_kb_ids(user, db)
    if allowed is not None:
        stmt = stmt.where(KnowledgeBase.id.in_(allowed))
    if requested:
        stmt = stmt.where(KnowledgeBase.id.in_(requested))
    available = set(await db.scalars(stmt))
    if requested and available != set(requested):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "knowledge_base_access_denied",
            "选择的资料中包含不可用或无权访问的知识库。",
        )
    scope = requested if requested else sorted(available, key=str)
    if not scope:
        raise api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "no_accessible_knowledge_bases",
            "当前工作区没有可用于问答的知识库。",
        )
    return scope


async def _scope_for_turn(
    workspace_id: uuid.UUID,
    payload: ChatRequest,
    user: User,
    db: AsyncSession,
    demo_session_id: str | None = None,
) -> list[uuid.UUID]:
    if payload.conversation_id is None:
        return await _resolve_new_scope(workspace_id, payload.knowledge_base_ids, user, db)
    conversation = await db.get(Conversation, payload.conversation_id)
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    if conversation.workspace_id != workspace_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    return await chat_service.require_conversation_access(
        db, conversation, user, demo_session_id=demo_session_id
    )


async def _stream_turn(
    *,
    db: AsyncSession,
    workspace_id: uuid.UUID,
    kb_ids: list[uuid.UUID],
    user: User,
    payload: ChatRequest,
    context: AuthContext,
    last_event_id: str | None = None,
    idempotency_key: str | None = None,
    demo_session_id: str | None = None,
    demo_expires_at: datetime | None = None,
) -> StreamingResponse:
    # Authentication and scope checks are complete. The producer owns its own
    # session and needs a pool connection even to produce the first SSE event.
    if isinstance(db, AsyncSession):
        await db.close()
    if last_event_id:
        return await _resume_buffered_stream(
            last_event_id=last_event_id,
            workspace_id=workspace_id,
            context=context,
        )

    logical_request_key = (idempotency_key or "").strip() or None

    def source_factory(turn_id: uuid.UUID) -> AsyncIterator[dict]:
        async def source() -> AsyncIterator[dict]:
            async with detached_session(db) as producer_db:
                turn_stream = chat_turn_coordinator.stream_turn(
                    ChatTurnRequest(
                        db=producer_db,
                        kb_ids=kb_ids,
                        workspace_id=workspace_id,
                        user=user,
                        payload=payload,
                        turn_id=turn_id,
                        logical_request_key=logical_request_key or str(turn_id),
                        demo_session_id=demo_session_id,
                        demo_expires_at=demo_expires_at,
                    )
                )
                async with contextlib.aclosing(turn_stream):
                    async for event in turn_stream:
                        yield event

        return source()

    _, events = await chat_event_buffer.start(
        user_id=user.id,
        workspace_id=workspace_id,
        demo_session_id=demo_session_id,
        source_factory=source_factory,
        idempotency_key=idempotency_key,
    )
    return await _streaming_response(
        events,
        include_admin_metrics=(context.user.role == "admin" and not context.is_demo),
    )


@router.post("/knowledge-bases/{kb_id}/chat")
async def chat(
    kb_id: uuid.UUID,
    payload: ChatRequest,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", max_length=200)
    ] = None,
) -> StreamingResponse:
    user = context.user
    await require_kb_permission(kb_id, user, db)
    kb = await db.get(KnowledgeBase, kb_id)
    if kb is None or kb.workspace_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Knowledge base workspace not found",
        )
    if payload.knowledge_base_ids not in (None, [kb_id]):
        raise api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "conversation_scope_changed",
            "单知识库兼容接口不能修改资料范围。",
        )
    legacy_payload = payload.model_copy(update={"knowledge_base_ids": None})
    if payload.conversation_id is not None:
        conversation = await db.get(Conversation, payload.conversation_id)
        if conversation is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
            )
        scope = await chat_service.require_conversation_access(
            db, conversation, user, demo_session_id=context.demo_session_id
        )
        if scope != [kb_id]:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
            )
    return await _stream_turn(
        db=db,
        workspace_id=kb.workspace_id,
        kb_ids=[kb_id],
        user=user,
        payload=legacy_payload,
        context=context,
        last_event_id=last_event_id,
        idempotency_key=idempotency_key,
        demo_session_id=context.demo_session_id,
        demo_expires_at=context.expires_at if context.is_demo else None,
    )


@router.post("/workspaces/{workspace_id}/chat")
async def workspace_chat(
    workspace_id: uuid.UUID,
    payload: ChatRequest,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    idempotency_key: Annotated[
        str | None, Header(alias="Idempotency-Key", max_length=200)
    ] = None,
) -> StreamingResponse:
    user = context.user
    if last_event_id:
        await _require_workspace_access(workspace_id, user, db)
        if isinstance(db, AsyncSession):
            await db.close()
        return await _resume_buffered_stream(
            last_event_id=last_event_id,
            workspace_id=workspace_id,
            context=context,
        )
    scope = await _scope_for_turn(
        workspace_id, payload, user, db, demo_session_id=context.demo_session_id
    )
    return await _stream_turn(
        db=db,
        workspace_id=workspace_id,
        kb_ids=scope,
        user=user,
        payload=payload,
        context=context,
        idempotency_key=idempotency_key,
        demo_session_id=context.demo_session_id,
        demo_expires_at=context.expires_at if context.is_demo else None,
    )


@router.post("/assistant/turns/{turn_id}/cancel")
@router.post("/chat/turns/{turn_id}/cancel")
async def cancel_chat_turn(
    turn_id: uuid.UUID,
    context: AuthContext = Depends(get_auth_context),
) -> dict[str, str]:
    try:
        turn_status = await chat_event_buffer.cancel(
            turn_id=turn_id,
            user_id=context.user.id,
            demo_session_id=context.demo_session_id,
        )
    except (StreamAccessDenied, StreamResumeUnavailable) as exc:
        raise _stream_resume_error(exc) from exc
    return {"turn_id": str(turn_id), "status": turn_status}


async def _knowledge_base_summaries(
    db: AsyncSession, conversation_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[KnowledgeBaseSummary]]:
    summaries: dict[uuid.UUID, list[KnowledgeBaseSummary]] = defaultdict(list)
    if not conversation_ids:
        return summaries
    rows = (
        await db.execute(
            select(
                ConversationKnowledgeBase.conversation_id,
                KnowledgeBase.id,
                KnowledgeBase.name,
            )
            .join(
                KnowledgeBase,
                KnowledgeBase.id == ConversationKnowledgeBase.knowledge_base_id,
            )
            .where(ConversationKnowledgeBase.conversation_id.in_(conversation_ids))
            .order_by(KnowledgeBase.name.asc())
        )
    ).all()
    for conversation_id, kb_id, name in rows:
        summaries[conversation_id].append(KnowledgeBaseSummary(id=kb_id, name=name))
    return summaries


def _conversation_out(
    conversation: Conversation,
    knowledge_bases: list[KnowledgeBaseSummary],
    messages: list[MessageOut] | None = None,
) -> ConversationOut:
    return ConversationOut(
        id=conversation.id,
        knowledge_base_id=conversation.knowledge_base_id,
        workspace_id=conversation.workspace_id,
        user_id=conversation.user_id,
        title=conversation.title,
        created_at=conversation.created_at,
        updated_at=conversation.updated_at,
        knowledge_bases=knowledge_bases,
        messages=messages or [],
    )


@router.get("/knowledge-bases/{kb_id}/conversations", response_model=list[ConversationOut])
async def list_conversations(
    kb_id: uuid.UUID,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> list[Conversation]:
    user = context.user
    """Compatibility list: only conversations whose scope is exactly one KB."""
    await require_kb_permission(kb_id, user, db)
    stmt = select(Conversation).where(Conversation.knowledge_base_id == kb_id)
    if context.is_demo:
        stmt = stmt.where(
            Conversation.demo_session_id == context.demo_session_id,
            Conversation.expires_at > datetime.now(timezone.utc),
        )
    else:
        stmt = stmt.where(Conversation.demo_session_id.is_(None))
    if user.role != "admin":
        stmt = stmt.where(Conversation.user_id == user.id)
    rows = await db.scalars(stmt.order_by(Conversation.updated_at.desc()))
    return list(rows)


@router.get("/workspaces/{workspace_id}/conversations", response_model=list[ConversationOut])
async def list_workspace_conversations(
    workspace_id: uuid.UUID,
    q: str | None = None,
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> list[ConversationOut]:
    user = context.user
    await _require_workspace_access(workspace_id, user, db)
    stmt = select(Conversation).where(
        Conversation.workspace_id == workspace_id,
        Conversation.user_id == user.id,
        exists(
            select(ConversationKnowledgeBase.conversation_id).where(
                ConversationKnowledgeBase.conversation_id == Conversation.id
            )
        ),
    )
    if context.is_demo:
        stmt = stmt.where(
            Conversation.demo_session_id == context.demo_session_id,
            Conversation.expires_at > datetime.now(timezone.utc),
        )
    else:
        stmt = stmt.where(Conversation.demo_session_id.is_(None))
    if q and q.strip():
        stmt = stmt.where(Conversation.title.ilike(f"%{q.strip()}%"))
    allowed = await accessible_kb_ids(user, db)
    if allowed is not None:
        unauthorized_scope = exists(
            select(ConversationKnowledgeBase.conversation_id).where(
                ConversationKnowledgeBase.conversation_id == Conversation.id,
                ConversationKnowledgeBase.knowledge_base_id.not_in(allowed),
            )
        )
        stmt = stmt.where(~unauthorized_scope)
    conversations = list(
        await db.scalars(
            stmt.order_by(Conversation.updated_at.desc()).offset(offset).limit(limit)
        )
    )
    summaries = await _knowledge_base_summaries(
        db, [conversation.id for conversation in conversations]
    )
    return [
        _conversation_out(conversation, summaries[conversation.id])
        for conversation in conversations
    ]


async def _conversation_detail(
    conversation: Conversation,
    db: AsyncSession,
    *,
    include_admin_metrics: bool = False,
) -> ConversationOut:
    messages = list(
        await db.scalars(
            select(Message)
            .where(Message.conversation_id == conversation.id)
            .order_by(Message.created_at.asc())
        )
    )
    citations_by_message: dict[uuid.UUID, list[CitationOut]] = defaultdict(list)
    if messages:
        rows = (
            await db.execute(
                select(
                    Citation,
                    Chunk.document_version_id,
                    Document,
                    DocumentVersion.version_no,
                    Chunk.source_ref,
                    Chunk.knowledge_base_id,
                    KnowledgeBase.name,
                    Chunk.seq,
                )
                .outerjoin(Chunk, Chunk.id == Citation.chunk_id)
                .outerjoin(Document, Document.id == Chunk.document_id)
                .outerjoin(
                    DocumentVersion,
                    and_(
                        DocumentVersion.id == Chunk.document_version_id,
                        DocumentVersion.document_id == Document.id,
                    ),
                )
                .outerjoin(KnowledgeBase, KnowledgeBase.id == Chunk.knowledge_base_id)
                .where(
                    Citation.message_id.in_([message.id for message in messages]),
                )
            )
        ).all()
        # U-02 / I-07: tell the reader whether the cited version still serves
        # its document and whether the document's rule applies today.
        live_documents = list(
            {document.id: document for _, _, document, *_ in rows if document is not None}.values()
        )
        applicability = await applicability_service.describe_documents(db, live_documents)
        current_numbers = await applicability_service.current_version_numbers(db, live_documents)
        for (
            citation,
            chunk_version_id,
            document,
            version_no,
            source_ref,
            knowledge_base_id,
            knowledge_base_name,
            chunk_seq,
        ) in rows:
            document_id = document.id if document is not None else None
            source_document_id = document_id or citation.source_document_id
            source_knowledge_base_id = knowledge_base_id or citation.source_knowledge_base_id
            if source_document_id is None or source_knowledge_base_id is None:
                continue
            described = applicability.get(document_id) if document_id else None
            citations_by_message[citation.message_id].append(
                CitationOut(
                    id=citation.id,
                    chunk_id=citation.chunk_id,
                    score=citation.score,
                    rerank_score=citation.rerank_score,
                    snippet=citation.snippet,
                    page=citation.page,
                    heading_path=citation.heading_path,
                    source_available=citation.chunk_id is not None and document_id is not None,
                    document_id=source_document_id,
                    filename=(document.filename if document is not None else "")
                    or citation.source_filename,
                    version_no=version_no or citation.source_version_no,
                    source_ref=source_ref or citation.source_ref,
                    knowledge_base_id=source_knowledge_base_id,
                    knowledge_base_name=(knowledge_base_name or citation.source_knowledge_base_name),
                    chunk_seq=chunk_seq if chunk_seq is not None else citation.source_chunk_seq,
                    version_status=applicability_service.version_status(
                        chunk_version_id=chunk_version_id if citation.chunk_id else None,
                        document=document,
                    ),
                    current_version_no=current_numbers.get(document_id) if document_id else None,
                    applicability=(
                        CitationApplicabilityOut(
                            status=described.status,
                            effective_from=described.effective_from,
                            effective_until=described.effective_until,
                            superseded_by_document_id=described.superseded_by_document_id,
                        )
                        if described is not None
                        else None
                    ),
                )
            )
        # I-07: within one answer, flag cited documents that are both still
        # served and look like versions of one matter (history uses today's
        # applicability, like the badges above).
        for message_citations in citations_by_message.values():
            served = [
                (item.document_id, item.knowledge_base_id, item.filename)
                for item in message_citations
                if item.version_status != "deleted"
                and item.applicability is not None
                and item.applicability.status in {"unspecified", "effective"}
            ]
            conflicts = possible_conflicts(served)
            for item in message_citations:
                item.possible_conflict_document_ids = conflicts.get(item.document_id, [])
    summaries = await _knowledge_base_summaries(db, [conversation.id])
    cases = await cases_for_messages(db, [message.id for message in messages]) if messages else {}
    return _conversation_out(
        conversation,
        summaries[conversation.id],
        [
            MessageOut(
                id=message.id,
                conversation_id=message.conversation_id,
                role=message.role,
                message_kind=message.message_kind or "chat",
                agent_run_id=message.agent_run_id,
                content=message.content,
                token_in=message.token_in,
                token_out=message.token_out,
                cost=message.cost if include_admin_metrics else 0.0,
                latency_ms=message.latency_ms if include_admin_metrics else 0,
                confidence=message.confidence,
                verification_status=message.verification_status,
                verification_reason=message.verification_reason,
                verification_mode=message.verification_mode,
                created_at=message.created_at,
                citations=citations_by_message[message.id],
                feedback_case=(
                    FeedbackCaseReporterOut.model_validate(cases[message.id])
                    if message.id in cases
                    else None
                ),
            )
            for message in messages
        ],
    )


@router.get("/messages/{message_id}/trace", response_model=MessageTraceOut)
async def get_message_trace(
    message_id: uuid.UUID,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> MessageTrace:
    """G-11: the structured trace of one answer, restricted to platform admins."""

    if context.user.role != "admin" or context.is_demo:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "admin_required",
            "仅平台管理员可查看执行链路记录。",
        )
    message = await db.get(Message, message_id)
    conversation = await db.get(Conversation, message.conversation_id) if message is not None else None
    if message is None or conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")
    await chat_service.require_conversation_access(
        db, conversation, context.user, demo_session_id=context.demo_session_id
    )
    trace = await db.scalar(select(MessageTrace).where(MessageTrace.message_id == message_id))
    if trace is None:
        raise api_error(status.HTTP_404_NOT_FOUND, "message_trace_not_found", "这条回答没有可查看的执行记录。")
    return trace


@router.get("/conversations/{conversation_id}", response_model=ConversationOut)
async def get_conversation(
    conversation_id: uuid.UUID,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> ConversationOut:
    user = context.user
    conversation = await db.get(Conversation, conversation_id)
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    await chat_service.require_conversation_access(
        db, conversation, user, demo_session_id=context.demo_session_id
    )
    return await _conversation_detail(
        conversation,
        db,
        include_admin_metrics=(user.role == "admin" and not context.is_demo),
    )


@router.patch("/conversations/{conversation_id}", response_model=ConversationOut)
async def update_conversation(
    conversation_id: uuid.UUID,
    payload: ConversationUpdate,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> ConversationOut:
    user = context.user
    conversation = await db.get(Conversation, conversation_id)
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    await chat_service.require_conversation_access(
        db, conversation, user, owner_only=True, demo_session_id=context.demo_session_id
    )
    conversation.title = payload.title
    await db.commit()
    await db.refresh(conversation)
    return await _conversation_detail(
        conversation,
        db,
        include_admin_metrics=(user.role == "admin" and not context.is_demo),
    )


@router.delete("/conversations/{conversation_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_conversation(
    conversation_id: uuid.UUID,
    context: AuthContext = Depends(get_auth_context),
    db: AsyncSession = Depends(get_db),
) -> None:
    user = context.user
    conversation = await db.get(Conversation, conversation_id)
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    await chat_service.require_conversation_access(
        db, conversation, user, owner_only=True, demo_session_id=context.demo_session_id
    )
    await db.delete(conversation)
    await db.commit()

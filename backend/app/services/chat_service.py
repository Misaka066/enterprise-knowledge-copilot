"""聊天问答服务编排。"""

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import api_error
from app.config import settings
from app.db import SessionLocal
from app.deps import accessible_kb_ids
from app.ingestion.redaction import redact_text_value
from app.services.redaction_policy import redaction_allowlist_for
from app.ingestion.tokenizer import estimate_tokens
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
from app.observability.cost import estimate_cost
from app.rag.generator import align_citations
from app.retrieval.applicability import possible_conflicts
from app.retrieval.vector_search import Candidate
from app.services.chat_turn_lease import (
    ChatTurnLeaseHandle,
    ChatTurnLeaseLost,
    require_chat_turn_lease,
)

CHAT_FAILURE_MESSAGE = "本轮回答生成失败，请稍后重试。"
CHAT_CONFIGURATION_FAILURE_MESSAGES = {
    "model_pricing_not_configured": "模型价格配置不完整，请联系管理员检查 Provider 与价格设置。",
    "embedding_connection_not_configured": "Embedding Provider 未配置或不可用，请联系管理员检查连接设置。",
    "embedding_price_not_approved": "Embedding 模型价格尚未批准，请联系管理员在价格管理中完成审批。",
    "embedding_model_unavailable": "Embedding 模型与连接或价格配置不匹配，请联系管理员检查模型设置。",
}
CHAT_BUDGET_EXHAUSTED_MESSAGE = "今日模型调用预算已用尽，请明日再试或联系管理员调整限额。"
CHAT_CANCELLED_MESSAGE = "本轮生成已停止。"
NON_ANSWER_ASSISTANT_MESSAGES = {
    CHAT_FAILURE_MESSAGE,
    *CHAT_CONFIGURATION_FAILURE_MESSAGES.values(),
    CHAT_BUDGET_EXHAUSTED_MESSAGE,
    CHAT_CANCELLED_MESSAGE,
}

QUESTION_RESOLUTIONS = frozenset({"original", "planned", "unresolved"})

logger = logging.getLogger(__name__)


def chat_configuration_failure_message(code: str) -> str:
    return CHAT_CONFIGURATION_FAILURE_MESSAGES.get(
        code,
        CHAT_CONFIGURATION_FAILURE_MESSAGES["model_pricing_not_configured"],
    )


async def get_or_create_conversation(
    db: AsyncSession,
    *,
    workspace_id: uuid.UUID,
    kb_ids: list[uuid.UUID],
    user: User,
    conversation_id: uuid.UUID | None,
    question: str,
    demo_session_id: str | None = None,
    expires_at: datetime | None = None,
) -> Conversation:
    scope_ids = list(dict.fromkeys(kb_ids))
    if not scope_ids:
        raise api_error(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "no_accessible_knowledge_bases",
            "当前工作区没有可用于问答的知识库。",
        )
    if conversation_id is not None:
        conversation = await db.get(Conversation, conversation_id)
        if conversation is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found"
            )
        existing_scope = await require_conversation_access(
            db, conversation, user, demo_session_id=demo_session_id
        )
        if conversation.workspace_id != workspace_id or set(existing_scope) != set(scope_ids):
            raise api_error(
                status.HTTP_409_CONFLICT,
                "conversation_scope_changed",
                "已有会话的资料范围不可修改，请新建会话。",
            )
        return conversation

    title = question.strip()[:40] or "新会话"
    conversation = Conversation(
        knowledge_base_id=scope_ids[0] if len(scope_ids) == 1 else None,
        workspace_id=workspace_id,
        user_id=user.id,
        demo_session_id=demo_session_id if getattr(user, "is_demo", False) else None,
        expires_at=expires_at if getattr(user, "is_demo", False) else None,
        title=title,
    )
    db.add(conversation)
    await db.flush()
    db.add_all(
        [
            ConversationKnowledgeBase(
                conversation_id=conversation.id,
                knowledge_base_id=kb_id,
            )
            for kb_id in scope_ids
        ]
    )
    return conversation


async def load_conversation_scope(db: AsyncSession, conversation: Conversation) -> list[uuid.UUID]:
    rows = list(
        await db.scalars(
            select(ConversationKnowledgeBase.knowledge_base_id).where(
                ConversationKnowledgeBase.conversation_id == conversation.id
            )
        )
    )
    if not rows and conversation.knowledge_base_id is not None:
        rows = [conversation.knowledge_base_id]
    return list(dict.fromkeys(rows))


async def require_conversation_access(
    db: AsyncSession,
    conversation: Conversation,
    user: User,
    *,
    owner_only: bool = False,
    demo_session_id: str | None = None,
) -> list[uuid.UUID]:
    # Demo data is deliberately invisible without the exact sid. The 404 keeps
    # IDs non-enumerable even for platform admins using a normal session.
    if conversation.demo_session_id is not None:
        expiry = conversation.expires_at
        if expiry is not None and expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        if (
            conversation.user_id != user.id
            or not demo_session_id
            or conversation.demo_session_id != demo_session_id
            or expiry is None
            or expiry <= datetime.now(timezone.utc)
        ):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    elif getattr(user, "is_demo", False):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    if (owner_only or user.role != "admin") and conversation.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    scope_ids = await load_conversation_scope(db, conversation)
    if not scope_ids:
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "conversation_scope_access_changed",
            "该会话的资料范围已变化，请新建会话。",
        )
    existing = set(
        await db.scalars(
            select(KnowledgeBase.id).where(
                KnowledgeBase.id.in_(scope_ids),
                KnowledgeBase.workspace_id == conversation.workspace_id,
            )
        )
    )
    allowed = await accessible_kb_ids(user, db)
    if existing != set(scope_ids) or (
        allowed is not None and not set(scope_ids).issubset(set(allowed))
    ):
        raise api_error(
            status.HTTP_403_FORBIDDEN,
            "conversation_scope_access_changed",
            "你对该会话中的部分资料已无访问权限，请新建会话。",
        )
    return scope_ids


def _citation_payload(candidate: Candidate, source: dict) -> dict:
    return {
        "chunk_id": str(candidate.chunk_id),
        "source_available": True,
        "score": candidate.score,
        "rerank_score": candidate.rerank_score,
        "snippet": candidate.content[:500],
        "page": candidate.page_from,
        "heading_path": candidate.heading_path,
        "document_id": str(source["document_id"]),
        "filename": source["filename"],
        "version_no": source["version_no"],
        "source_ref": source["source_ref"],
        "knowledge_base_id": str(source["knowledge_base_id"]),
        "knowledge_base_name": source["knowledge_base_name"],
        "chunk_seq": source["chunk_seq"],
    }


def _mark_possible_conflicts(payloads: list[dict]) -> list[dict]:
    """I-07: flag cited documents that look like versions of one matter, so an
    answer that draws on both is shown as such rather than blended silently."""

    conflicts = possible_conflicts(
        [
            (
                uuid.UUID(payload["document_id"]),
                uuid.UUID(payload["knowledge_base_id"]),
                payload["filename"],
            )
            for payload in payloads
        ]
    )
    for payload in payloads:
        payload["possible_conflict_document_ids"] = [
            str(other) for other in conflicts.get(uuid.UUID(payload["document_id"]), [])
        ]
    return payloads


async def _load_citation_sources(
    db: AsyncSession,
    conversation_id: uuid.UUID,
    chunk_ids: list[uuid.UUID],
) -> dict[uuid.UUID, dict]:
    if not chunk_ids:
        return {}
    rows = (
        await db.execute(
            select(
                Chunk.id,
                Chunk.document_id,
                Chunk.document_version_id,
                Chunk.seq,
                Document.filename,
                DocumentVersion.version_no,
                Chunk.source_ref,
                Chunk.knowledge_base_id,
                KnowledgeBase.name,
            )
            .join(Document, Document.id == Chunk.document_id)
            .join(
                DocumentVersion,
                and_(
                    DocumentVersion.id == Chunk.document_version_id,
                    DocumentVersion.document_id == Document.id,
                ),
            )
            .join(KnowledgeBase, KnowledgeBase.id == Chunk.knowledge_base_id)
            .join(
                ConversationKnowledgeBase,
                and_(
                    ConversationKnowledgeBase.conversation_id == conversation_id,
                    ConversationKnowledgeBase.knowledge_base_id == Chunk.knowledge_base_id,
                ),
            )
            .where(
                Chunk.id.in_(chunk_ids),
                Document.knowledge_base_id == Chunk.knowledge_base_id,
            )
            .with_for_update(of=Chunk, key_share=True, read=True)
        )
    ).all()
    return {
        chunk_id: {
            "document_id": document_id,
            "document_version_id": document_version_id,
            "chunk_seq": chunk_seq,
            "filename": filename,
            "version_no": version_no,
            "source_ref": source_ref or "",
            "knowledge_base_id": knowledge_base_id,
            "knowledge_base_name": knowledge_base_name,
        }
        for (
            chunk_id,
            document_id,
            document_version_id,
            chunk_seq,
            filename,
            version_no,
            source_ref,
            knowledge_base_id,
            knowledge_base_name,
        ) in rows
    }


async def _store_turn_trace(db: AsyncSession, message_id: uuid.UUID, trace: dict[str, Any]) -> None:
    """Write the G-11 trace in the answer's transaction, behind a savepoint:
    a failed trace insert is logged and the answer is still delivered."""

    try:
        async with db.begin_nested():
            db.add(MessageTrace(
                message_id=message_id,
                trace_version=int(trace.get("trace_version") or 1),
                trace=trace,
                expires_at=datetime.now(timezone.utc)
                + timedelta(days=settings.message_trace_retention_days),
            ))
    except Exception as exc:  # noqa: BLE001 - diagnostics must not fail a turn
        logger.warning("message trace not stored: %s", type(exc).__name__)


async def _save_assistant_message(
    conversation_id: uuid.UUID,
    content: str,
    messages: list[dict],
    candidates: list[Candidate],
    latency_ms: int,
    *,
    confidence: float | None = None,
    aligned_candidates: list[Candidate] | None = None,
    runtime_settings: dict[str, Any] | None = None,
    token_in_override: int | None = None,
    token_out_override: int | None = None,
    cost_override: float | None = None,
    trace_id: str | None = None,
    verification_status: str | None = None,
    verification_reason: str | None = None,
    verification_mode: str | None = None,
    standalone_question: str | None = None,
    question_resolution: str | None = None,
    turn_trace: dict[str, Any] | None = None,
    db: AsyncSession | None = None,
) -> tuple[uuid.UUID, list[dict]]:
    if db is None:
        async with SessionLocal() as owned_db:
            return await _save_assistant_message(
                conversation_id,
                content,
                messages,
                candidates,
                latency_ms,
                confidence=confidence,
                aligned_candidates=aligned_candidates,
                runtime_settings=runtime_settings,
                token_in_override=token_in_override,
                token_out_override=token_out_override,
                cost_override=cost_override,
                trace_id=trace_id,
                verification_status=verification_status,
                verification_reason=verification_reason,
                verification_mode=verification_mode,
                standalone_question=standalone_question,
                question_resolution=question_resolution,
                turn_trace=turn_trace,
                db=owned_db,
            )

    token_in = (
        max(0, int(token_in_override))
        if token_in_override is not None
        else estimate_tokens("\n".join(item.get("content", "") for item in messages))
    )
    token_out = (
        max(0, int(token_out_override))
        if token_out_override is not None
        else estimate_tokens(content)
    )
    model = str((runtime_settings or {}).get("llm_model") or settings.llm_model)
    cost = (
        max(0.0, float(cost_override))
        if cost_override is not None
        else estimate_cost(model, token_in, token_out)
    )
    aligned = (
        aligned_candidates
        if aligned_candidates is not None
        else align_citations(content, candidates)
    )

    sources = await _load_citation_sources(
        db,
        conversation_id,
        [candidate.chunk_id for candidate in aligned],
    )
    missing = [item for item in aligned if item.chunk_id not in sources]
    if missing:
        # A deletion during generation must not shift the remaining source numbers.
        allowed = set(await db.scalars(select(ConversationKnowledgeBase.knowledge_base_id).where(
            ConversationKnowledgeBase.conversation_id == conversation_id)))
        if any(item.knowledge_base_id not in allowed for item in missing):
            raise ValueError("citation_scope_changed")
        verification_status = "partial"
        verification_reason = "citation_source_changed"
        if turn_trace:
            turn_trace = {**turn_trace, "verification": {
                **turn_trace.get("verification", {}), "status": verification_status,
                "reason": verification_reason,
            }}
        for item in missing:
            sources[item.chunk_id] = dict(
                document_id=item.document_id, document_version_id=item.document_version_id,
                knowledge_base_id=item.knowledge_base_id, knowledge_base_name="",
                filename="来源已删除", version_no=0, source_ref=item.source_ref, chunk_seq=item.seq,
                missing=True,
            )
    standalone_text = (standalone_question or "").strip()
    if standalone_text:
        # The regression replays this question against the same chunks, so it
        # keeps what the knowledge base's allowlist keeps (Q-01).
        conversation_kb_id = (
            await db.scalar(
                select(Conversation.knowledge_base_id).where(Conversation.id == conversation_id)
            )
            if isinstance(db, AsyncSession)
            else None
        )
        allowlist = await redaction_allowlist_for(
            db, conversation_kb_id, runtime_settings=runtime_settings
        )
        standalone_text = redact_text_value(standalone_text, allowlist)[0]
    message = Message(
        conversation_id=conversation_id,
        role="assistant",
        content=content,
        retrieval_trace_id=uuid.UUID(trace_id) if trace_id else None,
        token_in=token_in,
        token_out=token_out,
        cost=cost,
        latency_ms=latency_ms,
        confidence=confidence,
        verification_status=verification_status,
        verification_reason=verification_reason,
        verification_mode=verification_mode,
        standalone_question=standalone_text or None,
        question_resolution=question_resolution if question_resolution in QUESTION_RESOLUTIONS else None,
    )
    db.add(message)
    conversation = await db.get(Conversation, conversation_id)
    if isinstance(conversation, Conversation):
        conversation.updated_at = datetime.now()
    await db.flush()
    if turn_trace:
        await _store_turn_trace(db, message.id, turn_trace)

    payloads = []
    for position, candidate in enumerate(aligned, 1):
        source = sources[candidate.chunk_id]
        payload = _citation_payload(candidate, source)
        payload.update(citation_index=position, order_verified=True)
        if source.get("missing"):
            payload.update(chunk_id=None, source_available=False, version_status="deleted")
        payloads.append(payload)
        db.add(
            Citation(
                message_id=message.id,
                citation_index=position,
                chunk_id=None if source.get("missing") else candidate.chunk_id,
                score=candidate.score,
                rerank_score=candidate.rerank_score,
                snippet=candidate.content[:500],
                page=candidate.page_from,
                heading_path=candidate.heading_path,
                source_document_id=sources[candidate.chunk_id]["document_id"],
                source_document_version_id=sources[candidate.chunk_id]["document_version_id"],
                source_filename=sources[candidate.chunk_id]["filename"],
                source_version_no=sources[candidate.chunk_id]["version_no"],
                source_ref=sources[candidate.chunk_id]["source_ref"],
                source_knowledge_base_id=sources[candidate.chunk_id]["knowledge_base_id"],
                source_knowledge_base_name=sources[candidate.chunk_id]["knowledge_base_name"],
                source_chunk_seq=sources[candidate.chunk_id]["chunk_seq"],
            )
        )
    await db.commit()
    return message.id, _mark_possible_conflicts(payloads)


async def save_assistant_message(
    conversation_id: uuid.UUID,
    content: str,
    messages: list[dict],
    candidates: list[Candidate],
    latency_ms: int,
    *,
    confidence: float | None = None,
    aligned_candidates: list[Candidate] | None = None,
    runtime_settings: dict[str, Any] | None = None,
    token_in: int | None = None,
    token_out: int | None = None,
    cost: float | None = None,
    trace_id: str | None = None,
    verification_status: str | None = None,
    verification_reason: str | None = None,
    verification_mode: str | None = None,
    standalone_question: str | None = None,
    question_resolution: str | None = None,
    turn_trace: dict[str, Any] | None = None,
    db: AsyncSession | None = None,
) -> tuple[uuid.UUID, list[dict]]:
    """Persist a completed answer using execution-level usage when available."""

    return await _save_assistant_message(
        conversation_id,
        content,
        messages,
        candidates,
        latency_ms,
        confidence=confidence,
        aligned_candidates=aligned_candidates,
        runtime_settings=runtime_settings,
        token_in_override=token_in,
        token_out_override=token_out,
        cost_override=cost,
        trace_id=trace_id,
        verification_status=verification_status,
        verification_reason=verification_reason,
        verification_mode=verification_mode,
        standalone_question=standalone_question,
        question_resolution=question_resolution,
        turn_trace=turn_trace,
        db=db,
    )


def _failure_trace(question, reason, execution):
    from app.rag.turn_trace import build_turn_trace
    from app.rag.verifier import VerificationResult
    try:
        usage = execution or {}
        stages = list(usage.get("stages") or [])
        if not stages or stages[-1]["status"] != "failed":
            stages.append({"name": "failure", "label": "请求失败", "status": "failed", "round": 1,
                           "start_ms": 0, "duration_ms": 0, "meta": {"reason": reason}})
        verification = VerificationResult(answer="", supported=False, status="unsupported",
            confidence=0, citations=[], reason=reason, verification_mode="not_run")
        return build_turn_trace(route="failed", path="failed", planned_question=question,
            question_resolution=usage.get("question_resolution"), rounds=[], packed=[], dropped=[],
            answer="", verification=verification, execution=usage, stages=stages)
    except Exception:
        logger.warning("Failed turn diagnostics unavailable")
        return None


async def save_failed_assistant_message(
    conversation_id: uuid.UUID,
    question: str,
    *,
    runtime_settings: dict[str, Any] | None = None,
    latency_ms: int = 0,
    token_in: int = 0,
    token_out: int = 0,
    cost: float = 0.0,
    content: str = CHAT_FAILURE_MESSAGE,
    verification_reason: str = "generation_failed",
    execution: dict | None = None,
    db: AsyncSession | None = None,
) -> tuple[uuid.UUID, list[dict]]:
    return await _save_assistant_message(
        conversation_id,
        content,
        [{"role": "user", "content": question}],
        [],
        latency_ms,
        confidence=0.0,
        aligned_candidates=[],
        runtime_settings=runtime_settings,
        token_in_override=token_in,
        token_out_override=token_out,
        cost_override=cost,
        turn_trace=_failure_trace(question, verification_reason, execution),
        verification_status="unsupported",
        verification_reason=verification_reason,
        db=db,
    )


async def save_budget_exhausted_assistant_message(
    conversation_id: uuid.UUID,
    question: str,
    *,
    runtime_settings: dict[str, Any] | None = None,
    latency_ms: int = 0,
    token_in: int = 0,
    token_out: int = 0,
    cost: float = 0.0,
    verification_reason: str = "budget_exhausted",
    execution: dict | None = None,
    db: AsyncSession | None = None,
) -> tuple[uuid.UUID, list[dict]]:
    return await _save_assistant_message(
        conversation_id,
        CHAT_BUDGET_EXHAUSTED_MESSAGE,
        [{"role": "user", "content": question}],
        [],
        latency_ms,
        confidence=0.0,
        aligned_candidates=[],
        runtime_settings=runtime_settings,
        token_in_override=token_in,
        token_out_override=token_out,
        cost_override=cost,
        turn_trace=_failure_trace(question, verification_reason, execution),
        verification_status="unsupported",
        verification_reason=verification_reason,
        db=db,
    )


async def save_cancelled_assistant_message(
    conversation_id: uuid.UUID,
    user_message_id: uuid.UUID,
    *,
    lease_handle: ChatTurnLeaseHandle,
) -> uuid.UUID | None:
    """Persist cancellation only while this worker still owns the turn lease."""

    if lease_handle.conversation_id != conversation_id:
        return None
    async with SessionLocal() as db:
        try:
            await require_chat_turn_lease(db, lease_handle)
        except ChatTurnLeaseLost:
            return None
        user_message = await db.scalar(
            select(Message)
            .where(
                Message.id == user_message_id,
                Message.conversation_id == conversation_id,
                Message.role == "user",
            )
            .limit(1)
        )
        if user_message is None:
            return None
        # Without a turn id, equal timestamps are ambiguous; conservatively
        # prefer an existing assistant over writing a duplicate terminal.
        blocking_message_id = await db.scalar(
            select(Message.id)
            .where(
                Message.conversation_id == conversation_id,
                Message.id != user_message_id,
                or_(
                    Message.created_at > user_message.created_at,
                    and_(
                        Message.role == "assistant",
                        Message.created_at >= user_message.created_at,
                    ),
                ),
            )
            .limit(1)
        )
        if blocking_message_id is not None:
            return None
        message_id, _ = await _save_assistant_message(
            conversation_id,
            CHAT_CANCELLED_MESSAGE,
            [],
            [],
            0,
            confidence=0.0,
            aligned_candidates=[],
            token_in_override=0,
            token_out_override=0,
            cost_override=0.0,
            verification_status="unsupported",
            verification_reason="generation_cancelled",
            db=db,
        )
        return message_id

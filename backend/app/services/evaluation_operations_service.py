"""评测运营：来源授权、人工标注、复核与修复回归；不调用模型。

所有写操作由本模块提交事务。来源校验函数不提交事务，供发布、运行和导出复用。
fix 输入用 candidate_task_id 引用数据库中的候选任务，version 由服务端冻结。
"""
from __future__ import annotations

import math
import random
import uuid
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import exists, or_, select

from app.db import SessionLocal
from app.deps import require_kb_permission
from app.evaluation.anchors import normalize_anchors
from app.evaluation.quality import EvaluationConfig, aggregate_quality, case_quality, normalize_case
from app.ingestion.redaction import redact_text_value
from app.models.agent import AgentRun
from app.models.conversation import Conversation, ConversationKnowledgeBase, Message
from app.models.evaluation_platform import (
    EvalDataset, EvalDatasetVersion, EvaluationIssue, EvaluationReview, EvaluationSample,
    EvaluationSamplingPolicy, EvaluationTask,
)
from app.models.feedback import FeedbackCase
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.services.workspace_service import MANAGE_ROLES, require_workspace_role


def _now():
    return datetime.now(timezone.utc)


def _aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _uuid(value, code="invalid_source_reference"):
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(code) from exc


def _redact(value):
    return redact_text_value(value)[0]


async def check_operations_access(db, user, kb_id, *, lock=False):
    """运营读写均要求 KB owner 和工作区管理者，非 Demo 平台管理员可兜底。"""
    if not user or user.is_demo or not user.is_active:
        raise HTTPException(403, "evaluation_operations_access_denied")
    kb = await db.get(KnowledgeBase, kb_id, with_for_update=lock, populate_existing=True)
    if kb is None or kb.workspace_id is None:
        raise HTTPException(404, "knowledge_base_not_found")
    await require_kb_permission(kb.id, user, db, levels=("owner",))
    if user.role != "admin":
        await require_workspace_role(db, kb.workspace_id, user.id, roles=MANAGE_ROLES)
    return kb


async def _source(db, kb, message_id, *, actor, source_user_id=None):
    """每次读取重新取得消息、作者和权限，不依赖 snapshot 内的声明。"""
    message = await db.get(Message, message_id, populate_existing=True) if message_id else None
    conversation = (await db.get(Conversation, message.conversation_id, populate_existing=True)
                    if message else None)
    author = (await db.get(User, conversation.user_id, populate_existing=True)
              if conversation else None)
    if (not message or not conversation or not author or message.role != "assistant"
            or conversation.workspace_id != kb.workspace_id
            or conversation.demo_session_id or author.is_demo or author.is_evaluation_fixture
            or not author.is_active
            or (source_user_id is not None and author.id != source_user_id)
            or (conversation.expires_at and _aware(conversation.expires_at) <= _now())):
        raise HTTPException(403, "sample_source_unavailable")
    scope = list(await db.scalars(select(ConversationKnowledgeBase.knowledge_base_id).where(
        ConversationKnowledgeBase.conversation_id == conversation.id)))
    scope = scope or ([conversation.knowledge_base_id] if conversation.knowledge_base_id else [])
    if kb.id not in scope:
        raise HTTPException(403, "sample_source_scope_changed")
    # 原作者即使是平台管理员也必须仍是该工作区成员。
    await require_workspace_role(db, kb.workspace_id, author.id)
    for scope_id in scope:
        scope_kb = await check_operations_access(db, actor, scope_id)
        if scope_kb.workspace_id != kb.workspace_id:
            raise HTTPException(403, "sample_source_scope_changed")
        await require_kb_permission(scope_id, author, db)
    if message.message_kind == "task":
        run = (await db.get(AgentRun, message.agent_run_id, populate_existing=True)
               if message.agent_run_id else None)
        if (not run or run.execution_mode != "normal" or run.demo_session_id
                or run.user_id != author.id or run.workspace_id != kb.workspace_id
                or run.knowledge_base_id not in scope
                or run.source_conversation_id != conversation.id
                or run.status not in {"completed", "denied", "failed", "cancelled"}):
            raise HTTPException(403, "sample_source_unavailable")
    elif message.message_kind != "chat":
        raise HTTPException(403, "sample_source_unavailable")
    return message, conversation, author, scope


async def _check_sample(db, actor, sample, kb):
    if sample.knowledge_base_id != kb.id:
        raise HTTPException(403, "sample_source_scope_changed")
    message, conversation, _, scope = await _source(
        db, kb, sample.source_message_id, actor=actor, source_user_id=sample.source_user_id)
    snapshot = sample.snapshot or {}
    if (snapshot.get("workspace_id") != str(kb.workspace_id)
            or snapshot.get("source_conversation_id") != str(conversation.id)
            or set(snapshot.get("scope_knowledge_base_ids", [])) != {str(v) for v in scope}
            or str(message.id) not in snapshot.get("source_message_ids", [])):
        raise HTTPException(403, "sample_source_scope_changed")
    for source_id in snapshot["source_message_ids"]:
        if source_id == str(message.id):
            continue
        row = await db.get(Message, _uuid(source_id), populate_existing=True)
        if not row or row.conversation_id != conversation.id or row.role != "user":
            raise HTTPException(403, "sample_source_unavailable")
    if sample.source_kind == "feedback":
        feedback = await db.get(FeedbackCase, _uuid(snapshot.get("feedback_case_id")),
                                populate_existing=True)
        if not _valid_feedback(feedback, kb, message, sample.source_user_id, scope):
            raise HTTPException(403, "sample_source_unavailable")
    elif sample.source_kind != "message":
        raise HTTPException(403, "sample_source_unavailable")


async def validate_source_cases(db, user, cases, kb_id, *, check_annotation=False):
    """发布/运行/导出前校验真实来源；无来源的合成 Case 不额外提升权限要求。

    返回 None；授权撤销抛 HTTPException(403)，伪造或未标注引用抛 ValueError。
    调用者仍须执行自身的 KB 权限检查。每个独立样本在同一题集只能出现一次。
    """
    sourced = []
    for case in cases:
        if not isinstance(case, dict):
            raise ValueError("invalid_evaluation_case")
        source_id = case.get("source_sample_id")
        if source_id:
            sourced.append(_uuid(source_id))
        elif (case.get("source_message_id") or case.get("feedback_case_id")
              or case.get("source_kind") in {"online", "message", "feedback"}
              or str(case.get("case_id", "")).startswith("sample:")):
            raise ValueError("source_sample_id_required")
    if not sourced:
        return
    if len(set(sourced)) != len(sourced):
        raise ValueError("duplicate_source_sample")
    kb = await check_operations_access(db, user, kb_id)
    for source_id in sourced:
        sample = await db.get(EvaluationSample, source_id, populate_existing=True)
        if not sample or sample.status != "annotated":
            raise ValueError("annotated_source_sample_required")
        await _check_sample(db, user, sample, kb)
        if check_annotation:
            case = next(c for c in cases if str(c.get("source_sample_id")) == str(source_id))
            if normalize_case(case) != normalize_case(sample.annotation):
                raise ValueError("source_annotation_mismatch")


async def list_samples(db, user, kb_id):
    kb = await check_operations_access(db, user, kb_id)
    rows = await db.scalars(select(EvaluationSample).where(
        EvaluationSample.knowledge_base_id == kb_id).order_by(EvaluationSample.created_at.desc()))
    visible = []
    for sample in rows:
        try:
            await _check_sample(db, user, sample, kb)
        except HTTPException as exc:
            if exc.status_code not in {403, 404}:
                raise
            continue
        visible.append(sample)
    return visible


def _annotation(raw, sample):
    if _uuid(raw.get("source_sample_id"), "source_sample_id_required") != sample.id:
        raise ValueError("source_sample_id_mismatch")
    case = normalize_case(raw)
    # 不把任何历史回答、来源快照或模型输出提升为 gold。
    if not isinstance(case.get("expected_answer"), str) or not case["expected_answer"].strip():
        raise ValueError("manual_reference_required")
    if (not isinstance(case.get("question"), str) or not case["question"].strip()
            or len(case["question"]) > 8000):
        raise ValueError("manual_question_required")
    if case.get("kind", sample.snapshot["kind"]) not in {"rag", "agent"}:
        raise ValueError("invalid_case_kind")
    case["kind"] = sample.snapshot["kind"]
    case["case_id"] = f"sample:{sample.id}"
    case["source_sample_id"] = str(sample.id)
    case["source_kind"] = sample.source_kind
    if (sample.snapshot.get("context_requires_annotation")
            and case["question"] == sample.snapshot["question"]
            and not case.get("history") and not case.get("turns")):
        raise ValueError("source_context_completion_required")
    if case.get("question_type") != "refusal" and case["kind"] == "rag" and not case.get("evidence_anchors"):
        raise ValueError("manual_evidence_required")
    case["evidence_anchors"] = normalize_anchors(case.get("evidence_anchors"))
    for turn in case.get("turns", []):
        if not isinstance(turn.get("expected_answer"), str) or not turn["expected_answer"].strip():
            raise ValueError("scenario_turn_annotation_required")
    # 线上私有 Memory 不可通过标注重新混入；受控初态必须明确声明为合成。
    if any(key in case for key in ("memory", "memory_context", "memory_ids")):
        raise ValueError("private_memory_not_allowed")
    if (case.get("initial_state") or case.get("memories")) and case.get("initial_state_source") != "synthetic":
        raise ValueError("synthetic_initial_state_required")
    if "memories" in case:
        memories = case["memories"]
        if not isinstance(memories, list) or len(memories) > 100 or any(
            not isinstance(memory, dict) or set(memory) - {
                "key", "value", "scope", "memory_type", "confidence", "source", "metadata"
            } or any(not isinstance(memory.get(key), str) or not memory[key].strip()
                     for key in ("key", "value", "memory_type"))
            for memory in memories
        ):
            raise ValueError("synthetic_memory_context_required")
    if case["kind"] == "agent":
        from app.evaluation.agent_scenarios import validate_agent_case
        validate_agent_case(case)
    def redact_values(value, key=None):
        if isinstance(value, str):
            if key in {"case_id", "source_sample_id", "source_kind"}:
                return value  # Server-assigned identity, not user prose.
            if key == "document_id":
                try:
                    return str(uuid.UUID(value))
                except ValueError:
                    pass
            if key == "quote_sha256" and len(value) == 64 and all(c in "0123456789abcdef" for c in value):
                return value
            return _redact(value)
        if isinstance(value, list):
            return [redact_values(v, key) for v in value]
        if isinstance(value, dict):
            return {k: redact_values(v, k) for k, v in value.items()}
        return value
    safe = redact_values(case)
    for before, after in zip(case["evidence_anchors"] or [], safe["evidence_anchors"] or []):
        if isinstance(after, dict) and before["quote"] != after["quote"]:
            after.pop("quote_sha256", None)
    safe["evidence_anchors"] = normalize_anchors(safe["evidence_anchors"])
    return safe


async def annotate_sample(db, user, sample_id, annotation):
    sample = await db.get(EvaluationSample, sample_id, with_for_update=True, populate_existing=True)
    if not sample:
        raise HTTPException(404, "sample_not_found")
    kb = await check_operations_access(db, user, sample.knowledge_base_id)
    await _check_sample(db, user, sample, kb)
    sample.annotation = _annotation(annotation, sample)
    sample.status = "annotated"
    await db.commit()
    await db.refresh(sample)
    return sample


async def get_sampling_policy(db, user, kb_id):
    kb = await check_operations_access(db, user, kb_id)
    policy = await db.scalar(select(EvaluationSamplingPolicy).where(
        EvaluationSamplingPolicy.knowledge_base_id == kb.id))
    if not policy:
        return {
            "knowledge_base_id": kb.id,
            "enabled": False,
            "target_size": 100,
            "dataset_id": None,
            "last_collected_at": None,
            "next_refresh_at": None,
            "last_result": {},
        }
    return {
        "id": policy.id,
        "knowledge_base_id": policy.knowledge_base_id,
        "enabled": bool(policy.enabled),
        "target_size": policy.target_size,
        "dataset_id": policy.dataset_id,
        "last_collected_at": (policy.last_result or {}).get("collected_at"),
        "next_refresh_at": policy.next_refresh_at,
        "last_result": policy.last_result or {},
    }


async def configure_sampling(db, user, payload):
    kb = await check_operations_access(db, user, payload.knowledge_base_id, lock=True)
    policy = await db.scalar(select(EvaluationSamplingPolicy).where(
        EvaluationSamplingPolicy.knowledge_base_id == kb.id).with_for_update())
    dataset_id = payload.dataset_id or (policy.dataset_id if policy else None)
    dataset = await db.get(EvalDataset, dataset_id) if dataset_id else None
    if dataset_id and (not dataset or dataset.knowledge_base_id != kb.id
                       or (dataset.evaluation_config or {}).get("dataset_role") != "online"):
        raise ValueError("online_dataset_required")
    if not dataset and payload.enabled:
        dataset = EvalDataset(knowledge_base_id=kb.id, name="线上回流", kind="mixed",
                              draft_cases=[], evaluation_config=EvaluationConfig(
                                  dataset_role="online").model_dump())
        db.add(dataset)
        await db.flush()
    if not policy:
        policy = EvaluationSamplingPolicy(knowledge_base_id=kb.id, created_by_id=user.id,
                                          last_result={})
        db.add(policy)
    policy.enabled = payload.enabled
    policy.target_size = payload.target_size
    policy.dataset_id = dataset.id if dataset else None
    policy.created_by_id = user.id
    if policy.next_refresh_at is None:
        policy.next_refresh_at = _now()
    await db.commit()
    await db.refresh(policy)
    return policy


def _valid_feedback(feedback, kb, message, author_id, scope):
    return bool(feedback and feedback.workspace_id == kb.workspace_id
                and feedback.knowledge_base_id in scope
                and feedback.message_id == message.id
                and feedback.conversation_id == message.conversation_id
                and feedback.reporter_id == author_id
                and feedback.source_kind in {"issue_report", "not_useful_rating"}
                and feedback.status != "dismissed"
                and feedback.reporter_reason != "reporter_withdrew")


async def _snapshot(db, message, conversation, scope):
    # 原回答/改写可能混入 private Memory；当前来源模型无使用范围证明，故只采用户原文。
    previous = list(await db.scalars(select(Message).where(
        Message.conversation_id == conversation.id, Message.role == "user",
        Message.message_kind == message.message_kind, Message.created_at <= message.created_at,
    ).order_by(Message.created_at.desc(), Message.id.desc()).limit(7)))
    if not previous or not previous[0].content.strip():
        return None
    current = previous[0]
    if message.message_kind == "task":
        run = await db.get(AgentRun, message.agent_run_id)
        if not run or run.input != current.content:
            return None
    # 单轮自足则无需历史；其余仅留至多六个用户轮次供人工补全语境。
    history = (list(reversed(previous[1:])) if message.question_resolution != "original"
               and message.message_kind == "chat" else [])
    if any(len(row.content) > 8000 for row in [current, *history]):
        return None
    return {"question": _redact(current.content),
            "history": [{"role": "user", "content": _redact(row.content)} for row in history],
            "context_requires_annotation": bool(history) or message.question_resolution == "unresolved",
            "kind": "agent" if message.message_kind == "task" else "rag",
            "workspace_id": str(conversation.workspace_id),
            "source_conversation_id": str(conversation.id),
            "scope_knowledge_base_ids": sorted(str(v) for v in scope),
            "source_message_ids": [str(message.id), str(current.id), *[str(v.id) for v in history]]}


async def _rotate_draft(db, user, kb, policy, now, result):
    if policy.next_refresh_at and _aware(policy.next_refresh_at) > now:
        result.update(rotation_status="not_due", replaced=0)
        return
    dataset = (await db.get(EvalDataset, policy.dataset_id, with_for_update=True,
                            populate_existing=True) if policy.dataset_id else None)
    if (not dataset or dataset.knowledge_base_id != kb.id
            or (dataset.evaluation_config or {}).get("dataset_role") != "online"):
        raise ValueError("online_dataset_required")
    old = dataset.draft_cases or []
    if any(not case.get("source_sample_id") for case in old):
        raise ValueError("online_source_sample_required")
    await validate_source_cases(db, user, old, kb.id)
    used = set((policy.last_result or {}).get("used_sample_ids", []))
    for version in await db.scalars(select(EvalDatasetVersion).where(
            EvalDatasetVersion.dataset_id == dataset.id)):
        used.update(str(c["source_sample_id"]) for c in version.cases if c.get("source_sample_id"))
    used.update(str(c["source_sample_id"]) for c in old if c.get("source_sample_id"))
    candidates = []
    for sample in await db.scalars(select(EvaluationSample).where(
            EvaluationSample.knowledge_base_id == kb.id, EvaluationSample.status == "annotated")
            .order_by(EvaluationSample.created_at.desc(), EvaluationSample.id)):
        if str(sample.id) in used:
            continue
        try:
            await _check_sample(db, user, sample, kb)
            if dataset.kind != "mixed" and sample.snapshot.get("kind") != dataset.kind:
                continue
            candidates.append(_annotation(sample.annotation, sample))
        except (HTTPException, ValueError):
            continue
    needed = max(policy.target_size - len(old), math.ceil(policy.target_size * .25))
    if not old:
        needed = policy.target_size
    result.update(required=needed, available=len(candidates), shortage=max(0, needed-len(candidates)),
                  replaced=0, rotation_status="insufficient_annotations")
    if len(candidates) >= needed:
        fresh = candidates[:needed]
        retained = old[-max(0, policy.target_size - needed):] if policy.target_size > needed else []
        dataset.draft_cases = deepcopy([*retained, *fresh])
        used.update(c["source_sample_id"] for c in fresh)
        result.update(rotation_status="draft_updated", replaced=min(needed, len(old)),
                      added=len(fresh), last_rotated_at=now.isoformat())
    result["used_sample_ids"] = sorted(used)
    policy.next_refresh_at = now + timedelta(days=7)


async def _collect(db, user, kb, policy, *, now):
    if not policy.enabled:
        raise HTTPException(409, "sampling_not_enabled")
    # KB 锁串行化手动/worker 收集；DB 唯一键是最终去重约束。Feedback 和会话共用 message id。
    # Upgrade previously sampled ordinary messages when valid user feedback arrives later,
    # preserving the original sample identity without double-counting independent sources.
    existing_message_samples = list(await db.scalars(select(EvaluationSample).where(
        EvaluationSample.knowledge_base_id == kb.id,
        EvaluationSample.source_kind == "message",
        EvaluationSample.source_message_id.is_not(None),
    )))
    upgraded = 0
    for sample in existing_message_samples:
        try:
            message, _, author, scope = await _source(
                db, kb, sample.source_message_id, actor=user, source_user_id=sample.source_user_id
            )
        except HTTPException as exc:
            if exc.status_code not in {403, 404}:
                raise
            continue
        feedbacks = await db.scalars(select(FeedbackCase).where(FeedbackCase.message_id == message.id)
                                    .order_by(FeedbackCase.created_at, FeedbackCase.id))
        feedback = next((f for f in feedbacks if _valid_feedback(f, kb, message, author.id, scope)), None)
        if feedback:
            sample.source_kind = "feedback"
            sample.snapshot = {**(sample.snapshot or {}), "feedback_case_id": str(feedback.id)}
            if sample.status == "annotated" and isinstance(sample.annotation, dict) and sample.annotation:
                sample.annotation = {**sample.annotation, "source_kind": "feedback"}
            upgraded += 1

    in_scope = exists().where(ConversationKnowledgeBase.conversation_id == Conversation.id,
                             ConversationKnowledgeBase.knowledge_base_id == kb.id)
    sampled = exists().where(EvaluationSample.knowledge_base_id == kb.id,
                             EvaluationSample.source_message_id == Message.id)
    messages = await db.scalars(select(Message).join(Conversation).join(
        User, User.id == Conversation.user_id).where(
            Conversation.workspace_id == kb.workspace_id,
            or_(Conversation.knowledge_base_id == kb.id, in_scope),
            Conversation.demo_session_id.is_(None), User.is_demo.is_(False),
            User.is_evaluation_fixture.is_(False), User.is_active.is_(True),
            Message.role == "assistant", ~sampled,
        ).order_by(Message.id).limit(policy.target_size * 5))
    added = skipped = 0
    for message in messages:
        if added >= policy.target_size:
            break
        try:
            _, conversation, author, scope = await _source(db, kb, message.id, actor=user)
        except HTTPException as exc:
            if exc.status_code not in {403, 404}:
                raise
            skipped += 1
            continue
        snapshot = await _snapshot(db, message, conversation, scope)
        if not snapshot:
            skipped += 1
            continue
        feedbacks = await db.scalars(select(FeedbackCase).where(FeedbackCase.message_id == message.id)
                                    .order_by(FeedbackCase.created_at, FeedbackCase.id))
        feedback = next((f for f in feedbacks if _valid_feedback(f, kb, message, author.id, scope)), None)
        if feedback:
            snapshot["feedback_case_id"] = str(feedback.id)
        db.add(EvaluationSample(knowledge_base_id=kb.id, source_message_id=message.id,
                                source_user_id=author.id, source_kind="feedback" if feedback else "message",
                                snapshot=snapshot, status="pending", annotation={}))
        added += 1
    await db.flush()
    result = {"collected": added, "skipped": skipped, "upgraded_feedback": upgraded,
              "collected_at": now.isoformat(),
              "used_sample_ids": (policy.last_result or {}).get("used_sample_ids", [])}
    await _rotate_draft(db, user, kb, policy, now, result)
    policy.last_result = result
    return result


async def collect_samples(db, user, kb_id):
    kb = await check_operations_access(db, user, kb_id, lock=True)
    policy = await db.scalar(select(EvaluationSamplingPolicy).where(
        EvaluationSamplingPolicy.knowledge_base_id == kb_id).with_for_update())
    if not policy:
        raise HTTPException(409, "sampling_not_enabled")
    result = await _collect(db, user, kb, policy, now=_now())
    await db.commit()
    return result


async def repair_online_draft(db, user, kb_id):
    """剔除回流草稿中来源已撤权或失效的样本而不暴露其正文，恢复轮换通道。

    已发布的不可变题集版本保持原样（继续由 validate_source_cases 拦截读取/运行/导出）。
    """
    kb = await check_operations_access(db, user, kb_id, lock=True)
    policy = await db.scalar(select(EvaluationSamplingPolicy).where(
        EvaluationSamplingPolicy.knowledge_base_id == kb_id).with_for_update())
    dataset = None
    if policy and policy.dataset_id:
        candidate = await db.get(EvalDataset, policy.dataset_id, with_for_update=True, populate_existing=True)
        if candidate is not None and candidate.knowledge_base_id == kb.id and (
            candidate.evaluation_config or {}
        ).get("dataset_role") == "online":
            dataset = candidate
    if dataset is None:
        rows = list(await db.scalars(select(EvalDataset).where(
            EvalDataset.knowledge_base_id == kb.id).order_by(EvalDataset.created_at.asc())))
        target = next((d for d in rows if (d.evaluation_config or {}).get("dataset_role") == "online"), None)
        if target is not None:
            dataset = await db.get(EvalDataset, target.id, with_for_update=True, populate_existing=True)
    if not dataset or dataset.knowledge_base_id != kb.id or (
        dataset.evaluation_config or {}
    ).get("dataset_role") != "online":
        raise HTTPException(404, "online_dataset_not_found")
    old = list(dataset.draft_cases or [])
    valid_cases = []
    seen_sources: set[str] = set()
    for case in old:
        if not isinstance(case, dict) or not case.get("source_sample_id"):
            continue
        sid = str(case["source_sample_id"])
        if sid in seen_sources:
            continue
        try:
            await validate_source_cases(db, user, [case], kb.id, check_annotation=True)
        except (HTTPException, ValueError):
            continue
        seen_sources.add(sid)
        valid_cases.append(deepcopy(case))
    evicted = len(old) - len(valid_cases)
    dataset.draft_cases = valid_cases
    rotation_status = "draft_repaired"
    if policy:
        cleaned = {k: v for k, v in (policy.last_result or {}).items() if k != "error"}
        cleaned.update(
            rotation_status="draft_repaired",
            evicted_cases=evicted,
            repaired_at=_now().isoformat(),
        )
        if policy.enabled:
            await _rotate_draft(db, user, kb, policy, _now(), cleaned)
            rotation_status = str(cleaned.get("rotation_status") or "draft_repaired")
        policy.last_result = cleaned
    await db.commit()
    return {
        "knowledge_base_id": str(kb.id),
        "dataset_id": str(dataset.id),
        "retained_cases": len(valid_cases),
        "evicted_cases": evicted,
        "rotation_status": rotation_status,
    }


async def process_sampling_policies():
    """worker 入口：仅处理已启用且到期策略，不调用模型、不发布题集版本。"""
    now = _now()
    async with SessionLocal() as db:
        ids = list(await db.scalars(select(EvaluationSamplingPolicy.knowledge_base_id).where(
            EvaluationSamplingPolicy.enabled.is_(True), or_(
                EvaluationSamplingPolicy.next_refresh_at.is_(None),
                EvaluationSamplingPolicy.next_refresh_at <= now))))
    processed = failed = 0
    for kb_id in ids:
        async with SessionLocal() as db:
            # 与 API 保持 KB -> policy 的锁顺序，防止跨 worker 重复轮换。
            kb = await db.get(KnowledgeBase, kb_id, with_for_update=True, populate_existing=True)
            policy = await db.scalar(select(EvaluationSamplingPolicy).where(
                EvaluationSamplingPolicy.knowledge_base_id == kb_id).with_for_update())
            if not kb or not policy or not policy.enabled or (
                    policy.next_refresh_at and _aware(policy.next_refresh_at) > now):
                continue
            try:
                user = await db.get(User, policy.created_by_id, populate_existing=True)
                await check_operations_access(db, user, kb_id)
                await _collect(db, user, kb, policy, now=now)
            except (HTTPException, ValueError) as exc:
                # 保存有界缺口，不把源内容、错误栈或连接信息写入策略结果。
                policy.last_result = {**(policy.last_result or {}), "rotation_status": "blocked",
                                      "error": "source_or_policy_unavailable", "replaced": 0}
                policy.next_refresh_at = now + timedelta(days=7)
                if isinstance(exc, HTTPException) and exc.status_code == 403:
                    policy.enabled = False
                failed += 1
            else:
                processed += 1
            await db.commit()
    return {"processed": processed, "failed": failed}


def _cases(task):
    cases = (task.config or {}).get("cases") or []
    ids = [str(c.get("case_id", i)) for i, c in enumerate(cases)]
    if len(ids) != len(set(ids)):
        raise ValueError("dataset_duplicate_case_id")
    return dict(zip(ids, cases))


async def _task(db, user, task_id, *, lock=False):
    task = await db.get(EvaluationTask, task_id, with_for_update=lock, populate_existing=True)
    if not task or not task.knowledge_base_id:
        raise HTTPException(404, "evaluation_task_not_found")
    kb = await check_operations_access(db, user, task.knowledge_base_id)
    if task.workspace_id != kb.workspace_id:
        raise HTTPException(403, "evaluation_task_scope_mismatch")
    return task


def review_selection(task):
    """按对象、场景类别、交叉标签分层，固定抽取 ceil(20% N)；重点复核不污染随机层。"""
    cases = _cases(task)
    groups = defaultdict(list)
    results = {str(r.get("case_id", r.get("id", ""))): r for r in task.results or []}
    focused = set()
    for case_id, case in cases.items():
        kind = case.get("kind", task.kind)
        tags = tuple(sorted(set(case.get("tags", [])) & {"memory", "multi_turn"}))
        groups[(kind, case.get("case_category", "positive"), tags)].append(case_id)
        row = results.get(case_id, {})
        quality = row.get("quality") or {}
        normalized = case_quality(quality, kind=kind, config=task.config.get("evaluation_config"))
        if (quality.get("risk_pass") is False or row.get("judgment_conflict")
                or row.get("conflict") or quality.get("conflict")
                or (row.get("core_execution_pass") is True and normalized["status"] == "failed")
                or quality.get("status") != normalized["status"] or not quality):
            focused.add(case_id)
    total = math.ceil(len(cases) * .2)
    allocation = {key: int(len(values) * .2) for key, values in groups.items()}
    rng = random.Random(f"evaluation-review:{task.id}")
    remainder_order = sorted(groups)
    rng.shuffle(remainder_order)
    remainder_order.sort(key=lambda k: len(groups[k])*.2-allocation[k], reverse=True)
    for key in remainder_order[:total-sum(allocation.values())]:
        allocation[key] += 1
    random_ids = set()
    for key in sorted(groups):
        random_ids.update(rng.sample(sorted(groups[key]), allocation[key]))
    return {"random_case_ids": sorted(random_ids), "focused_case_ids": sorted(focused-random_ids)}


def review_agreement(selection, reviews):
    latest = {}
    for review in sorted(reviews, key=lambda r: (_aware(r.created_at), str(r.id))):
        latest[review.case_id] = review
    def agreement(keys):
        selected = [latest[k] for k in keys if k in latest]
        matched = sum(r.machine_quality.get("status", "unknown") == r.quality["status"] for r in selected)
        return {"total": len(keys), "reviewed": len(selected), "matched": matched,
                "agreement_rate": matched / len(selected) if selected else None,
                "latest_labels": dict(Counter(r.quality["status"] for r in selected))}
    random = agreement(selection["random_case_ids"])
    return {**random, "random": random, "focused": agreement(selection["focused_case_ids"])}


async def get_reviews(db, user, task_id):
    task = await _task(db, user, task_id)
    await validate_source_cases(db, user, list(_cases(task).values()), task.knowledge_base_id)
    selection = review_selection(task)
    reviews = list(await db.scalars(select(EvaluationReview).where(EvaluationReview.task_id == task.id)
                                   .order_by(EvaluationReview.created_at, EvaluationReview.id)))
    return {"selection": selection, "reviews": reviews, "agreement": review_agreement(selection, reviews)}


async def create_review(db, user, task_id, payload):
    task = await _task(db, user, task_id, lock=True)
    if task.status in {"queued", "running", "cancel_requested"}:
        raise HTTPException(409, "task_not_finished")
    cases = _cases(task)
    await validate_source_cases(db, user, list(cases.values()), task.knowledge_base_id)
    selection = review_selection(task)
    selected = ("random" if payload.case_id in selection["random_case_ids"] else
                "focused" if payload.case_id in selection["focused_case_ids"] else None)
    if not selected:
        raise ValueError("case_not_selected_for_review")
    if not payload.reason.strip():
        raise ValueError("review_reason_required")
    if not isinstance(payload.quality.get("dimensions", {}), dict):
        raise ValueError("invalid_review_dimensions")
    quality = case_quality(payload.quality, kind=cases[payload.case_id].get("kind", task.kind),
                           config=task.config.get("evaluation_config"))
    results = {str(r.get("case_id", r.get("id", ""))): r for r in task.results or []}
    row = EvaluationReview(task_id=task.id, case_id=payload.case_id, reviewer_id=user.id,
                           created_at=_now().replace(tzinfo=None),
                           selection=selected, machine_quality=deepcopy(
                               results.get(payload.case_id, {}).get("quality") or {}),
                           quality=quality, reason=_redact(payload.reason.strip()))
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return row


async def _issue_case(db, user, task, case_id):
    case = _cases(task).get(case_id)
    if case is None:
        raise ValueError("issue_case_not_in_task")
    await validate_source_cases(db, user, [case], task.knowledge_base_id)
    return case


async def list_issues(db, user, kb_id):
    await check_operations_access(db, user, kb_id)
    visible = []
    for issue in await db.scalars(select(EvaluationIssue).where(
            EvaluationIssue.knowledge_base_id == kb_id).order_by(EvaluationIssue.created_at.desc())):
        try:
            task = await _task(db, user, issue.task_id)
            await _issue_case(db, user, task, issue.case_id)
        except (HTTPException, ValueError):
            continue
        visible.append(issue)
    return visible


async def create_issue(db, user, task_id, payload):
    task = await _task(db, user, task_id, lock=True)
    case = await _issue_case(db, user, task, payload.case_id)
    if payload.assignee_id:
        assignee = await db.get(User, payload.assignee_id, populate_existing=True)
        await check_operations_access(db, assignee, task.knowledge_base_id)
    existing = await db.scalar(select(EvaluationIssue).where(
        EvaluationIssue.task_id == task.id, EvaluationIssue.case_id == payload.case_id))
    if existing:
        raise HTTPException(409, "evaluation_issue_exists")
    feedback_id = None
    if case.get("source_sample_id"):
        sample = await db.get(EvaluationSample, _uuid(case["source_sample_id"]))
        feedback_id = (sample.snapshot or {}).get("feedback_case_id")
    issue = EvaluationIssue(knowledge_base_id=task.knowledge_base_id, task_id=task.id,
                            case_id=payload.case_id, category=payload.category, status="open",
                            assignee_id=payload.assignee_id,
                            feedback_case_id=_uuid(feedback_id) if feedback_id else None,
                            fix={}, note=_redact(payload.note))
    db.add(issue)
    await db.commit()
    await db.refresh(issue)
    return issue


def candidate_identity(task):
    """只取任务已冻结的执行字段；不接受调用者自报版本或通过结果。"""
    config = task.config or {}
    required = ("runtime", "judge_runtime", "prompt_manifest", "tool_schema_identity")
    if (any(not config.get(key) for key in required)
            or not any(config.get(key) for key in ("git_sha", "release_image_digest",
                                                   "release_source_tree_sha256"))):
        raise ValueError("candidate_identity_incomplete")
    fields = (*required, "git_sha", "release_image_digest", "release_source_tree_sha256",
              "evaluation_config", "effective_config", "experiment_variant", "variant",
              "prompt_revision_id")
    return {**{key: deepcopy(config.get(key)) for key in fields},
            "snapshot_id": str(task.snapshot_id) if task.snapshot_id else None}


def _complete_regression(task, case_id, original_case):
    config = task.config or {}
    if (task.status != "completed" or not config.get("run_generation")
            or config.get("mode", "end_to_end") != "end_to_end"
            or config.get("replay_module") or config.get("replay")
            or (task.summary or {}).get("quality", {}).get("status") != "passed"):
        raise ValueError("complete_quality_passed_regression_required")
    cases = _cases(task)
    if cases.get(case_id) != original_case:
        raise ValueError("regression_case_mismatch")
    results = task.results or []
    ids = [str(row.get("case_id", row.get("id", ""))) for row in results]
    if len(ids) != len(set(ids)) or set(ids) != set(cases):
        raise ValueError("regression_results_incomplete")
    normalized = []
    for row, key in zip(results, ids):
        quality = case_quality(row.get("quality"), kind=cases[key].get("kind", task.kind),
                               config=config.get("evaluation_config"))
        if key == case_id and quality["status"] != "passed":
            raise ValueError("regression_case_not_passed")
        normalized.append({**row, "case_id": key, "quality": quality})
    summary = aggregate_quality(list(cases.values()), normalized,
                                config=config.get("evaluation_config"), default_kind=task.kind,
                                independent=(task.summary["quality"].get("independent_judge") is True))
    if summary["status"] != "passed":
        raise ValueError("complete_quality_passed_regression_required")


async def update_issue(db, user, issue_id, payload):
    issue = await db.get(EvaluationIssue, issue_id, with_for_update=True, populate_existing=True)
    if not issue:
        raise HTTPException(404, "evaluation_issue_not_found")
    original = await _task(db, user, issue.task_id)
    if issue.knowledge_base_id != original.knowledge_base_id:
        raise HTTPException(403, "evaluation_task_scope_mismatch")
    original_case = await _issue_case(db, user, original, issue.case_id)
    fix = deepcopy(payload.fix or issue.fix or {})
    if payload.status in {"fixed", "resolved"}:
        candidate_id = _uuid(fix.get("candidate_task_id"), "fix_candidate_task_required")
        candidate = await _task(db, user, candidate_id)
        if candidate.knowledge_base_id != issue.knowledge_base_id or candidate.id == original.id:
            raise ValueError("fix_candidate_scope_mismatch")
        await _issue_case(db, user, candidate, issue.case_id)
        identity = candidate_identity(candidate)
        if fix.get("version") is not None and fix["version"] != identity:
            raise ValueError("fix_candidate_identity_mismatch")
        fix = {"candidate_task_id": str(candidate.id), "version": identity}
    if payload.status == "resolved":
        if issue.status != "fixed" or fix != issue.fix:
            raise ValueError("fixed_issue_required")
        regression_id = _uuid(payload.regression_task_id, "regression_task_required")
        regression = await _task(db, user, regression_id)
        if regression.knowledge_base_id != issue.knowledge_base_id or regression.id == original.id:
            raise ValueError("regression_scope_mismatch")
        await validate_source_cases(db, user, list(_cases(regression).values()), issue.knowledge_base_id)
        if candidate_identity(regression) != fix["version"]:
            raise ValueError("regression_candidate_identity_mismatch")
        _complete_regression(regression, issue.case_id, original_case)
        issue.regression_task_id = regression.id
    else:
        issue.regression_task_id = None
    issue.status = payload.status
    issue.fix = fix
    issue.note = _redact(payload.note)
    # EvaluationIssue 的状态始终独立于 FeedbackCase；禁止隐式关闭线上反馈。
    await db.commit()
    await db.refresh(issue)
    return issue

"""Admin observability aggregation for chat turns, agent tools, and provider failover."""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import ColumnElement, and_, desc, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.redaction import redact_text_value
from app.models.agent import AgentRun, AgentStep
from app.models.conversation import Conversation, Message, MessageTrace
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.models.workspace import Workspace
from app.providers.resilience import provider_runtime_health


TrafficScope = Literal["all", "standard", "demo"]

_CHAT_IS_DEMO = Conversation.demo_session_id.is_not(None)
_AGENT_IS_DEMO = or_(AgentRun.demo_session_id.is_not(None), AgentRun.execution_mode == "simulated")


def _chat_traffic(scope: TrafficScope) -> ColumnElement[bool]:
    if scope == "standard":
        return Conversation.demo_session_id.is_(None)
    return _CHAT_IS_DEMO if scope == "demo" else true()


def _agent_traffic(scope: TrafficScope) -> ColumnElement[bool]:
    if scope == "standard":
        return and_(AgentRun.demo_session_id.is_(None), AgentRun.execution_mode == "normal")
    return _AGENT_IS_DEMO if scope == "demo" else true()


def _is_demo_run(run: AgentRun) -> bool:
    return run.demo_session_id is not None or run.execution_mode == "simulated"


def _strip_demo_session(value: Any, session_id: str | None) -> Any:
    """Omit session metadata and mask tokens echoed in trace or tool payloads."""
    if isinstance(value, dict):
        return {
            key: _strip_demo_session(item, session_id)
            for key, item in value.items()
            if key != "demo_session_id"
        }
    if isinstance(value, list):
        return [_strip_demo_session(item, session_id) for item in value]
    if isinstance(value, str) and session_id:
        return value.replace(session_id, "[REDACTED]")
    return value


STAGE_LABELS: dict[str, str] = {
    "intent_route": "意图路由",
    "query_plan": "查询改写与规划",
    "retrieval": "混合检索与重排",
    "context_pack": "上下文装入",
    "generation": "模型生成回答",
    "verification": "引用核验",
    "corrective_retrieval": "纠错补查与重排",
    "regenerate": "回答重生成",
}


def _percentile(values: list[int | float], p: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * p))))
    return int(round(ordered[index]))


def _naive_or_aware_cutoff(hours: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=max(1, min(hours, 24 * 30)))


def _as_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


@dataclass(slots=True)
class _StepProjection:
    tool_name: str
    status: str
    result: Any


@dataclass(slots=True)
class _RunProjection:
    result: Any
    created_at: datetime | None
    updated_at: datetime | None


def _step_duration_ms(step: Any) -> int | None:
    res = step.result if isinstance(step.result, dict) else {}
    timing = res.get("_timing")
    if isinstance(timing, dict) and isinstance(timing.get("duration_ms"), (int, float)):
        return max(0, int(timing["duration_ms"]))
    return None


def _run_duration_ms(run: Any, steps: list[Any]) -> int:
    res = run.result if isinstance(run.result, dict) else {}
    timing = res.get("_timing")
    if isinstance(timing, dict) and isinstance(timing.get("total_duration_ms"), (int, float)):
        return max(0, int(timing["total_duration_ms"]))
    if run.created_at and run.updated_at:
        delta = int((_as_utc(run.updated_at) - _as_utc(run.created_at)).total_seconds() * 1000)
        if delta >= 0:
            return delta
    return sum(_step_duration_ms(s) or 0 for s in steps)


def _message_status_fields(verification_status: str | None, verification_reason: str | None) -> str:
    vs = (verification_status or "").strip()
    vr = (verification_reason or "").strip()
    if vs in {"failed", "error"} or vr.startswith("system_error") or vr in {"provider_unavailable", "budget_exceeded"}:
        return "failed"
    if vs in {"partial", "unsupported", "unverified"}:
        return "degraded"
    return "completed"


def _message_status(msg: Message) -> str:
    return _message_status_fields(msg.verification_status, msg.verification_reason)


async def get_observability_summary(
    db: AsyncSession,
    *,
    hours: int = 24,
    workspace_id: uuid.UUID | None = None,
    traffic_scope: TrafficScope = "all",
) -> dict[str, Any]:
    cutoff = _naive_or_aware_cutoff(hours)
    cutoff_naive = cutoff.replace(tzinfo=None)

    # 1. Chat assistant messages + traces within the complete window.
    # Project only lightweight metric columns to keep full-window aggregation memory-efficient.
    msg_stmt = (
        select(
            Message.latency_ms,
            Message.cost,
            Message.verification_status,
            Message.verification_reason,
            MessageTrace.trace,
            _CHAT_IS_DEMO,
        )
        .join(Conversation, Conversation.id == Message.conversation_id)
        .outerjoin(MessageTrace, MessageTrace.message_id == Message.id)
        .where(
            Message.role == "assistant",
            Message.message_kind == "chat",
            _chat_traffic(traffic_scope),
            Message.created_at >= cutoff_naive,
        )
        .order_by(desc(Message.created_at))
    )
    if workspace_id is not None:
        msg_stmt = msg_stmt.where(Conversation.workspace_id == workspace_id)
    msg_rows = (await db.execute(msg_stmt)).all()

    # 2. Agent runs + steps within the complete window.
    run_stmt = (
        select(
            AgentRun.id,
            AgentRun.status,
            AgentRun.result,
            AgentRun.created_at,
            AgentRun.updated_at,
            _AGENT_IS_DEMO,
        )
        .where(
            _agent_traffic(traffic_scope),
            AgentRun.created_at >= cutoff_naive,
        )
        .order_by(desc(AgentRun.created_at))
    )
    if workspace_id is not None:
        run_stmt = run_stmt.where(AgentRun.workspace_id == workspace_id)
    run_rows = (await db.execute(run_stmt)).all()
    run_ids = [r[0] for r in run_rows]
    steps_by_run: dict[uuid.UUID, list[Any]] = defaultdict(list)
    for start in range(0, len(run_ids), 1000):
        batch_ids = run_ids[start : start + 1000]
        batch_steps = (
            await db.execute(
                select(
                    AgentStep.agent_run_id,
                    AgentStep.tool_name,
                    AgentStep.status,
                    AgentStep.result,
                )
                .where(AgentStep.agent_run_id.in_(batch_ids))
                .order_by(AgentStep.sequence)
            )
        ).all()
        for run_id_val, tool_name, step_status, step_result in batch_steps:
            steps_by_run[run_id_val].append(
                _StepProjection(tool_name=tool_name, status=step_status, result=step_result)
            )

    latencies: list[int] = []
    ttfts: list[float] = []
    stage_durations: dict[str, list[int]] = defaultdict(list)
    model_stats: dict[str, dict[str, Any]] = {}
    tool_stats: dict[str, dict[str, Any]] = {}

    chat_total = len(msg_rows)
    demo_requests = 0
    chat_failed = 0
    chat_degraded = 0
    total_failovers = 0
    failover_turns = 0
    total_cost = 0.0

    for latency_raw, cost_raw, ver_status, ver_reason, trace_data, is_demo in msg_rows:
        demo_requests += int(is_demo)
        st = _message_status_fields(ver_status, ver_reason)
        if st == "failed":
            chat_failed += 1
        elif st == "degraded":
            chat_degraded += 1
        if cost_raw is not None:
            total_cost += float(cost_raw)
        latency = max(0, int(latency_raw or 0))
        trace = trace_data if isinstance(trace_data, dict) else {}
        if latency == 0 and isinstance(trace.get("total_latency_ms"), (int, float)):
            latency = max(0, int(trace["total_latency_ms"]))
        if latency > 0:
            latencies.append(latency)
        if isinstance(trace.get("ttft_ms"), (int, float)):
            ttfts.append(float(trace["ttft_ms"]))

        f_count = int(trace.get("failover_count") or 0)
        if f_count > 0:
            total_failovers += f_count
            failover_turns += 1

        for stage in trace.get("stages") or []:
            if not isinstance(stage, dict):
                continue
            name = str(stage.get("name") or "")
            dur = stage.get("duration_ms")
            if name and isinstance(dur, (int, float)):
                stage_durations[name].append(max(0, int(dur)))

        for inv in trace.get("invocations") or []:
            if not isinstance(inv, dict):
                continue
            provider = str(inv.get("provider") or "unknown")
            model = str(inv.get("model") or "unknown")
            key = f"{provider}:{model}"
            entry = model_stats.setdefault(
                key,
                {
                    "provider": provider,
                    "model": model,
                    "calls": 0,
                    "errors": 0,
                    "latencies": [],
                    "token_in": 0,
                    "token_out": 0,
                    "cost": 0.0,
                },
            )
            entry["calls"] += 1
            if str(inv.get("status") or "completed") != "completed":
                entry["errors"] += 1
            if isinstance(inv.get("latency_ms"), (int, float)):
                entry["latencies"].append(max(0, int(inv["latency_ms"])))
            entry["token_in"] += max(0, int(inv.get("token_in") or 0))
            entry["token_out"] += max(0, int(inv.get("token_out") or 0))
            if isinstance(inv.get("cost"), (int, float)):
                entry["cost"] += float(inv["cost"])

    agent_total = len(run_rows)
    agent_failed = 0
    for run_id_val, run_status, run_result, run_created, run_updated, is_demo in run_rows:
        demo_requests += int(is_demo)
        if run_status in {"failed", "denied"}:
            agent_failed += 1
        r_steps = steps_by_run.get(run_id_val, [])
        run_proj = _RunProjection(
            result=run_result, created_at=run_created, updated_at=run_updated
        )
        dur = _run_duration_ms(run_proj, r_steps)
        if dur > 0:
            latencies.append(dur)
        for step in r_steps:
            t_entry = tool_stats.setdefault(
                step.tool_name,
                {"tool_name": step.tool_name, "calls": 0, "succeeded": 0, "failed": 0, "durations": []},
            )
            t_entry["calls"] += 1
            if step.status == "completed":
                t_entry["succeeded"] += 1
            elif step.status in {"failed", "rejected"}:
                t_entry["failed"] += 1
            s_dur = _step_duration_ms(step)
            if s_dur is not None:
                t_entry["durations"].append(s_dur)

    stage_breakdown = []
    ordered_stage_names = list(STAGE_LABELS.keys()) + [
        k for k in stage_durations if k not in STAGE_LABELS
    ]
    for name in ordered_stage_names:
        vals = stage_durations.get(name)
        if not vals:
            continue
        stage_breakdown.append(
            {
                "name": name,
                "label": STAGE_LABELS.get(name, name),
                "count": len(vals),
                "avg_ms": int(round(sum(vals) / len(vals))),
                "p95_ms": _percentile(vals, 0.95) or 0,
            }
        )

    tool_breakdown = sorted(
        [
            {
                "tool_name": item["tool_name"],
                "calls": item["calls"],
                "succeeded": item["succeeded"],
                "failed": item["failed"],
                "success_rate": round(item["succeeded"] / item["calls"], 4) if item["calls"] else None,
                "avg_ms": int(round(sum(item["durations"]) / len(item["durations"]))) if item["durations"] else None,
                "p95_ms": _percentile(item["durations"], 0.95),
            }
            for item in tool_stats.values()
        ],
        key=lambda x: (-x["calls"], -(x["avg_ms"] or 0)),
    )

    model_breakdown = sorted(
        [
            {
                "provider": item["provider"],
                "model": item["model"],
                "calls": item["calls"],
                "errors": item["errors"],
                "avg_ms": int(round(sum(item["latencies"]) / len(item["latencies"]))) if item["latencies"] else 0,
                "p95_ms": _percentile(item["latencies"], 0.95) or 0,
                "token_in": item["token_in"],
                "token_out": item["token_out"],
                "cost": round(item["cost"], 6),
            }
            for item in model_stats.values()
        ],
        key=lambda x: (-x["calls"], -x["avg_ms"]),
    )

    total_requests = chat_total + agent_total
    failed_or_degraded = chat_failed + chat_degraded + agent_failed
    runtime_health = await provider_runtime_health()

    return {
        "window_hours": hours,
        "overview": {
            "total_requests": total_requests,
            "demo_requests": demo_requests,
            "chat_turns": chat_total,
            "agent_runs": agent_total,
            "failed_count": chat_failed + agent_failed,
            "degraded_count": chat_degraded,
            "issue_rate": round(failed_or_degraded / total_requests, 4) if total_requests else 0.0,
            "avg_latency_ms": int(round(sum(latencies) / len(latencies))) if latencies else None,
            "p50_latency_ms": _percentile(latencies, 0.50),
            "p95_latency_ms": _percentile(latencies, 0.95),
            "avg_ttft_ms": int(round(sum(ttfts) / len(ttfts))) if ttfts else None,
            "failover_count": total_failovers,
            "failover_turns": failover_turns,
            "total_cost_usd": round(total_cost, 6),
        },
        "stage_breakdown": stage_breakdown,
        "tool_breakdown": tool_breakdown,
        "model_breakdown": model_breakdown,
        "provider_routes": runtime_health.get("routes", []),
    }


async def list_observability_traces(
    db: AsyncSession,
    *,
    hours: int = 24,
    workspace_id: uuid.UUID | None = None,
    traffic_scope: TrafficScope = "all",
    kind: str = "all",
    min_latency_ms: int | None = None,
    status_filter: str | None = None,
    failover_only: bool = False,
    q: str = "",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    cutoff_naive = _naive_or_aware_cutoff(hours).replace(tzinfo=None)
    items: list[dict[str, Any]] = []
    q_norm = q.strip().lower()

    if kind in {"all", "chat"}:
        stmt = (
            select(
                Message.id,
                Message.created_at,
                Message.latency_ms,
                Message.token_in,
                Message.token_out,
                Message.cost,
                Message.verification_status,
                Message.verification_reason,
                Conversation.title,
                Conversation.demo_session_id,
                Conversation.workspace_id,
                Workspace.name,
                User.email,
                MessageTrace.trace,
            )
            .join(Conversation, Conversation.id == Message.conversation_id)
            .outerjoin(Workspace, Workspace.id == Conversation.workspace_id)
            .outerjoin(User, User.id == Conversation.user_id)
            .outerjoin(MessageTrace, MessageTrace.message_id == Message.id)
            .where(
                Message.role == "assistant",
                Message.message_kind == "chat",
                _chat_traffic(traffic_scope),
                Message.created_at >= cutoff_naive,
            )
            .order_by(desc(Message.created_at))
        )
        if workspace_id is not None:
            stmt = stmt.where(Conversation.workspace_id == workspace_id)
        rows = (await db.execute(stmt)).all()
        for (
            msg_id,
            msg_created_at,
            msg_latency_ms,
            msg_token_in,
            msg_token_out,
            msg_cost,
            msg_ver_status,
            msg_ver_reason,
            conv_title,
            session_id,
            ws_id,
            ws_name,
            user_email,
            trace_data,
        ) in rows:
            trace = trace_data if isinstance(trace_data, dict) else {}
            latency_ms = max(0, int(msg_latency_ms or trace.get("total_latency_ms") or 0))
            st = _message_status_fields(msg_ver_status, msg_ver_reason)
            failover_count = int(trace.get("failover_count") or 0)
            question_preview = ""
            q_obj = trace.get("question")
            if isinstance(q_obj, dict) and q_obj.get("planned"):
                question_preview = str(q_obj["planned"])
            elif conv_title:
                question_preview = redact_text_value(conv_title)[0]
            question_preview = _strip_demo_session(question_preview, session_id)
            stages = trace.get("stages") if isinstance(trace.get("stages"), list) else []
            invocations = trace.get("invocations") if isinstance(trace.get("invocations"), list) else []
            models_used = list(
                dict.fromkeys(
                    f"{inv.get('provider') or ''}:{inv.get('model') or ''}".strip(":")
                    for inv in invocations
                    if isinstance(inv, dict) and inv.get("model")
                )
            )
            if min_latency_ms is not None and latency_ms < min_latency_ms:
                continue
            if status_filter and status_filter != "all" and st != status_filter:
                continue
            if failover_only and failover_count == 0:
                continue
            if q_norm and q_norm not in question_preview.lower() and q_norm not in " ".join(models_used).lower() and q_norm not in (user_email or "").lower():
                continue
            items.append(
                {
                    "id": str(msg_id),
                    "kind": "chat",
                    "is_demo": session_id is not None,
                    "created_at": _as_utc(msg_created_at).isoformat(),
                    "workspace_id": str(ws_id) if ws_id else None,
                    "workspace_name": ws_name or "",
                    "user_email": user_email or "",
                    "summary": question_preview[:160] or "知识问答会话",
                    "status": st,
                    "latency_ms": latency_ms,
                    "ttft_ms": trace.get("ttft_ms"),
                    "step_count": len(stages) or int((trace.get("calls") or {}).get("model_calls") or 0),
                    "tools": [],
                    "models": models_used,
                    "failover_count": failover_count,
                    "token_in": int(msg_token_in or 0),
                    "token_out": int(msg_token_out or 0),
                    "cost_usd": float(msg_cost) if msg_cost is not None else None,
                    "has_trace": bool(trace),
                }
            )

    if kind in {"all", "agent"} and not failover_only:
        stmt = (
            select(AgentRun, Workspace.name, KnowledgeBase.name, User.email)
            .outerjoin(Workspace, Workspace.id == AgentRun.workspace_id)
            .outerjoin(KnowledgeBase, KnowledgeBase.id == AgentRun.knowledge_base_id)
            .outerjoin(User, User.id == AgentRun.user_id)
            .where(
                _agent_traffic(traffic_scope),
                AgentRun.created_at >= cutoff_naive,
            )
            .order_by(desc(AgentRun.created_at))
        )
        if workspace_id is not None:
            stmt = stmt.where(AgentRun.workspace_id == workspace_id)
        rows = (await db.execute(stmt)).all()
        run_ids = [r[0].id for r in rows]
        steps_by_run: dict[uuid.UUID, list[Any]] = defaultdict(list)
        for start in range(0, len(run_ids), 1000):
            batch_ids = run_ids[start : start + 1000]
            batch_steps = (
                await db.execute(
                    select(
                        AgentStep.agent_run_id,
                        AgentStep.tool_name,
                        AgentStep.status,
                        AgentStep.result,
                    )
                    .where(AgentStep.agent_run_id.in_(batch_ids))
                    .order_by(AgentStep.sequence)
                )
            ).all()
            for run_id_val, tool_name, step_status, step_result in batch_steps:
                steps_by_run[run_id_val].append(
                    _StepProjection(tool_name=tool_name, status=step_status, result=step_result)
                )
        for run, ws_name, kb_name, user_email in rows:
            r_steps = steps_by_run.get(run.id, [])
            latency_ms = _run_duration_ms(run, r_steps)
            st = "failed" if run.status in {"failed", "denied"} else ("degraded" if run.status in {"cancelled", "awaiting_approval"} else "completed")
            summary = _strip_demo_session(redact_text_value((run.input or "").strip())[0], run.demo_session_id)[:160]
            tool_names = [s.tool_name for s in r_steps]
            if min_latency_ms is not None and latency_ms < min_latency_ms:
                continue
            if status_filter and status_filter != "all" and st != status_filter:
                continue
            if q_norm and q_norm not in summary.lower() and q_norm not in " ".join(tool_names).lower() and q_norm not in (user_email or "").lower():
                continue
            items.append(
                {
                    "id": str(run.id),
                    "kind": "agent",
                    "is_demo": _is_demo_run(run),
                    "created_at": _as_utc(run.created_at).isoformat(),
                    "workspace_id": str(run.workspace_id),
                    "workspace_name": ws_name or "",
                    "kb_name": kb_name or "",
                    "user_email": user_email or "",
                    "summary": summary or "Agent 任务",
                    "status": st,
                    "raw_status": run.status,
                    "latency_ms": latency_ms,
                    "ttft_ms": None,
                    "step_count": len(r_steps),
                    "tools": tool_names,
                    "models": [],
                    "failover_count": 0,
                    "token_in": 0,
                    "token_out": 0,
                    "cost_usd": None,
                    "has_trace": True,
                }
            )

    items.sort(key=lambda row: row["created_at"], reverse=True)
    total = len(items)
    sliced = items[offset : offset + limit]
    return {"total": total, "items": sliced}


async def get_observability_trace_detail(
    db: AsyncSession,
    *,
    kind: str,
    item_id: uuid.UUID,
) -> dict[str, Any] | None:
    if kind == "chat":
        msg = await db.get(Message, item_id)
        if msg is None:
            return None
        trace_row = await db.scalar(select(MessageTrace).where(MessageTrace.message_id == item_id))
        conv = await db.get(Conversation, msg.conversation_id)
        user = await db.get(User, conv.user_id) if conv else None
        session_id = conv.demo_session_id if conv else None
        return {
            "kind": "chat",
            "is_demo": session_id is not None,
            "id": str(msg.id),
            "conversation_id": str(msg.conversation_id),
            "created_at": _as_utc(msg.created_at).isoformat(),
            "user_email": user.email if user else "",
            "status": _message_status(msg),
            "latency_ms": max(0, int(msg.latency_ms or 0)),
            "token_in": int(msg.token_in or 0),
            "token_out": int(msg.token_out or 0),
            "cost_usd": float(msg.cost) if msg.cost is not None else None,
            "verification_status": msg.verification_status,
            "verification_reason": msg.verification_reason,
            "trace": _strip_demo_session(trace_row.trace, session_id) if trace_row else None,
        }
    if kind == "agent":
        run = await db.get(AgentRun, item_id)
        if run is None:
            return None
        user = await db.get(User, run.user_id)
        steps = list(await db.scalars(
            select(AgentStep).where(AgentStep.agent_run_id == run.id).order_by(AgentStep.sequence)
        ))
        return {
            "kind": "agent",
            "is_demo": _is_demo_run(run),
            "id": str(run.id),
            "trace_id": run.trace_id,
            "created_at": _as_utc(run.created_at).isoformat(),
            "user_email": user.email if user else "",
            "status": run.status,
            "input": _strip_demo_session(redact_text_value(run.input or "")[0], run.demo_session_id),
            "error": _strip_demo_session(run.error, run.demo_session_id),
            "total_duration_ms": _run_duration_ms(run, steps),
            "steps": [
                {
                    "id": str(step.id),
                    "sequence": step.sequence,
                    "tool_name": step.tool_name,
                    "status": step.status,
                    "duration_ms": _step_duration_ms(step),
                    "arguments": _strip_demo_session(step.arguments or {}, run.demo_session_id),
                    "error": _strip_demo_session(step.error, run.demo_session_id),
                }
                for step in steps
            ],
        }
    return None

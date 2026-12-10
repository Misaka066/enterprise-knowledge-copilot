"""轻量 Agentic RAG 编排(CRAG / Self-RAG 式自纠)。

当前实现用显式有限步骤替代外部图引擎,保持默认关闭、可回退:

1. **路由**(`_plan`):判断 simple / multi_hop / refuse,并给出检索子问题。
2. **检索**:逐子问题检索并去重。
3. **CRAG 检索质量评估 + 有界重检索**(仅 `enable_agentic` 开启时):评估候选
   是否 sufficient/ambiguous/insufficient;不足则分解/扩大重检索,最多 `_MAX_CORRECTION_ROUNDS` 轮。
4. **Self-RAG 草稿自检**:生成一份草稿答案并做 claim 级校验;若判 partial/unsupported
   且仍在步数预算内,触发一次纠正式重检索,改善送往生成的候选。

所有自纠步骤都记录进 `tool_calls`(便于 /debug 与评测观测),全程有界步数。
"""
import json
import logging
import re
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.observability.budget import ModelBudgetExceededError
from app.providers.gateway import get_llm
from app.rag.prompt import build_chat_messages
from app.rag.verifier import VerificationResult, verify_answer_with_llm
from app.retrieval.pipeline import retrieve
from app.retrieval.vector_search import Candidate

AgentRoute = Literal["simple", "multi_hop", "refuse"]
RetrievalQuality = Literal["sufficient", "ambiguous", "insufficient"]
_JSON_OBJECT_RE = re.compile(r"\{.*\}", re.DOTALL)
# 子问题分解:中文/英文常见并列连接词与分隔标点。
_CONNECTOR_RE = re.compile(r"[,，、;；]|以及|还有|和|与|\band\b|\bor\b", re.IGNORECASE)
logger = logging.getLogger(__name__)

# 自纠步数上界(plan: ≤2 轮),CRAG 与 Self-RAG 共享同一预算,防止无界循环。
_MAX_CORRECTION_ROUNDS = 2
# 检索质量启发式:候选数 < 该值视为 ambiguous(召回过薄),0 条视为 insufficient。
_MIN_SUFFICIENT_CANDIDATES = 3


@dataclass
class AgenticResult:
    route: AgentRoute
    queries: list[str]
    candidates: list[Candidate]
    messages: list[dict]
    trace_id: str
    tool_calls: list[dict]
    assessment: str = "sufficient"
    corrections: int = 0


def _router_messages(question: str) -> list[dict]:
    return [
        {
            "role": "system",
            "content": (
                "你是企业知识库 Agentic RAG 路由器。判断用户问题是否需要一次检索、"
                "多跳/对比检索,或应拒答。只输出 JSON,格式为 "
                "{\"route\":\"simple|multi_hop|refuse\",\"queries\":[\"检索问题\"]}。"
                "最多给出 3 个检索问题。"
            ),
        },
        {"role": "user", "content": f"用户问题:\n{question}"},
    ]


def _sanitize_queries(values: object, fallback: str) -> list[str]:
    if not isinstance(values, list):
        return [fallback]
    queries: list[str] = []
    for value in values:
        query = str(value).strip()
        if query and query not in queries:
            queries.append(query)
        if len(queries) >= 3:
            break
    return queries or [fallback]


def _parse_plan(content: str, question: str) -> tuple[AgentRoute, list[str]]:
    match = _JSON_OBJECT_RE.search(content.strip())
    if match is None:
        return "simple", [question]
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return "simple", [question]

    route = str(data.get("route", "")).strip().lower()
    if route not in {"simple", "multi_hop", "refuse"}:
        return "simple", [question]
    if route == "refuse":
        return "refuse", []
    queries = _sanitize_queries(data.get("queries"), question)
    if route == "simple":
        return "simple", [queries[0]]
    return "multi_hop", queries


async def _plan(
    question: str, runtime_settings: dict[str, Any] | None = None
) -> tuple[AgentRoute, list[str]]:
    try:
        result = await get_llm(
            runtime_settings, purpose="router", max_output_tokens=512
        ).generate(_router_messages(question))
    except ModelBudgetExceededError:
        raise
    except Exception as exc:
        logger.warning("Agentic router failed, falling back to simple retrieve: %s", exc)
        return "simple", [question]
    return _parse_plan(result.content, question)


def _dedupe(candidates: list[Candidate]) -> list[Candidate]:
    seen: set[uuid.UUID] = set()
    merged: list[Candidate] = []
    for candidate in candidates:
        if candidate.chunk_id in seen:
            continue
        seen.add(candidate.chunk_id)
        merged.append(candidate)
    return merged


async def _search(
    db: AsyncSession,
    query: str,
    kb_ids: list[uuid.UUID] | None,
    runtime_settings: dict[str, Any] | None,
    tool_calls: list[dict],
    *,
    top_k: int | None = None,
    corrective: int = 0,
) -> list[Candidate]:
    """执行一次检索并记录 tool_call;失败回退空结果(不致命)。"""
    try:
        results = await retrieve(
            db, query, kb_ids, top_k=top_k, runtime_settings=runtime_settings
        )
        status = "ok"
    except Exception as exc:
        logger.warning("Agentic search tool failed for query %r: %s", query, exc)
        results = []
        status = "failed"
    args: dict[str, Any] = {
        "query": query,
        "kb_ids": [str(kb_id) for kb_id in kb_ids or []],
    }
    if corrective:
        args["corrective_round"] = corrective
    tool_calls.append(
        {"tool": "search_kb", "args": args, "result_count": len(results), "status": status}
    )
    return results


_MIN_SUFFICIENT_SCORE = 0.05


def _assess_retrieval(candidates: list[Candidate]) -> RetrievalQuality:
    """按原始检索信号判断充分度；单文档命中需要更强证据。"""
    if not candidates:
        return "insufficient"
    if len(candidates) < _MIN_SUFFICIENT_CANDIDATES:
        return "ambiguous"
    max_rerank = max(float(getattr(item, "rerank_score", 0.0) or 0.0) for item in candidates)
    max_vector = max(float(getattr(item, "vector_score", 0.0) or 0.0) for item in candidates)
    max_keyword = max(float(getattr(item, "keyword_score", 0.0) or 0.0) for item in candidates)
    has_raw_route_signal = max_rerank > 0.0 or max_vector > 0.0 or max_keyword > 0.0
    if has_raw_route_signal:
        if max_rerank > 0.0:
            return "ambiguous" if max_rerank < 0.15 else "sufficient"
        if max_vector < 0.35 and max_keyword < 0.5:
            return "ambiguous"
        if (
            max_vector < 0.55
            and max_keyword < 2.0
            and len({c.document_id for c in candidates}) == 1
        ):
            return "ambiguous"
    else:
        # 旧候选仅携带总分；有原始信号时不使用归一化后的融合分。
        best_fallback = max(
            max(
                float(getattr(item, "fusion_score", 0.0) or 0.0),
                float(getattr(item, "score", 0.0) or 0.0),
            )
            for item in candidates
        )
        if best_fallback < _MIN_SUFFICIENT_SCORE:
            return "ambiguous"
    return "sufficient"


def _decompose_query(query: str) -> list[str]:
    """按并列连接词/分隔标点把问题拆成子问题;无法拆分返回空列表。"""
    parts = [part.strip() for part in _CONNECTOR_RE.split(query) if part and part.strip()]
    unique: list[str] = []
    for part in parts:
        if len(part) >= 2 and part not in unique:
            unique.append(part)
    return unique if len(unique) > 1 else []


def _record_assessment(tool_calls: list[dict], stage: str, quality: str, count: int) -> None:
    tool_calls.append(
        {
            "tool": "assess_retrieval",
            "args": {"stage": stage},
            "result": {"quality": quality, "candidates": count},
            "status": "ok",
        }
    )


async def _corrective_retrieve(
    db: AsyncSession,
    question: str,
    kb_ids: list[uuid.UUID] | None,
    candidates: list[Candidate],
    runtime_settings: dict[str, Any] | None,
    tool_calls: list[dict],
    *,
    round_no: int,
) -> list[Candidate]:
    """纠正式重检索:分解问题(无法分解则用原问题)并扩大 top_k,合并去重。"""
    subqueries = _decompose_query(question) or [question]
    base_top_k = int((runtime_settings or {}).get("rerank_top_k", 8) or 8)
    expanded = max(base_top_k * 2, 12)
    merged = list(candidates)
    for subquery in subqueries:
        results = await _search(
            db, subquery, kb_ids, runtime_settings, tool_calls,
            top_k=expanded, corrective=round_no,
        )
        merged.extend(results)
    return _dedupe(merged)


async def _draft_self_check(
    question: str,
    candidates: list[Candidate],
    runtime_settings: dict[str, Any] | None,
) -> str | None:
    """Self-RAG 草稿自检:生成草稿并 claim 级校验,返回校验 status(失败返回 None)。

    草稿仅作为"是否需要补检索"的探针,其文本不外露;最终答案仍由生成链路真实流式产出。
    """
    if not candidates:
        return None
    max_gen = max(1, int((runtime_settings or {}).get("max_generation_context_chunks", 6) or 6))
    probe = candidates[:max_gen]
    try:
        draft = await get_llm(
            runtime_settings, purpose="self_rag"
        ).generate(build_chat_messages(
            question, probe,
            max_prompt_tokens=int((runtime_settings or {}).get("max_prompt_tokens", 6000)),
        ))
    except ModelBudgetExceededError:
        raise
    except Exception as exc:
        logger.warning("Self-RAG draft generation failed, skip self-check: %s", exc)
        return None
    verdict = await verify_answer_with_llm(draft.content, probe, runtime_settings=runtime_settings)
    return verdict.status


async def _self_correct(
    db: AsyncSession,
    question: str,
    candidates: list[Candidate],
    kb_ids: list[uuid.UUID] | None,
    runtime_settings: dict[str, Any] | None,
    tool_calls: list[dict],
) -> tuple[list[Candidate], str, int]:
    """CRAG 检索质量评估 + Self-RAG 草稿自检驱动的有界纠正式重检索。"""
    corrections = 0
    assessment = _assess_retrieval(candidates)
    _record_assessment(tool_calls, "post_retrieval", assessment, len(candidates))

    # CRAG:召回不足/含糊则有界重检索。
    while assessment != "sufficient" and corrections < _MAX_CORRECTION_ROUNDS:
        corrections += 1
        candidates = await _corrective_retrieve(
            db, question, kb_ids, candidates, runtime_settings, tool_calls, round_no=corrections
        )
        assessment = _assess_retrieval(candidates)
        _record_assessment(tool_calls, f"post_correction_{corrections}", assessment, len(candidates))

    # Self-RAG:仍有步数预算时,用草稿自检决定是否再纠正一次。
    if corrections < _MAX_CORRECTION_ROUNDS:
        verdict = await _draft_self_check(question, candidates, runtime_settings)
        if verdict is not None:
            tool_calls.append(
                {"tool": "self_check", "args": {}, "result": {"status": verdict}, "status": "ok"}
            )
            if verdict in {"partial", "unsupported"}:
                corrections += 1
                candidates = await _corrective_retrieve(
                    db, question, kb_ids, candidates, runtime_settings, tool_calls, round_no=corrections
                )
                assessment = _assess_retrieval(candidates)
                _record_assessment(tool_calls, "post_self_check", assessment, len(candidates))

    return candidates, assessment, corrections


async def run_agentic_rag(
    db: AsyncSession,
    question: str,
    kb_ids: list[uuid.UUID] | None,
    *,
    runtime_settings: dict[str, Any] | None = None,
) -> AgenticResult:
    route, queries = await _plan(question, runtime_settings)
    if route == "refuse":
        return AgenticResult(
            route=route,
            queries=[],
            candidates=[],
            messages=build_chat_messages(
                question, [], max_prompt_tokens=int((runtime_settings or {}).get("max_prompt_tokens", 6000))
            ),
            trace_id=str(uuid.uuid4()),
            tool_calls=[],
            assessment="refused",
        )

    collected: list[Candidate] = []
    tool_calls: list[dict] = []
    for query in queries:
        collected.extend(await _search(db, query, kb_ids, runtime_settings, tool_calls))

    candidates = _dedupe(collected)
    assessment: str = "sufficient"
    corrections = 0
    # 自纠仅在 Agentic 模式开启时启用;默认 enable_agentic=false 可回退直链路。
    if bool((runtime_settings or {}).get("enable_agentic")):
        candidates, assessment, corrections = await _self_correct(
            db, question, candidates, kb_ids, runtime_settings, tool_calls
        )

    return AgenticResult(
        route=route,
        queries=queries,
        candidates=candidates,
        messages=build_chat_messages(
            question, candidates, max_prompt_tokens=int((runtime_settings or {}).get("max_prompt_tokens", 6000))
        ),
        trace_id=str(uuid.uuid4()),
        tool_calls=tool_calls,
        assessment=assessment,
        corrections=corrections,
    )


async def regenerate_answer(
    db: AsyncSession,
    question: str,
    kb_ids: list[uuid.UUID] | None,
    candidates: list[Candidate],
    *,
    runtime_settings: dict[str, Any] | None = None,
    tool_calls: list[dict] | None = None,
    history: list[dict] | None = None,
) -> tuple[str, list[Candidate], VerificationResult]:
    """先校验草稿,不达标则有界重检索 + 重生成,仍不达标则显式拒答。

    返回 ``(最终答案文本, 最终候选, 校验结论)``。最终文本要么是已校验通过的答案,
    要么是 verifier 的兜底拒答文案(``VerificationResult.answer`` 已据 status 给出)。
    供 ``RagExecutionEngine`` 在核验完成后以 delta 形式下发——保留
    P1-4 真流式默认行为(本路径仅在 ``enable_regenerate`` 开启时启用)。
    """
    calls = tool_calls if tool_calls is not None else []

    draft = await get_llm(
        runtime_settings, purpose="regenerate"
    ).generate(
        build_chat_messages(
            question, candidates, history=history,
            max_prompt_tokens=int((runtime_settings or {}).get("max_prompt_tokens", 6000)),
        )
    )
    result = await verify_answer_with_llm(
        draft.content, candidates, runtime_settings=runtime_settings
    )
    calls.append(
        {"tool": "draft_verify", "args": {"round": 0}, "result": {"status": result.status}, "status": "ok"}
    )
    if result.supported:
        return draft.content, candidates, result

    # 一轮有界纠正:重检索扩召回 + 重生成,再校验。
    max_gen = max(1, int((runtime_settings or {}).get("max_generation_context_chunks", 6) or 6))
    new_candidates = await _corrective_retrieve(
        db, question, kb_ids, candidates, runtime_settings, calls, round_no=1
    )
    new_candidates = new_candidates[:max_gen]
    draft2 = await get_llm(
        runtime_settings, purpose="regenerate"
    ).generate(
        build_chat_messages(
            question, new_candidates, history=history,
            max_prompt_tokens=int((runtime_settings or {}).get("max_prompt_tokens", 6000)),
        )
    )
    result = await verify_answer_with_llm(
        draft2.content, new_candidates, runtime_settings=runtime_settings
    )
    calls.append(
        {"tool": "regenerate", "args": {"round": 1}, "result": {"status": result.status}, "status": "ok"}
    )
    if not result.supported:
        # 仍不达标:显式拒答(result.answer 已是兜底文案)。
        calls.append(
            {"tool": "refuse", "args": {}, "result": {"status": result.status}, "status": "ok"}
        )
    # supported → result.answer == draft2.content;否则 == 兜底拒答文案。
    return result.answer, new_candidates, result

"""可选 rerank 编排。"""
import logging
from dataclasses import replace
from typing import Any, Literal

from app.providers.gateway import get_reranker
from app.retrieval.vector_search import Candidate
from app.observability.logging import log_event
from app.observability.metrics import observe_rerank_degraded


logger = logging.getLogger(__name__)

RerankFusionMode = Literal["replace", "rrf_blend"]


async def rerank_candidates(
    query: str,
    candidates: list[Candidate],
    *,
    top_k: int,
    runtime_settings: dict[str, Any] | None = None,
    strict: bool = False,
    include_heading: bool = False,
    fusion_mode: RerankFusionMode = "replace",
    rrf_k: int = 60,
    rerank_weight: float = 0.65,
) -> list[Candidate]:
    reranker = get_reranker(runtime_settings)
    if reranker is None or not candidates:
        if strict and candidates and reranker is None:
            raise ValueError("rerank_required")
        return candidates[:top_k]

    try:
        # ``include_heading`` (run setting ``rerank_input=heading_content``)
        # prefixes the heading path, which starts with the document title.
        scores = await reranker.rerank(query, [
            f"{candidate.heading_path}\n{candidate.content}"
            if include_heading and candidate.heading_path else candidate.content
            for candidate in candidates
        ])
    except Exception as exc:  # noqa: BLE001 - retrieval can safely retain RRF ordering
        outcome = str(getattr(exc, "code", "provider_error") or "provider_error")
        observe_rerank_degraded(outcome=outcome)
        log_event(logger, "retrieval.rerank_degraded", error_code=outcome)
        if strict:
            raise
        return candidates[:top_k]
    if len(scores) != len(candidates):
        observe_rerank_degraded(outcome="invalid_response")
        log_event(logger, "retrieval.rerank_degraded", error_code="invalid_response")
        if strict:
            raise ValueError("invalid_rerank_response")
        return candidates[:top_k]

    reranked = [
        replace(candidate, rerank_score=float(score))
        for candidate, score in zip(candidates, scores)
    ]
    if fusion_mode == "rrf_blend":
        w = min(1.0, max(0.0, float(rerank_weight)))
        k = max(1, int(rrf_k))
        by_reranker = sorted(
            enumerate(reranked, start=1), key=lambda pair: (-pair[1].rerank_score, pair[0])
        )
        blend_keys = []
        for rerank_rank, (fusion_rank, candidate) in enumerate(by_reranker, start=1):
            blend = w / (k + rerank_rank) + (1.0 - w) / (k + fusion_rank)
            blend_keys.append((-blend, -candidate.rerank_score, fusion_rank))
        return [reranked[rank - 1] for _, _, rank in sorted(blend_keys)[:top_k]]

    reranked.sort(key=lambda item: item.rerank_score, reverse=True)
    return reranked[:top_k]

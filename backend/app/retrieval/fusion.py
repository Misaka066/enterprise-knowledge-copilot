"""检索结果融合。"""
import uuid
from dataclasses import replace

from app.retrieval.vector_search import Candidate


def fusion_rank_key(candidate: Candidate) -> tuple[float, float, float, str]:
    """Order only RRF ties by stronger raw evidence, then a stable id."""
    fusion_score = candidate.fusion_score or candidate.score
    return (
        -fusion_score,
        -candidate.keyword_score,
        -candidate.vector_score,
        str(candidate.chunk_id),
    )


def convex_rank_key(candidate: Candidate) -> tuple[float, float, float, float, str]:
    """Order convex ties by the best rank a query gave the chunk.

    Normalized scores tie whenever a route returns equal raw scores; without
    the rank the order would fall to the chunk id and drop the route's own.
    """
    fusion_score, *rest = fusion_rank_key(candidate)
    return (fusion_score, min(candidate.query_ranks.values(), default=float("inf")), *rest)


def rank_key_for(method: str):
    return convex_rank_key if method == "convex" else fusion_rank_key


FUSION_METHODS = ("rrf", "convex")


def rrf_fusion(
    vector_candidates: list[Candidate],
    keyword_candidates: list[Candidate],
    *,
    k: int,
    top_k: int,
    method: str = "rrf",
    vector_alpha: float = 0.7,
    keyword_norm: str = "minmax",
    bm25_confidence_floor: float = 1.0,
    vector_confidence_floor: float = 0.0,
    bm25_exclusive_boost_floor: float = 0.0,
) -> list[Candidate]:
    """Fuse the vector and keyword rankings of one query.

    ``rrf`` sums ``1 / (k + rank)`` per route. Under RRF a chunk ranked 6th to
    8th in both routes outscores the vector route's 1st hit, so a keyword
    route that matches many chunks on common words can push the answer out of
    the top k (batch 4: dev hybrid recall 0.969 against 1.0 for vectors alone).
    ``convex`` min-max normalizes each route's raw scores within this query
    and sums them weighted ``vector_alpha`` and ``1 - vector_alpha``.
    When ``keyword_norm="saturated"`` (used with unbounded BM25 scores),
    scores stay comparable to vector min-max (preserving rank spread between
    strong lexical hits) while capping overall lexical confidence by
    ``min(1.0, max_score / bm25_confidence_floor)`` so a single weak match
    never receives a full ``1.0`` when ``span == 0``.
    A positive vector confidence floor discounts queries with a weak best
    vector hit. A positive exclusive boost floor gives strong saturated BM25
    hits a separate lexical weight only when the vector route missed them.
    """
    by_chunk: dict[uuid.UUID, Candidate] = {}
    scores: dict[uuid.UUID, float] = {}
    weights = {"vector_score": vector_alpha, "keyword_score": 1.0 - vector_alpha}

    def gains(candidates: list[Candidate], field: str) -> list[float]:
        if method != "convex":
            return [1 / (k + rank) for rank in range(1, len(candidates) + 1)]
        raw = [float(getattr(candidate, field) or 0.0) for candidate in candidates]
        low, high = (min(raw), max(raw)) if raw else (0.0, 0.0)
        span = high - low
        confidence = 1.0
        weight = weights[field]
        route_weights = [weight] * len(raw)
        if field == "vector_score" and vector_confidence_floor > 0.0:
            confidence = min(1.0, max(0.0, high) / vector_confidence_floor)
        elif field == "keyword_score" and keyword_norm == "saturated":
            floor = max(1e-6, float(bm25_confidence_floor))
            confidence = min(1.0, max(0.0, high) / floor)
            if bm25_exclusive_boost_floor > 0.0:
                vector_ids = {candidate.chunk_id for candidate in vector_candidates}
                boosted_weight = min(0.55, max(weight, vector_alpha - 0.15))
                for i, candidate in enumerate(candidates):
                    if raw[i] >= bm25_exclusive_boost_floor and candidate.chunk_id not in vector_ids:
                        route_weights[i] = boosted_weight
        return [
            route_weight * confidence * ((value - low) / span if span > 0 else 1.0)
            for route_weight, value in zip(route_weights, raw)
        ]

    best_rank: dict[uuid.UUID, int] = {}

    def add(candidates: list[Candidate], field: str) -> None:
        for rank, (candidate, gain) in enumerate(zip(candidates, gains(candidates, field)), start=1):
            chunk_id = candidate.chunk_id
            scores[chunk_id] = scores.get(chunk_id, 0.0) + gain
            best_rank[chunk_id] = min(best_rank.get(chunk_id, rank), rank)
            existing = by_chunk.get(chunk_id)
            if existing is None:
                by_chunk[chunk_id] = candidate
                existing = candidate
            if field == "vector_score" and candidate.vector_score:
                by_chunk[chunk_id] = replace(existing, vector_score=candidate.vector_score)
            if field == "keyword_score" and candidate.keyword_score:
                by_chunk[chunk_id] = replace(existing, keyword_score=candidate.keyword_score)

    add(vector_candidates, "vector_score")
    add(keyword_candidates, "keyword_score")

    fused = [
        replace(candidate, score=score, fusion_score=score)
        for chunk_id, candidate in by_chunk.items()
        for score in [scores[chunk_id]]
    ]
    if method == "convex":
        fused.sort(key=lambda candidate: (
            fusion_rank_key(candidate)[0], best_rank[candidate.chunk_id], *fusion_rank_key(candidate)[1:]
        ))
    else:
        fused.sort(key=fusion_rank_key)
    return fused[:top_k]

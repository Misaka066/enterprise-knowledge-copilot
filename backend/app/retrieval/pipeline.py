"""检索编排。

后续扩展点:query rewrite -> contextual retrieval -> compress。
"""
import uuid
from dataclasses import replace
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import isolated_read_session
from app.evaluation.capture import record_module_input
from app.providers.gateway import get_embedder
from app.providers.resilience import retry_read_async
from app.retrieval.coverage import prioritize_query_coverage
from app.retrieval.fusion import rank_key_for, rrf_fusion
from app.retrieval.keyword_search import keyword_search
from app.retrieval.neighbors import expand_same_section_neighbors
from app.retrieval.rerank import rerank_candidates
from app.retrieval.vector_search import Candidate, vector_search
from app.retrieval.snapshot_scope import current_snapshot_versions
from app.services.settings_service import get_effective_settings


RetrievalMode = Literal["hybrid", "vector", "keyword"]


async def retrieve(
    db: AsyncSession,
    query: str,
    kb_ids: list[uuid.UUID] | None,
    *,
    top_k: int | None = None,
    runtime_settings: dict[str, Any] | None = None,
    extra_candidates: list[Candidate] | None = None,
    retrieval_mode: RetrievalMode = "hybrid",
    strict_rerank: bool = False,
    preview_version_ids: list[uuid.UUID] | None = None,
) -> list[Candidate]:
    return await retrieve_many(
        db,
        [query],
        kb_ids,
        query_for_rerank=query,
        top_k=top_k,
        runtime_settings=runtime_settings,
        extra_candidates=extra_candidates,
        retrieval_mode=retrieval_mode,
        strict_rerank=strict_rerank,
        preview_version_ids=preview_version_ids,
    )


async def _runtime(db, runtime_settings):
    if runtime_settings is not None:
        return runtime_settings

    async def load_runtime_settings():
        async with isolated_read_session(db) as read_db:
            return await get_effective_settings(read_db)

    return await retry_read_async(load_runtime_settings)


async def recall_candidates(
    db: AsyncSession,
    queries: list[str],
    kb_ids: list[uuid.UUID] | None,
    *,
    top_k: int | None = None,
    runtime_settings: dict[str, Any] | None = None,
    extra_candidates: list[Candidate] | None = None,
    retrieval_mode: RetrievalMode = "hybrid",
    preview_version_ids: list[uuid.UUID] | None = None,
    pool_per_query: int | None = None,
    keyword_queries: list[str] | None = None,
    lexical_anchors: list[str] | None = None,
) -> list[Candidate]:
    """真实重排前边界：批量 embedding、检索、融合及候选池裁剪；不重排/扩邻居。"""
    if current_snapshot_versions() is not None and preview_version_ids:
        raise ValueError("snapshot_preview_mutually_exclusive")
    if retrieval_mode not in {"hybrid", "vector", "keyword"}:
        raise ValueError("unsupported retrieval mode")
    runtime_settings = await _runtime(db, runtime_settings)
    snapshot_ids = current_snapshot_versions()
    if snapshot_ids is not None:
        if runtime_settings.get("enable_graphrag"):
            raise ValueError("snapshot_graphrag_unsupported")
        extra_candidates = [c for c in (extra_candidates or []) if c.document_version_id in snapshot_ids]
    cleaned: list[str] = []
    cleaned_keyword: list[str] = []
    seen_queries: set[str] = set()
    for index, raw_query in enumerate(queries):
        q = raw_query.strip()
        if not q or q in seen_queries:
            continue
        seen_queries.add(q)
        cleaned.append(q)
        kw_q = (
            keyword_queries[index].strip()
            if keyword_queries is not None and index < len(keyword_queries) and keyword_queries[index].strip()
            else q
        )
        cleaned_keyword.append(kw_q)
    if not cleaned:
        return []
    anchors = list(
        dict.fromkeys(str(item).strip() for item in (lexical_anchors or []) if str(item).strip())
    )
    keyword_mode = str(runtime_settings.get("keyword_search_mode") or settings.keyword_search_mode)
    section_weight = float(runtime_settings.get("keyword_section_weight", settings.keyword_section_weight))
    doc_weight = min(
        0.3,
        max(0.0, float(runtime_settings.get("keyword_doc_weight", settings.keyword_doc_weight))),
    )
    final_top_k = top_k or int(runtime_settings["rerank_top_k"])
    if pool_per_query is None:
        pool_per_query = max(final_top_k, int(runtime_settings["rerank_top_k"]))
        if str(runtime_settings.get("rerank_provider") or "none") != "none":
            raw_pool_size = runtime_settings.get("rerank_pool_size")
            configured_pool = (
                settings.rerank_pool_size if raw_pool_size is None else int(raw_pool_size)
            )
            pool_per_query = max(pool_per_query, max(0, configured_pool))
    record_module_input(
        "retrieval", queries=cleaned, kb_ids=kb_ids, top_k=final_top_k,
        extra_candidates=extra_candidates or [], retrieval_mode=retrieval_mode,
        snapshot_version_ids=snapshot_ids, preview_version_ids=preview_version_ids or [],
        pool_per_query=pool_per_query,
        neighbor_expansion_chunks=int(runtime_settings.get("neighbor_expansion_chunks", 0) or 0),
        **({"keyword_queries": cleaned_keyword} if cleaned_keyword != cleaned else {}),
        **({"lexical_anchors": anchors} if anchors else {}),
    )
    # Offline ablations reuse the production candidate, permission and ranking
    # path. Keyword-only retrieval must not invoke an embedding provider.
    embeddings = (
        [None] * len(cleaned)
        if retrieval_mode == "keyword"
        else await get_embedder(runtime_settings).embed(cleaned)
    )
    if len(embeddings) != len(cleaned):
        raise RuntimeError("query embedding 数量与检索查询数量不一致")

    search_kwargs = (
        {"preview_version_ids": list(preview_version_ids)} if preview_version_ids else {}
    )
    keyword_extra_kwargs: dict[str, Any] = dict(search_kwargs)
    if keyword_mode != "legacy_ts_rank":
        keyword_extra_kwargs["mode"] = keyword_mode
        keyword_extra_kwargs["section_weight"] = section_weight
        if doc_weight > 0.0:
            keyword_extra_kwargs["doc_weight"] = doc_weight
    if anchors:
        keyword_extra_kwargs["extra_anchors"] = anchors
    keyword_norm = "saturated" if keyword_mode == "bm25_section" else "minmax"
    fusion_extra_kwargs: dict[str, Any] = (
        {"vector_confidence_floor": 0.45, "bm25_exclusive_boost_floor": 6.0}
        if keyword_norm == "saturated"
        else {}
    )

    async def load_candidates() -> tuple[list[list[Candidate]], dict[uuid.UUID, Candidate]]:
        # Every retry receives a fresh isolated read session. Retrying an
        # invalidated AsyncSession is unsafe after a transport interruption.
        per_query_rankings: list[list[Candidate]] = []
        merged: dict[uuid.UUID, Candidate] = {
            candidate.chunk_id: replace(
                candidate,
                fusion_score=candidate.fusion_score or candidate.score,
                query_ranks={},
            )
            for candidate in extra_candidates or []
        }
        # finding-10 评估结果:维持串行。SQLAlchemy AsyncSession 不支持并发操作,
        # 而 asyncio.gather 配合每次新开 isolated_read_session 又会引入连接池
        # checkout/checkin 开销,大于 pgvector+FTS 两次顺序读取的节省。真正的
        # 并发应在连接池层面做(增加池大小)而不是在 session 层面拆分。
        async with isolated_read_session(db) as read_db:
            for query, kw_query, query_embedding in zip(cleaned, cleaned_keyword, embeddings):
                vector_candidates = (
                    await vector_search(
                        read_db,
                        query_embedding,
                        kb_ids,
                        int(runtime_settings["vector_top_k"]),
                        **search_kwargs,
                    )
                    if retrieval_mode != "keyword"
                    else []
                )
                keyword_candidates = (
                    await keyword_search(
                        read_db,
                        kw_query,
                        kb_ids,
                        int(runtime_settings["keyword_top_k"]),
                        **keyword_extra_kwargs,
                    )
                    if retrieval_mode != "vector"
                    else []
                )
                fused = rrf_fusion(
                    vector_candidates,
                    keyword_candidates,
                    k=int(runtime_settings["rrf_k"]),
                    top_k=pool_per_query,
                    method=str(runtime_settings.get("fusion_method") or settings.fusion_method),
                    vector_alpha=float(runtime_settings.get("fusion_vector_alpha", 0.7)),
                    keyword_norm=keyword_norm,
                    **fusion_extra_kwargs,
                )
                fused = [
                    replace(candidate, query_ranks={query: rank})
                    for rank, candidate in enumerate(fused, start=1)
                ]
                per_query_rankings.append(fused)
                for candidate in fused:
                    existing = merged.get(candidate.chunk_id)
                    if existing is None:
                        merged[candidate.chunk_id] = candidate
                        continue
                    fusion_score = existing.fusion_score + candidate.fusion_score
                    merged[candidate.chunk_id] = replace(
                        existing,
                        score=fusion_score,
                        fusion_score=fusion_score,
                        vector_score=max(existing.vector_score, candidate.vector_score),
                        keyword_score=max(existing.keyword_score, candidate.keyword_score),
                        query_ranks={**existing.query_ranks, **candidate.query_ranks},
                    )
        return per_query_rankings, merged

    per_query_rankings, merged = await retry_read_async(load_candidates)

    rank_key = rank_key_for(str(runtime_settings.get("fusion_method") or settings.fusion_method))
    globally_ranked = sorted(merged.values(), key=rank_key)
    sources: list[list[Candidate]] = []
    if extra_candidates:
        sources.append(
            sorted(extra_candidates, key=rank_key)
        )
    sources.extend(per_query_rankings)

    # Keep every planned subquery represented before filling by global fusion
    # score. Without a remote reranker, a globally sorted OR-query pool can be
    # monopolized by one chunk that repeats common terms across all subqueries,
    # dropping the distinct evidence needed for multi-hop answers.
    pool: list[Candidate] = []
    seen: set[uuid.UUID] = set()
    for rank in range(max((len(source) for source in sources), default=0)):
        for source in sources:
            if rank >= len(source):
                continue
            chunk_id = source[rank].chunk_id
            if chunk_id in seen or chunk_id not in merged:
                continue
            seen.add(chunk_id)
            pool.append(merged[chunk_id])
    for candidate in globally_ranked:
        if candidate.chunk_id in seen:
            continue
        seen.add(candidate.chunk_id)
        pool.append(candidate)

    pool = pool[: pool_per_query * max(1, len(sources))]
    return pool


async def retrieve_many(
    db: AsyncSession,
    queries: list[str],
    kb_ids: list[uuid.UUID] | None,
    *,
    query_for_rerank: str | None = None,
    top_k: int | None = None,
    runtime_settings: dict[str, Any] | None = None,
    extra_candidates: list[Candidate] | None = None,
    retrieval_mode: RetrievalMode = "hybrid",
    strict_rerank: bool = False,
    return_pool: bool = False,
    preview_version_ids: list[uuid.UUID] | None = None,
    keyword_queries: list[str] | None = None,
    lexical_anchors: list[str] | None = None,
) -> list[Candidate]:
    """生产链路复用同一召回边界，再重排、覆盖选择及结构邻居扩展。"""
    if current_snapshot_versions() is not None and preview_version_ids:
        raise ValueError("snapshot_preview_mutually_exclusive")
    if retrieval_mode not in {"hybrid", "vector", "keyword"}:
        raise ValueError("unsupported retrieval mode")
    runtime_settings = await _runtime(db, runtime_settings)
    pool = await recall_candidates(
        db, queries, kb_ids, top_k=top_k, runtime_settings=runtime_settings,
        extra_candidates=extra_candidates, retrieval_mode=retrieval_mode,
        preview_version_ids=preview_version_ids,
        keyword_queries=keyword_queries,
        lexical_anchors=lexical_anchors,
    )
    cleaned = list(dict.fromkeys(query.strip() for query in queries if query.strip()))
    if not cleaned:
        return []
    final_top_k = top_k or int(runtime_settings["rerank_top_k"])
    rerank_input = str(runtime_settings.get("rerank_input") or settings.rerank_input)
    if rerank_input not in {"content", "heading_content"}:
        rerank_input = settings.rerank_input
    include_heading = rerank_input == "heading_content"
    rerank_fusion_mode = str(
        runtime_settings.get("rerank_fusion_mode") or settings.rerank_fusion_mode
    )
    if rerank_fusion_mode not in {"replace", "rrf_blend"}:
        rerank_fusion_mode = settings.rerank_fusion_mode
    rerank_fusion: dict[str, Any] = {"fusion_mode": rerank_fusion_mode}
    if rerank_fusion_mode == "rrf_blend":
        rerank_fusion["rrf_k"] = int(runtime_settings.get("rrf_k", settings.rrf_k))
    record_module_input(
        "rerank", query=query_for_rerank or cleaned[0], candidates=pool,
        top_k=len(pool), include_heading=include_heading, **rerank_fusion,
    )
    reranked = await rerank_candidates(
        query_for_rerank or cleaned[0],
        pool,
        top_k=len(pool),
        runtime_settings=runtime_settings,
        include_heading=include_heading,
        **rerank_fusion,
        **({"strict": True} if strict_rerank or (
            runtime_settings.get("_evaluation_modules")
            and runtime_settings.get("rerank_provider", "none") != "none"
        ) else {}),
    )
    selected = reranked if return_pool else prioritize_query_coverage(reranked, cleaned)[:final_top_k]
    neighbor_budget = int(runtime_settings.get("neighbor_expansion_chunks", 0) or 0)
    if neighbor_budget > 0 and selected:
        # Structural expansion after ranking and selection: ``top_k`` bounds
        # the hits, the neighbour budget bounds what rides along with them, and
        # neighbours never take part in fusion or rerank scoring. The engine's
        # packer still enforces the generation context limit on the pool.
        async def load_neighbors() -> list[Candidate]:
            async with isolated_read_session(db) as read_db:
                return await expand_same_section_neighbors(
                    read_db,
                    selected,
                    kb_ids,
                    budget=neighbor_budget,
                    preview_version_ids=preview_version_ids,
                )

        selected = await retry_read_async(load_neighbors)
    return selected

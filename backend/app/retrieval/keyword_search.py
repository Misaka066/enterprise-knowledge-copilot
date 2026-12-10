"""PostgreSQL FTS 关键词检索（支持 legacy ts_rank_cd 与原生 Okapi BM25 + 章节聚合）。"""
import uuid

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.redaction import redact_text_value
from app.models.chunk import Chunk
from app.models.document import Document
from app.retrieval.bm25 import (
    CorpusLexicalStats,
    LexicalCandidateRecord,
    score_candidates_with_section_bm25,
)
from app.retrieval.segmentation import lexical_query_tokens, query_tokens
from app.retrieval.vector_search import Candidate, served_version_condition

_MAX_BM25_QUERY_TERMS = 32


def _build_stmt(
    ts_query,
    kb_ids: list[uuid.UUID] | None,
    top_k: int,
    preview_version_ids: list[uuid.UUID] | None = None,
    *,
    include_filename: bool = False,
) -> Select:
    rank = func.ts_rank_cd(Chunk.fts_vector, ts_query).label("rank")
    columns = (Chunk, rank, Document.filename) if include_filename else (Chunk, rank)
    stmt = (
        select(*columns)
        .join(Document, Document.id == Chunk.document_id)
        .where(
            Chunk.fts_vector.isnot(None),
            Chunk.fts_vector.op("@@")(ts_query),
            served_version_condition(preview_version_ids),
        )
        .order_by(rank.desc())
        .limit(top_k)
    )
    if kb_ids is not None:
        stmt = stmt.where(Chunk.knowledge_base_id.in_(kb_ids))
    return stmt


def _chunk_to_candidate(chunk: Chunk, keyword_score: float) -> Candidate:
    return Candidate(
        chunk_id=chunk.id,
        document_id=chunk.document_id,
        document_version_id=chunk.document_version_id,
        knowledge_base_id=chunk.knowledge_base_id,
        seq=chunk.seq,
        content=chunk.content,
        heading_path=chunk.heading_path,
        page_from=chunk.page_from,
        page_to=chunk.page_to,
        score=keyword_score,
        keyword_score=keyword_score,
        block_type=chunk.block_type,
        asset_id=chunk.asset_id,
        source_ref=chunk.source_ref,
        parser_name=chunk.parser_name,
        parse_confidence=chunk.parse_confidence,
        bbox=chunk.bbox,
        char_start=int(getattr(chunk, "char_start", 0) or 0),
        char_end=int(getattr(chunk, "char_end", 0) or 0),
    )


def _to_candidates(rows) -> list[Candidate]:
    return [_chunk_to_candidate(chunk, float(score)) for chunk, score in rows.all()]


def _aliases_from_chunk(chunk: Chunk) -> str:
    metadata = getattr(chunk, "block_metadata", None)
    if not isinstance(metadata, dict):
        return ""
    raw = metadata.get("lexical_aliases")
    if not isinstance(raw, list):
        return ""
    return " ".join(str(item).strip() for item in raw if str(item).strip())


def _has_correction(chunk: Chunk) -> bool:
    metadata = chunk.block_metadata
    correction = metadata.get("correction") if isinstance(metadata, dict) else None
    return isinstance(correction, dict) and correction.get("applied") is True


async def _load_corpus_stats(
    db: AsyncSession,
    tokens: list[str],
    kb_ids: list[uuid.UUID] | None,
    preview_version_ids: list[uuid.UUID] | None,
) -> CorpusLexicalStats:
    """在当前权限与在用版本约束下，用单条聚合 SQL 计算总文档数、平均长与各词 DF。"""
    df_columns = [
        func.count(Chunk.id)
        .filter(Chunk.fts_vector.op("@@")(func.to_tsquery("simple", token)))
        .label(f"df_{index}")
        for index, token in enumerate(tokens)
    ]
    stmt = (
        select(
            func.count(Chunk.id).label("total_docs"),
            func.coalesce(func.avg(Chunk.token_count), 128.0).label("avg_doc_len"),
            *df_columns,
        )
        .join(Document, Document.id == Chunk.document_id)
        .where(
            Chunk.fts_vector.isnot(None),
            served_version_condition(preview_version_ids),
        )
    )
    if kb_ids is not None:
        stmt = stmt.where(Chunk.knowledge_base_id.in_(kb_ids))
    result = await db.execute(stmt)
    row = result.one()
    total_docs = max(1, int(row[0] or 0))
    avg_doc_len = max(1.0, float(row[1] or 128.0))
    doc_freqs = {
        token: int(row[2 + index] or 0)
        for index, token in enumerate(tokens)
    }
    return CorpusLexicalStats(
        total_docs=total_docs,
        avg_doc_len=avg_doc_len,
        doc_freqs=doc_freqs,
    )


async def _bm25_section_search(
    db: AsyncSession,
    query: str,
    kb_ids: list[uuid.UUID] | None,
    top_k: int,
    *,
    preview_version_ids: list[uuid.UUID] | None = None,
    extra_anchors: list[str] | None = None,
    section_weight: float = 0.35,
    doc_weight: float = 0.0,
) -> list[Candidate]:
    tokens = lexical_query_tokens(query, extra_anchors=extra_anchors)[:_MAX_BM25_QUERY_TERMS]
    recall_limit = min(max(top_k * 4, 80), 200)
    raw_rows = []
    if tokens:
        ts_query = func.to_tsquery("simple", " | ".join(tokens))
        rows = await db.execute(
            _build_stmt(
                ts_query,
                kb_ids,
                recall_limit,
                preview_version_ids,
                include_filename=True,
            )
        )
        raw_rows = rows.all()
    if not raw_rows:
        fallback_query = func.websearch_to_tsquery("simple", query)
        rows = await db.execute(
            _build_stmt(
                fallback_query,
                kb_ids,
                recall_limit,
                preview_version_ids,
                include_filename=True,
            )
        )
        raw_rows = rows.all()
    if not raw_rows:
        return []
    if not tokens:
        return [_chunk_to_candidate(chunk, float(score)) for chunk, score, _ in raw_rows[:top_k]]

    stats = await _load_corpus_stats(db, tokens, kb_ids, preview_version_ids)
    if len(raw_rows) >= recall_limit:
        # 初召回的 ts_rank_cd 不考虑 IDF；仅在候选池已满时为锚点和稀有词补查一次。
        anchor_terms = set(lexical_query_tokens("", extra_anchors=extra_anchors)) if extra_anchors else set()
        rescue_tokens = sorted(
            (term for term in tokens if stats.doc_freqs.get(term, 0) > 0),
            key=lambda term: (term not in anchor_terms, stats.doc_freqs.get(term, 0)),
        )[:5]
        if rescue_tokens:
            rows = await db.execute(
                _build_stmt(
                    func.to_tsquery("simple", " | ".join(rescue_tokens)),
                    kb_ids,
                    min(60, recall_limit),
                    preview_version_ids,
                    include_filename=True,
                )
            )
            seen_ids = {chunk.id for chunk, _, _ in raw_rows}
            for row in rows.all():
                if row[0].id not in seen_ids:
                    seen_ids.add(row[0].id)
                    raw_rows.append(row)

    records = [
        LexicalCandidateRecord(
            candidate=_chunk_to_candidate(chunk, float(score)),
            filename=redact_text_value(str(filename or ""))[0],
            aliases=_aliases_from_chunk(chunk),
            corrected=_has_correction(chunk),
        )
        for chunk, score, filename in raw_rows
    ]
    ranked = score_candidates_with_section_bm25(
        records,
        tokens,
        stats,
        section_weight=section_weight,
        doc_weight=doc_weight,
    )
    return ranked[:top_k]


async def keyword_search(
    db: AsyncSession,
    query: str,
    kb_ids: list[uuid.UUID] | None,
    top_k: int,
    *,
    preview_version_ids: list[uuid.UUID] | None = None,
    mode: str = "legacy_ts_rank",
    extra_anchors: list[str] | None = None,
    section_weight: float = 0.35,
    doc_weight: float = 0.0,
) -> list[Candidate]:
    if kb_ids == [] or not query.strip():
        return []

    if mode == "bm25_section":
        return await _bm25_section_search(
            db,
            query,
            kb_ids,
            top_k,
            preview_version_ids=preview_version_ids,
            extra_anchors=extra_anchors,
            section_weight=section_weight,
            doc_weight=doc_weight,
        )

    # 召回优先:先用 jieba 切词后的 token 以 OR 拼成 to_tsquery —— 中文整句经
    # 索引侧切词后才有部分匹配能力,这条路径才能命中(见 retrieval.segmentation)。
    combined_query = (
        f"{query} {' '.join(extra_anchors)}" if extra_anchors else query
    )
    tokens = query_tokens(combined_query)
    if tokens:
        ts_query = func.to_tsquery("simple", " | ".join(tokens))
        rows = await db.execute(_build_stmt(ts_query, kb_ids, top_k, preview_version_ids))
        candidates = _to_candidates(rows)
        if candidates:
            return candidates

    # 回退:切词无 token(纯标点)或分词路径无命中时,走 websearch 解析。
    fallback_query = func.websearch_to_tsquery("simple", query)
    rows = await db.execute(_build_stmt(fallback_query, kb_ids, top_k, preview_version_ids))
    return _to_candidates(rows)

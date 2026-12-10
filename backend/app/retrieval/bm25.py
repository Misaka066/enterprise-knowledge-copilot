"""纯 Python Okapi BM25 与章节级大粒度词法打分（R-102 / R-103）。

设计约束：
- 零新外部依赖、零新数据库扩展镜像，与 PostgreSQL 16 原生 GIN 初召回配合使用；
- 在初召回池上按 ``(document_version_id, heading_path)`` 实时聚合章节词频，捕获
  跨片段词共现，同时保留 Chunk 级排序精度与溯源能力。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
import math
import re
import uuid

from app.retrieval.segmentation import _IDENTIFIER_RE, _TOKEN_RE, _expand_identifier_subtokens, segment
from app.retrieval.vector_search import Candidate


@dataclass(frozen=True)
class CorpusLexicalStats:
    total_docs: int
    avg_doc_len: float
    doc_freqs: dict[str, int]


@dataclass(frozen=True)
class LexicalCandidateRecord:
    candidate: Candidate
    filename: str = ""
    aliases: str = ""
    corrected: bool = False


@dataclass
class _DocumentTerms:
    filename: str
    entries: list[tuple[LexicalCandidateRecord, Counter[str]]] = field(default_factory=list)
    alias_tf: Counter[str] = field(default_factory=Counter)


def idf(df: int, total_docs: int) -> float:
    """标准平滑 Okapi BM25 IDF（恒非负、随 df 严格单调递减）。"""
    n = max(1, int(total_docs))
    freq = min(max(0, int(df)), n)
    return math.log(1.0 + (n - freq + 0.5) / (freq + 0.5))


def tokenize_with_tf(text: str) -> Counter[str]:
    """切词并保留词频（用于文档侧 TF 统计，与 lexical_query_tokens 词表对齐）。"""
    if not text or not text.strip():
        return Counter()
    counts: Counter[str] = Counter()
    segmented = segment(text)
    for raw in segmented.split():
        for match in _TOKEN_RE.findall(raw):
            counts[match.lower()] += 1
    for match in _IDENTIFIER_RE.finditer(text):
        ident = match.group(0)
        if "_" in ident and re.fullmatch(r"[0-9A-Za-z_]+", ident):
            counts[ident.lower()] += 1
        for sub in _expand_identifier_subtokens(ident):
            counts[sub] += 1
    return counts


def score_term_counts(
    query_terms: list[str],
    term_freqs: dict[str, float],
    doc_len: float,
    stats: CorpusLexicalStats,
    *,
    k1: float = 1.2,
    b: float = 0.75,
) -> float:
    """基于给定词频、文档长度和语料 DF/IDF 计算标准 Okapi BM25 分数。"""
    if not query_terms or not term_freqs:
        return 0.0
    avgdl = max(1.0, float(stats.avg_doc_len))
    dl = max(1.0, float(doc_len))
    norm = k1 * (1.0 - b + b * (dl / avgdl))
    score = 0.0
    for term in query_terms:
        tf = float(term_freqs.get(term, 0.0))
        if tf <= 0.0:
            continue
        term_idf = idf(stats.doc_freqs.get(term, 0), stats.total_docs)
        score += term_idf * (tf * (k1 + 1.0)) / (tf + norm)
    return score


def _section_key(candidate: Candidate) -> tuple[uuid.UUID, str]:
    heading = (candidate.heading_path or "").strip()
    if heading:
        return (candidate.document_version_id, heading)
    return (candidate.document_version_id, f"__page_{int(candidate.page_from or 0)}")


def _aggregate_section_body(
    entries: list[tuple[LexicalCandidateRecord, Counter[str]]],
) -> tuple[Counter[str], float]:
    """仅用与正文对应的字符区间去重；修订后的来源坐标只用于溯源。"""
    spanned: list[tuple[Candidate, Counter[str]]] = []
    total_tf: Counter[str] = Counter()
    total_len = 0.0
    for record, body_tf in entries:
        cand = record.candidate
        if not record.corrected and cand.char_end > cand.char_start:
            spanned.append((cand, body_tf))
        else:
            total_tf.update(body_tf)
            total_len += float(sum(body_tf.values()))
    spanned.sort(key=lambda item: (item[0].char_start, item[0].char_end, item[0].seq))

    covered_end: int | None = None
    for cand, body_tf in spanned:
        if covered_end is None or cand.char_start >= covered_end:
            total_tf.update(body_tf)
            total_len += float(sum(body_tf.values()))
            covered_end = cand.char_end
            continue
        if cand.char_end <= covered_end:
            continue
        overlap_chars = covered_end - cand.char_start
        unique_text = cand.content[min(len(cand.content), overlap_chars) :]
        unique_tf = tokenize_with_tf(unique_text)
        total_tf.update(unique_tf)
        total_len += float(sum(unique_tf.values()))
        covered_end = cand.char_end

    return total_tf, total_len


def score_candidates_with_section_bm25(
    records: list[LexicalCandidateRecord],
    query_terms: list[str],
    stats: CorpusLexicalStats,
    *,
    section_weight: float = 0.35,
    doc_weight: float = 0.0,
    k1: float = 1.2,
    b: float = 0.75,
    title_boost: float = 2.0,
    alias_boost: float = 0.8,
) -> list[Candidate]:
    """融合候选块与章节 BM25 分数；doc_weight 大于零时，同一文档版本的不同章节也可贡献匹配。"""
    if not records:
        return []
    unique_terms = list(dict.fromkeys(term.lower() for term in query_terms if term.strip()))
    if not unique_terms:
        return [record.candidate for record in records]

    clamped_section_weight = min(0.8, max(0.0, float(section_weight)))
    clamped_doc_weight = min(
        0.3, max(0.0, float(doc_weight)), max(0.0, 0.85 - clamped_section_weight)
    )
    chunk_weight = max(0.0, 1.0 - clamped_section_weight - clamped_doc_weight)

    def score_fields(
        body_tf: Counter[str],
        body_len: float,
        title_tf: Counter[str],
        alias_tf: Counter[str],
        field_stats: CorpusLexicalStats,
    ) -> float:
        weighted_tf = {}
        for term in unique_terms:
            tf = body_tf[term] + title_boost * title_tf[term] + alias_boost * alias_tf[term]
            if tf > 0.0:
                weighted_tf[term] = tf
        return score_term_counts(
            unique_terms, weighted_tf, max(1.0, body_len + sum(title_tf.values())),
            field_stats, k1=k1, b=b,
        )

    documents: dict[uuid.UUID, _DocumentTerms] = {}
    chunk_scores: list[float] = []
    section_entries: dict[tuple[uuid.UUID, str], list[tuple[LexicalCandidateRecord, Counter[str]]]] = {}
    section_title_tf: dict[tuple[uuid.UUID, str], Counter[str]] = {}
    section_alias_tf: dict[tuple[uuid.UUID, str], Counter[str]] = {}
    section_counts: dict[tuple[uuid.UUID, str], int] = {}

    for record in records:
        cand = record.candidate
        title_tf = tokenize_with_tf(f"{record.filename} {cand.heading_path}".strip())
        body_tf = tokenize_with_tf(cand.content)
        alias_tf = tokenize_with_tf(record.aliases)

        chunk_scores.append(score_fields(body_tf, sum(body_tf.values()), title_tf, alias_tf, stats))

        if clamped_doc_weight > 0.0:
            doc_id = cand.document_version_id
            if doc_id not in documents:
                documents[doc_id] = _DocumentTerms(record.filename)
            doc = documents[doc_id]
            doc.entries.append((record, body_tf))
            # 同一别名可能附在多个块上，保留词频最大值，避免按块数放大。
            doc.alias_tf |= alias_tf

        key = _section_key(cand)
        if key not in section_entries:
            section_entries[key] = []
            section_title_tf[key] = title_tf
            section_alias_tf[key] = Counter()
            section_counts[key] = 0
        section_entries[key].append((record, body_tf))
        section_alias_tf[key].update(alias_tf)
        section_counts[key] += 1

    section_scores: dict[tuple[uuid.UUID, str], float] = {}
    if clamped_section_weight > 0.0:
        avg_chunks_per_section = (
            sum(section_counts.values()) / max(1, len(section_counts))
        )
        section_stats = CorpusLexicalStats(
            total_docs=stats.total_docs,
            avg_doc_len=max(1.0, stats.avg_doc_len * avg_chunks_per_section),
            doc_freqs=stats.doc_freqs,
        )
        for key, entries in section_entries.items():
            body_counter, body_len = _aggregate_section_body(entries)
            section_scores[key] = score_fields(
                body_counter, body_len, section_title_tf[key], section_alias_tf[key], section_stats
            )

    doc_scores: dict[uuid.UUID, float] = {}
    if clamped_doc_weight > 0.0:
        avg_chunks_per_doc = len(records) / len(documents)
        doc_stats = CorpusLexicalStats(
            total_docs=stats.total_docs,
            avg_doc_len=max(1.0, stats.avg_doc_len * avg_chunks_per_doc),
            doc_freqs=stats.doc_freqs,
        )
        for doc_id, doc in documents.items():
            body_counter, body_len = _aggregate_section_body(doc.entries)
            title_counter = tokenize_with_tf(doc.filename)
            for heading in {(record.candidate.heading_path or "").strip() for record, _ in doc.entries}:
                title_counter.update(tokenize_with_tf(heading))
            doc_scores[doc_id] = score_fields(
                body_counter, body_len, title_counter, doc.alias_tf, doc_stats
            )

    scored: list[tuple[float, float, str, Candidate]] = []
    for record, chunk_score in zip(records, chunk_scores):
        cand = record.candidate
        sec_score = section_scores.get(_section_key(cand), 0.0)
        final_score = chunk_weight * chunk_score + clamped_section_weight * sec_score
        if clamped_doc_weight > 0.0:
            final_score += clamped_doc_weight * doc_scores[cand.document_version_id]
        updated = replace(cand, score=final_score, keyword_score=final_score)
        scored.append((final_score, chunk_score, str(cand.chunk_id), updated))

    scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
    return [item[3] for item in scored]

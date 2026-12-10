"""四臂公平检索对照与 MaxIDF 诊断分桶脚本（R-105，对照 arXiv:2611.20455）。

功能：
- 加载任意 multi_document 套件（如 it_ops_lexical_stress_v1 或 it_ops_multiformat_v1），
  使用项目真实的解析、切块、contextualizer、分词、BM25+章节聚合与凸组合融合代码；
- 在同一语料与同一锚点标签规则下并行运行多臂公平对照：
  1. legacy_lexical       : 旧词法基线（含 320 字共享摘录 + 无 IDF 简单 TF + 未清洗模板）
  2. fair_lexical_bm25    : 公平词法基线（剥离摘录 + 标题/正文分权 + 模板清洗 + Okapi BM25 + 章节共现）
  3. gen_then_grep_bm25   : 锚点扩展词法（fair_lexical_bm25 + suggested_lexical_anchors）
  4. dense_only           : 纯向量基线（本地 DevEmbedder 或自定义向量器）
  5. hybrid_bm25          : 向量 + fair_lexical_bm25（饱和凸组合融合）
  6. hybrid_bm25_anchors  : 向量 + gen_then_grep_bm25（双路分流，饱和凸组合融合）
- 输出 Recall@10、MRR@10、nDCG@10、按 category 分组（含 paired_raw_template vs paired_curated），
  以及按查询-证据共享词 MaxIDF 分桶（low / mid / high）的对比表。

运行（在 backend/ 目录）：
    PYTHONPATH=. uv run --locked python -m scripts.retrieval_ablation \
        --suite evals/it_ops_lexical_stress_v1/manifest.json --split dev
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
import math
from pathlib import Path
import unicodedata
import uuid
from typing import Any

from app.evaluation.suite import EvaluationSuite, load_evaluation_suite
from app.ingestion.chunker import chunk_document
from app.ingestion.contextualizer import build_contextualized_content
from app.ingestion.loader import load_and_parse
from app.providers.dev import DevEmbedding
from app.retrieval.bm25 import (
    CorpusLexicalStats,
    LexicalCandidateRecord,
    idf,
    score_candidates_with_section_bm25,
    tokenize_with_tf,
)
from app.retrieval.fusion import rrf_fusion
from app.retrieval.segmentation import lexical_query_tokens, query_tokens
from app.retrieval.vector_search import Candidate
from app.services.eval_service import compute_retrieval_rank_metrics as compute_rank_metrics


@dataclass(frozen=True)
class IndexedChunk:
    candidate: Candidate
    suite_document_id: str
    filename: str
    contextual_text: str
    legacy_tf: Counter[str]
    clean_tokens: set[str]
    embedding: list[float]


def _norm_quote(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text or "").casefold().split())


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


async def _build_offline_index(
    suite: EvaluationSuite,
    *,
    max_tokens: int = 160,
    overlap_tokens: int = 24,
    include_excerpt: bool = True,
) -> tuple[list[IndexedChunk], CorpusLexicalStats]:
    embedder = DevEmbedding(dim=256)
    records: list[tuple[Candidate, str, str, str]] = []
    for doc in suite.documents:
        raw_bytes = doc.path.read_bytes()
        parsed = load_and_parse(doc.path.name, doc.mime_type, raw_bytes)
        drafts = chunk_document(parsed, max_tokens=max_tokens, overlap_tokens=overlap_tokens)
        doc_uuid = uuid.uuid5(uuid.NAMESPACE_URL, f"{suite.suite_name}:{doc.document_id}")
        ver_uuid = uuid.uuid5(uuid.NAMESPACE_URL, f"{suite.suite_name}:{doc.document_id}:v1")
        kb_uuid = uuid.uuid5(uuid.NAMESPACE_URL, f"{suite.suite_name}:{suite.split or 'all'}")
        for draft in drafts:
            ctx = build_contextualized_content(
                filename=doc.path.name,
                parsed=parsed,
                draft=draft,
                include_excerpt=include_excerpt,
            )
            cand = Candidate(
                chunk_id=uuid.uuid5(
                    uuid.NAMESPACE_URL, f"{suite.suite_name}:{doc.document_id}:{draft.seq}"
                ),
                document_id=doc_uuid,
                document_version_id=ver_uuid,
                knowledge_base_id=kb_uuid,
                seq=draft.seq,
                content=draft.content,
                heading_path=draft.heading_path,
                page_from=draft.page_from,
                page_to=draft.page_to,
                score=0.0,
                char_start=draft.char_start,
                char_end=draft.char_end,
            )
            records.append((cand, doc.document_id, doc.path.name, ctx))

    embeddings = await embedder.embed([item[3] for item in records])
    df_counter: Counter[str] = Counter()
    total_len = 0
    indexed: list[IndexedChunk] = []
    for (cand, suite_doc_id, filename, ctx), vec in zip(records, embeddings):
        legacy_tf = tokenize_with_tf(ctx)
        clean_tf = tokenize_with_tf(f"{filename} {cand.heading_path} {cand.content}")
        clean_tokens = set(clean_tf.keys())
        for tok in clean_tokens:
            df_counter[tok] += 1
        total_len += max(1, sum(clean_tf.values()))
        indexed.append(
            IndexedChunk(
                candidate=cand,
                suite_document_id=suite_doc_id,
                filename=filename,
                contextual_text=ctx,
                legacy_tf=legacy_tf,
                clean_tokens=clean_tokens,
                embedding=vec,
            )
        )
    stats = CorpusLexicalStats(
        total_docs=max(1, len(indexed)),
        avg_doc_len=total_len / max(1, len(indexed)),
        doc_freqs=dict(df_counter),
    )
    return indexed, stats


def _resolve_case_groups(
    case: dict[str, Any], indexed: list[IndexedChunk]
) -> list[set[str]]:
    groups: list[set[str]] = []
    for anchor in case.get("evidence_anchors") or []:
        doc_id = anchor["document_id"]
        quote_norm = _norm_quote(anchor["quote"])
        matched = {
            str(item.candidate.chunk_id)
            for item in indexed
            if item.suite_document_id == doc_id and quote_norm in _norm_quote(item.candidate.content)
        }
        if matched:
            groups.append(matched)
    return groups


def _compute_shared_max_idf(
    query: str,
    expected_groups: list[set[str]],
    indexed_by_id: dict[str, IndexedChunk],
    stats: CorpusLexicalStats,
) -> float:
    q_tokens = set(lexical_query_tokens(query))
    if not q_tokens or not expected_groups:
        return 0.0
    gold_tokens: set[str] = set()
    for group in expected_groups:
        for cid in group:
            item = indexed_by_id.get(cid)
            if item is not None:
                gold_tokens.update(item.clean_tokens)
    shared = q_tokens & gold_tokens
    if not shared:
        return 0.0
    return max(idf(stats.doc_freqs.get(tok, 0), stats.total_docs) for tok in shared)


def _rank_legacy_lexical(
    query: str, indexed: list[IndexedChunk], *, top_k: int
) -> list[Candidate]:
    """复现旧词法基线：含 320 字共享摘录 + 未清洗模板 + 无 IDF 裸 TF。"""
    tokens = query_tokens(query)
    if not tokens:
        return []
    scored: list[tuple[float, str, Candidate]] = []
    for item in indexed:
        tf_sum = sum(item.legacy_tf.get(tok, 0) for tok in tokens)
        if tf_sum <= 0:
            continue
        score = float(tf_sum) / (1.0 + 0.02 * sum(item.legacy_tf.values()))
        cand = Candidate(**{**item.candidate.__dict__, "score": score, "keyword_score": score})
        scored.append((score, str(cand.chunk_id), cand))
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [row[2] for row in scored[:top_k]]


def _rank_fair_bm25(
    query: str,
    indexed: list[IndexedChunk],
    stats: CorpusLexicalStats,
    *,
    top_k: int,
    extra_anchors: list[str] | None = None,
    section_weight: float = 0.35,
    doc_weight: float = 0.12,
) -> list[Candidate]:
    tokens = lexical_query_tokens(query, extra_anchors=extra_anchors)
    if not tokens:
        return []
    token_set = set(tokens)
    recalled = [
        LexicalCandidateRecord(candidate=item.candidate, filename=item.filename)
        for item in indexed
        if item.clean_tokens & token_set
    ]
    ranked = score_candidates_with_section_bm25(
        recalled,
        tokens,
        stats,
        section_weight=section_weight,
        doc_weight=doc_weight,
    )
    return ranked[:top_k]


async def _rank_dense(
    query: str, indexed: list[IndexedChunk], embedder: DevEmbedding, *, top_k: int
) -> list[Candidate]:
    q_vec = (await embedder.embed([query]))[0]
    scored: list[tuple[float, str, Candidate]] = []
    for item in indexed:
        sim = _cosine(q_vec, item.embedding)
        cand = Candidate(**{**item.candidate.__dict__, "score": sim, "vector_score": sim})
        scored.append((sim, str(cand.chunk_id), cand))
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [row[2] for row in scored[:top_k]]


async def run_offline_ablation(
    suite_path: Path,
    *,
    split: str = "dev",
    top_k: int = 10,
    section_weight: float = 0.35,
    doc_weight: float = 0.12,
    vector_alpha: float = 0.7,
    max_tokens: int = 160,
    overlap_tokens: int = 24,
    include_excerpt: bool = True,
) -> dict[str, Any]:
    suite = load_evaluation_suite(suite_path, split=split)
    indexed, stats = await _build_offline_index(
        suite,
        max_tokens=max_tokens,
        overlap_tokens=overlap_tokens,
        include_excerpt=include_excerpt,
    )
    indexed_by_id = {str(item.candidate.chunk_id): item for item in indexed}
    embedder = DevEmbedding(dim=256)

    arms = (
        "legacy_lexical",
        "fair_lexical_bm25",
        "gen_then_grep_bm25",
        "dense_only",
        "hybrid_bm25",
        "hybrid_bm25_anchors",
    )
    per_case_rows: list[dict[str, Any]] = []

    for case in suite.rag_cases:
        if case.get("expected_outcome") == "refusal":
            continue
        groups = _resolve_case_groups(case, indexed)
        if not groups:
            continue
        question = case["question"]
        anchors = list(case.get("suggested_lexical_anchors") or [])
        max_idf_val = _compute_shared_max_idf(question, groups, indexed_by_id, stats)

        legacy_list = _rank_legacy_lexical(question, indexed, top_k=top_k * 2)
        fair_list = _rank_fair_bm25(
            question,
            indexed,
            stats,
            top_k=top_k * 2,
            section_weight=section_weight,
            doc_weight=doc_weight,
        )
        gen_list = _rank_fair_bm25(
            question,
            indexed,
            stats,
            top_k=top_k * 2,
            extra_anchors=anchors,
            section_weight=section_weight,
            doc_weight=doc_weight,
        )
        dense_list = await _rank_dense(question, indexed, embedder, top_k=top_k * 2)
        hybrid_list = rrf_fusion(
            dense_list,
            fair_list,
            k=60,
            top_k=top_k,
            method="convex",
            vector_alpha=vector_alpha,
            keyword_norm="saturated",
            vector_confidence_floor=0.45,
            bm25_exclusive_boost_floor=6.0,
        )
        hybrid_anchor_list = rrf_fusion(
            dense_list,
            gen_list,
            k=60,
            top_k=top_k,
            method="convex",
            vector_alpha=vector_alpha,
            keyword_norm="saturated",
            vector_confidence_floor=0.45,
            bm25_exclusive_boost_floor=6.0,
        )

        arm_lists = {
            "legacy_lexical": legacy_list[:top_k],
            "fair_lexical_bm25": fair_list[:top_k],
            "gen_then_grep_bm25": gen_list[:top_k],
            "dense_only": dense_list[:top_k],
            "hybrid_bm25": hybrid_list[:top_k],
            "hybrid_bm25_anchors": hybrid_anchor_list[:top_k],
        }
        arm_scores = {
            arm: compute_rank_metrics([str(c.chunk_id) for c in cands], groups, k=top_k)
            for arm, cands in arm_lists.items()
        }
        per_case_rows.append(
            {
                "case_id": case["case_id"],
                "category": case.get("category", "general"),
                "pair_id": case.get("pair_id"),
                "max_idf": round(max_idf_val, 4),
                "arms": arm_scores,
            }
        )

    def _aggregate(rows: list[dict[str, Any]]) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for arm in arms:
            if not rows:
                out[arm] = {"recall_at_k": 0.0, "mrr_at_k": 0.0, "ndcg_at_k": 0.0}
                continue
            out[arm] = {
                metric: round(
                    sum(row["arms"][arm][metric] for row in rows) / len(rows), 4
                )
                for metric in ("recall_at_k", "mrr_at_k", "ndcg_at_k")
            }
        return out

    by_category_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in per_case_rows:
        by_category_rows[row["category"]].append(row)

    # 按 MaxIDF 三分桶（low / mid / high）定位词汇鸿沟
    sorted_by_idf = sorted(per_case_rows, key=lambda row: row["max_idf"])
    n = len(sorted_by_idf)
    t1, t2 = n // 3, (2 * n) // 3
    idf_buckets = {
        "low_max_idf": _aggregate(sorted_by_idf[:t1]),
        "mid_max_idf": _aggregate(sorted_by_idf[t1:t2]),
        "high_max_idf": _aggregate(sorted_by_idf[t2:]),
    }

    return {
        "suite": suite.suite_name,
        "version": suite.version,
        "split": split,
        "top_k": top_k,
        "scored_cases": len(per_case_rows),
        "indexed_chunks": len(indexed),
        "overall": _aggregate(per_case_rows),
        "by_category": {
            cat: {"count": len(rows), "metrics": _aggregate(rows)}
            for cat, rows in sorted(by_category_rows.items())
        },
        "by_max_idf_bucket": idf_buckets,
        "cases": per_case_rows,
    }


def _print_summary(report: dict[str, Any]) -> None:
    print(
        f"\n=== Retrieval Ablation: {report['suite']} v{report['version']} "
        f"[{report['split']}] (cases={report['scored_cases']}, chunks={report['indexed_chunks']}, k={report['top_k']}) ==="
    )
    print(f"{'Arm':<24} {'Recall@K':>10} {'MRR@K':>10} {'nDCG@K':>10}")
    print("-" * 58)
    for arm, metrics in report["overall"].items():
        print(
            f"{arm:<24} {metrics['recall_at_k']:>10.4f} "
            f"{metrics['mrr_at_k']:>10.4f} {metrics['ndcg_at_k']:>10.4f}"
        )
    print("\n--- By Category (nDCG@K) ---")
    for cat, payload in report["by_category"].items():
        m = payload["metrics"]
        print(
            f"{cat:<24} (n={payload['count']:>2}) | "
            f"legacy={m['legacy_lexical']['ndcg_at_k']:.3f}  "
            f"fair_bm25={m['fair_lexical_bm25']['ndcg_at_k']:.3f}  "
            f"gen_bm25={m['gen_then_grep_bm25']['ndcg_at_k']:.3f}  "
            f"hybrid+anch={m['hybrid_bm25_anchors']['ndcg_at_k']:.3f}"
        )
    print("\n--- By MaxIDF Bucket (nDCG@K) ---")
    for bucket, metrics in report["by_max_idf_bucket"].items():
        print(
            f"{bucket:<14} | "
            f"legacy={metrics['legacy_lexical']['ndcg_at_k']:.3f}  "
            f"fair_bm25={metrics['fair_lexical_bm25']['ndcg_at_k']:.3f}  "
            f"gen_bm25={metrics['gen_then_grep_bm25']['ndcg_at_k']:.3f}"
        )


def main() -> None:
    import asyncio

    parser = argparse.ArgumentParser(description="四臂公平检索对照与 MaxIDF 分桶评测")
    parser.add_argument(
        "--suite",
        default="evals/it_ops_lexical_stress_v1/manifest.json",
        help="multi_document 套件 manifest.json 路径",
    )
    parser.add_argument("--split", choices=("dev", "holdout"), default="dev")
    parser.add_argument("--top-k", type=int, default=10)
    parser.add_argument("--section-weight", type=float, default=0.35)
    parser.add_argument("--doc-weight", type=float, default=0.12)
    parser.add_argument("--vector-alpha", type=float, default=0.7)
    parser.add_argument("--max-tokens", type=int, default=160)
    parser.add_argument("--overlap-tokens", type=int, default=24)
    parser.add_argument("--clean-heading-embedding", action="store_true")
    parser.add_argument("--output-json", default="", help="可选：保存完整 JSON 报告路径")
    args = parser.parse_args()

    report = asyncio.run(
        run_offline_ablation(
            Path(args.suite),
            split=args.split,
            top_k=args.top_k,
            section_weight=args.section_weight,
            doc_weight=args.doc_weight,
            vector_alpha=args.vector_alpha,
            max_tokens=args.max_tokens,
            overlap_tokens=args.overlap_tokens,
            include_excerpt=not args.clean_heading_embedding,
        )
    )
    _print_summary(report)
    if args.output_json:
        out = Path(args.output_json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"\nSaved JSON report to {out}")


if __name__ == "__main__":
    main()

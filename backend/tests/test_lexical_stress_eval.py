"""压力评测套件 it_ops_lexical_stress_v1 与四臂公平对照脚本验证（R-105）。"""
from __future__ import annotations

from pathlib import Path
import unittest

from app.evaluation.suite import load_evaluation_suite
from app.services.eval_service import compute_retrieval_rank_metrics
from scripts.retrieval_ablation import run_offline_ablation

SUITE_MANIFEST = Path(__file__).resolve().parents[1] / "evals" / "it_ops_lexical_stress_v1" / "manifest.json"
ENTERPRISE_REAL_MANIFEST = (
    Path(__file__).resolve().parents[1] / "evals" / "enterprise_real_corpus_v1" / "manifest.json"
)


class LexicalStressSuiteTest(unittest.IsolatedAsyncioTestCase):
    def test_suite_manifest_loads_cleanly_for_dev_and_holdout(self) -> None:
        dev = load_evaluation_suite(SUITE_MANIFEST, split="dev")
        holdout = load_evaluation_suite(SUITE_MANIFEST, split="holdout")
        self.assertEqual(10, len(dev.documents))
        self.assertEqual(8, len(holdout.documents))
        self.assertEqual(24, len(dev.rag_cases))
        self.assertEqual(20, len(holdout.rag_cases))
        # dev 与 holdout 文档严格隔离
        self.assertFalse(
            {d.document_id for d in dev.documents} & {d.document_id for d in holdout.documents}
        )

    def test_compute_retrieval_rank_metrics_caps_ndcg_when_one_chunk_satisfies_two_anchors(self) -> None:
        metrics = compute_retrieval_rank_metrics(
            ["c1", "c2"],
            [{"c1"}, {"c1"}],
            k=10,
        )
        self.assertAlmostEqual(1.0, metrics["recall_at_k"])
        self.assertAlmostEqual(1.0, metrics["mrr_at_k"])
        self.assertAlmostEqual(1.0, metrics["ndcg_at_k"])

    async def test_offline_ablation_scores_all_positive_cases_and_shows_bm25_and_anchor_gains(self) -> None:
        for split, expected_positive in (("dev", 22), ("holdout", 18)):
            report = await run_offline_ablation(SUITE_MANIFEST, split=split, top_k=10)
            self.assertEqual(expected_positive, report["scored_cases"])
            for arm_metrics in report["overall"].values():
                for key in ("recall_at_k", "mrr_at_k", "ndcg_at_k"):
                    self.assertGreaterEqual(arm_metrics[key], 0.0)
                    self.assertLessEqual(arm_metrics[key], 1.0)
            # 公平词法基线（去摘录 + 模板清洗 + BM25 + 章节聚合）在模板噪音题和总指标上均高于旧词法
            self.assertGreaterEqual(
                report["overall"]["fair_lexical_bm25"]["mrr_at_k"],
                report["overall"]["legacy_lexical"]["mrr_at_k"],
            )
            self.assertGreaterEqual(
                report["overall"]["gen_then_grep_bm25"]["mrr_at_k"],
                report["overall"]["fair_lexical_bm25"]["mrr_at_k"],
            )
            raw_cat = report["by_category"]["paired_raw_template"]["metrics"]
            self.assertGreater(
                raw_cat["fair_lexical_bm25"]["ndcg_at_k"],
                raw_cat["legacy_lexical"]["ndcg_at_k"],
            )
            self.assertEqual(
                {"low_max_idf", "mid_max_idf", "high_max_idf"},
                set(report["by_max_idf_bucket"].keys()),
            )

    def test_enterprise_real_corpus_manifest_loads_cleanly_and_anchors_resolve(self) -> None:
        from app.ingestion.chunker import chunk_document
        from app.ingestion.loader import load_and_parse
        import unicodedata

        def _norm(text: str) -> str:
            return " ".join(unicodedata.normalize("NFKC", text or "").casefold().split())

        dev = load_evaluation_suite(ENTERPRISE_REAL_MANIFEST, split="dev")
        holdout = load_evaluation_suite(ENTERPRISE_REAL_MANIFEST, split="holdout")
        self.assertEqual(37, len(dev.documents))
        self.assertEqual(37, len(holdout.documents))
        self.assertEqual(22, len(dev.rag_cases))
        self.assertEqual(22, len(holdout.rag_cases))
        self.assertFalse(
            {d.document_id for d in dev.documents} & {d.document_id for d in holdout.documents}
        )

        for suite, expected_chunks in ((dev, 615), (holdout, 552)):
            chunks_by_doc: dict[str, list[str]] = {}
            total_chunks = 0
            for doc in suite.documents:
                parsed = load_and_parse(doc.path.name, doc.mime_type, doc.path.read_bytes())
                drafts = chunk_document(parsed, max_tokens=500, overlap_tokens=80)
                total_chunks += len(drafts)
                chunks_by_doc[doc.document_id] = [_norm(d.content) for d in drafts]
            self.assertEqual(expected_chunks, total_chunks)

            positive_cases = [c for c in suite.rag_cases if c.get("expected_outcome") != "refusal"]
            self.assertEqual(20, len(positive_cases))
            for case in positive_cases:
                anchors = case.get("evidence_anchors") or []
                self.assertTrue(anchors, f"Missing anchors for {case['case_id']}")
                for anchor in anchors:
                    quote = _norm(anchor["quote"])
                    doc_chunks = chunks_by_doc.get(anchor["document_id"], [])
                    self.assertTrue(
                        any(quote in c for c in doc_chunks),
                        f"Anchor not found in 500t chunks: {case['case_id']} -> {anchor['document_id']}",
                    )

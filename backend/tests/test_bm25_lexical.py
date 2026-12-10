"""阶段 2 词法增强、BM25 章节聚合、双路分流与语料感知锚点单测（R-101–R-104）。"""
from __future__ import annotations

import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.dialects import postgresql

from app.ingestion.base import Block, ChunkDraft, ParsedDocument
from app.ingestion.contextualizer import build_contextualized_contents_with_llm
from app.providers.base import LLMResult
from app.rag.agent.graph import _assess_retrieval
from app.rag.execution import (
    RagCompleted,
    RagExecutionDependencies,
    RagExecutionEngine,
    RagExecutionRequest,
)
from app.rag.verifier import VerificationResult
from app.retrieval.bm25 import (
    CorpusLexicalStats,
    LexicalCandidateRecord,
    idf,
    score_candidates_with_section_bm25,
)
from app.retrieval.fusion import rrf_fusion
from app.retrieval.keyword_search import keyword_search
from app.retrieval.pipeline import retrieve_many
from app.retrieval.segmentation import (
    build_chunk_tsvector_expr,
    lexical_query_tokens,
    strip_query_boilerplate,
)
from app.retrieval.vector_search import Candidate
from app.services.settings_service import _normalize


def _make_candidate(
    content: str,
    *,
    heading_path: str = "",
    doc_id: uuid.UUID | None = None,
    version_id: uuid.UUID | None = None,
    seq: int = 0,
    score: float = 0.5,
    vector_score: float = 0.0,
    keyword_score: float = 0.0,
) -> Candidate:
    return Candidate(
        chunk_id=uuid.uuid4(),
        document_id=doc_id or uuid.uuid4(),
        document_version_id=version_id or uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=seq,
        content=content,
        heading_path=heading_path,
        page_from=1,
        page_to=1,
        score=score,
        vector_score=vector_score,
        keyword_score=keyword_score,
    )


class LexicalBoilerplateAndWeightedFtsTest(unittest.TestCase):
    def test_strip_query_boilerplate_removes_ticket_headers_and_preserves_error_code(self) -> None:
        raw = (
            "<!-- template comment -->\n"
            "申请人：张三\n"
            "部门：研发一部\n"
            "- [x] 已重启电脑\n"
            "---\n"
            "你好，请问一下 SSL_VPN 报错 ERR_619 怎么处理？"
        )
        cleaned = strip_query_boilerplate(raw)
        self.assertNotIn("申请人", cleaned)
        self.assertNotIn("已重启电脑", cleaned)
        self.assertNotIn("template comment", cleaned)
        self.assertFalse(cleaned.startswith("你好"))
        self.assertIn("SSL_VPN", cleaned)
        self.assertIn("ERR_619", cleaned)

    def test_lexical_query_tokens_keeps_identifiers_subtokens_and_anchors(self) -> None:
        tokens = lexical_query_tokens(
            "请问一下我的电脑连不上内网报错 ERR_619",
            extra_anchors=["SSL-VPN", "远程接入配置"],
        )
        self.assertIn("err_619", tokens)
        self.assertIn("619", tokens)
        self.assertIn("ssl", tokens)
        self.assertIn("vpn", tokens)
        self.assertNotIn("请问", tokens)
        self.assertNotIn("一下", tokens)

    def test_weighted_clean_tsvector_excludes_document_excerpt_and_uses_setweight(self) -> None:
        expr = build_chunk_tsvector_expr(
            filename="VPN配置指南.pdf",
            heading_path="故障排查 > 错误码",
            content="遇到错误码 619 请重新导入根证书。",
            aliases="连不上内网 SSLVPN",
            contextual_text="文档摘要: 这是不应该进入FTS的320字共享文档摘录XYZ999\n片段: 遇到错误码 619",
            mode="weighted_clean",
        )
        compiled = expr.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        params_text = " ".join(str(v) for v in compiled.params.values())
        self.assertIn("setweight", sql)
        self.assertIn("'A'::\"char\"", sql)
        self.assertIn("'B'::\"char\"", sql)
        self.assertIn("'C'::\"char\"", sql)
        self.assertNotIn("XYZ999", params_text)

    def test_legacy_contextual_tsvector_keeps_previous_behavior(self) -> None:
        expr = build_chunk_tsvector_expr(
            filename="VPN配置指南.pdf",
            heading_path="故障排查",
            content="正文",
            contextual_text="共享摘录XYZ999 正文",
            mode="legacy_contextual",
        )
        compiled = expr.compile(dialect=postgresql.dialect())
        sql = str(compiled)
        params_text = " ".join(str(v) for v in compiled.params.values())
        self.assertNotIn("setweight", sql)
        self.assertIn("XYZ999", params_text)


class Bm25AndSectionScoringTest(unittest.TestCase):
    def test_rare_idf_term_outranks_frequent_noise_term(self) -> None:
        self.assertGreater(idf(1, 200), idf(150, 200))
        stats = CorpusLexicalStats(
            total_docs=200,
            avg_doc_len=20.0,
            doc_freqs={"流程": 180, "申请": 170, "err_619": 2},
        )
        noisy = _make_candidate("申请流程 申请流程 申请流程 申请流程", heading_path="通用说明")
        exact = _make_candidate("排查 err_619 证书过期问题", heading_path="VPN故障")

        ranked = score_candidates_with_section_bm25(
            [LexicalCandidateRecord(noisy), LexicalCandidateRecord(exact)],
            ["申请", "流程", "err_619"],
            stats,
            section_weight=0.0,
        )
        self.assertEqual(exact.chunk_id, ranked[0].chunk_id)
        self.assertGreater(ranked[0].keyword_score, ranked[1].keyword_score)

    def test_section_bm25_lifts_cross_chunk_cooccurrence_within_same_section(self) -> None:
        stats = CorpusLexicalStats(
            total_docs=100,
            avg_doc_len=15.0,
            doc_freqs={"海外": 4, "err_619": 3, "补贴": 60},
        )
        target_doc = uuid.uuid4()
        target_ver = uuid.uuid4()
        # 同一章节下，chunk 0 命中 "海外"，chunk 1 命中 "err_619"
        c0 = _make_candidate(
            "海外 远程办公需要启用专线认证",
            heading_path="VPN > 海外接入",
            doc_id=target_doc,
            version_id=target_ver,
            seq=0,
        )
        c1 = _make_candidate(
            "若出现 err_619 请切换备用节点",
            heading_path="VPN > 海外接入",
            doc_id=target_doc,
            version_id=target_ver,
            seq=1,
        )
        # 无关章节仅单段重复低价值高频词 "补贴" 且只命中一次 "海外"
        distractor = _make_candidate(
            "海外 补贴 补贴 补贴",
            heading_path="薪酬 > 补贴",
            seq=0,
        )

        ranked = score_candidates_with_section_bm25(
            [
                LexicalCandidateRecord(distractor),
                LexicalCandidateRecord(c0),
                LexicalCandidateRecord(c1),
            ],
            ["海外", "err_619", "补贴"],
            stats,
            section_weight=0.4,
        )
        top_two_ids = {ranked[0].chunk_id, ranked[1].chunk_id}
        self.assertEqual({c0.chunk_id, c1.chunk_id}, top_two_ids)

    def test_section_bm25_deduplicates_overlapping_spans_in_same_section(self) -> None:
        stats = CorpusLexicalStats(
            total_docs=100,
            avg_doc_len=20.0,
            doc_freqs={"err_619": 2, "alpha": 10, "beta": 10},
        )
        ver_ov = uuid.uuid4()
        ver_clean = uuid.uuid4()
        # 章节 A：两个有重叠的切片，重叠部分包含 "err_619"（原文只出现 1 次）
        full_text = "alpha alpha err_619 beta beta"
        ov_c0 = Candidate(
            **{
                **_make_candidate(full_text[:19], heading_path="排查", version_id=ver_ov, seq=0).__dict__,
                "char_start": 0,
                "char_end": 19,
            }
        )
        ov_c1 = Candidate(
            **{
                **_make_candidate(full_text[12:], heading_path="排查", version_id=ver_ov, seq=1).__dict__,
                "char_start": 12,
                "char_end": len(full_text),
            }
        )
        # 章节 B：同原文无重叠切分（"err_619" 也只出现 1 次）
        cl_c0 = Candidate(
            **{
                **_make_candidate(full_text[:19], heading_path="排查", version_id=ver_clean, seq=0).__dict__,
                "char_start": 0,
                "char_end": 19,
            }
        )
        cl_c1 = Candidate(
            **{
                **_make_candidate(full_text[19:], heading_path="排查", version_id=ver_clean, seq=1).__dict__,
                "char_start": 19,
                "char_end": len(full_text),
            }
        )

        # section_weight=0.8 时，仅比较章节分（让两者单块分相等的 ov_c0 vs cl_c0 比较最终分）
        ranked = score_candidates_with_section_bm25(
            [
                LexicalCandidateRecord(ov_c0),
                LexicalCandidateRecord(ov_c1),
                LexicalCandidateRecord(cl_c0),
                LexicalCandidateRecord(cl_c1),
            ],
            ["err_619", "alpha", "beta"],
            stats,
            section_weight=0.8,
        )
        scores = {c.chunk_id: c.keyword_score for c in ranked}
        self.assertAlmostEqual(scores[ov_c0.chunk_id], scores[cl_c0.chunk_id], places=6)


class SaturatedFusionAndSettingsTest(unittest.TestCase):
    def test_saturated_convex_fusion_does_not_inflate_single_weak_keyword_hit(self) -> None:
        vec_top = _make_candidate("向量最优", vector_score=0.92, score=0.92)
        vec_second = _make_candidate("向量次优", vector_score=0.80, score=0.80)
        # 关键词路仅命中 1 条极弱候选（BM25=0.05），minmax 下 span==0 会被赋满 0.30 而反超 vec_top！
        weak_kw = Candidate(
            **{**vec_second.__dict__, "vector_score": 0.0, "keyword_score": 0.05, "score": 0.05}
        )

        fused_minmax = rrf_fusion(
            [vec_top, vec_second],
            [weak_kw],
            k=60,
            top_k=2,
            method="convex",
            vector_alpha=0.7,
            keyword_norm="minmax",
        )
        fused_saturated = rrf_fusion(
            [vec_top, vec_second],
            [weak_kw],
            k=60,
            top_k=2,
            method="convex",
            vector_alpha=0.7,
            keyword_norm="saturated",
        )
        # saturated 模式下，极弱单条词法命中不会强行拿满分反超真正的向量第 1 名
        self.assertEqual(vec_top.chunk_id, fused_saturated[0].chunk_id)
        self.assertGreater(fused_minmax[0].fusion_score, fused_saturated[1].fusion_score)

    def test_saturated_convex_fusion_preserves_strong_bm25_spread_against_dense(self) -> None:
        # 当 BM25 强匹配且明显区分第 1 名与第 2 名时，融合后不应被向量路完全压扁。
        gold = _make_candidate("目标正文", vector_score=0.78, score=0.78)
        distractor = _make_candidate("向量微高但词法弱", vector_score=0.80, score=0.80)
        floor_vec = _make_candidate("垫底片段", vector_score=0.50, score=0.50)

        kw_gold = Candidate(**{**gold.__dict__, "vector_score": 0.0, "keyword_score": 14.0, "score": 14.0})
        kw_dist = Candidate(**{**distractor.__dict__, "vector_score": 0.0, "keyword_score": 8.0, "score": 8.0})
        kw_floor = Candidate(**{**floor_vec.__dict__, "vector_score": 0.0, "keyword_score": 1.0, "score": 1.0})

        fused = rrf_fusion(
            [distractor, gold, floor_vec],
            [kw_gold, kw_dist, kw_floor],
            k=60,
            top_k=3,
            method="convex",
            vector_alpha=0.7,
            keyword_norm="saturated",
        )
        self.assertEqual(gold.chunk_id, fused[0].chunk_id)

    def test_settings_normalize_defaults_and_bounds_for_new_lexical_flags(self) -> None:
        defaults = _normalize({})
        self.assertEqual("weighted_clean", defaults["fts_index_mode"])
        self.assertEqual("bm25_section", defaults["keyword_search_mode"])
        self.assertAlmostEqual(0.35, defaults["keyword_section_weight"])
        self.assertAlmostEqual(0.12, defaults["keyword_doc_weight"])
        self.assertEqual("heading_content", defaults["rerank_input"])
        self.assertEqual("rrf_blend", defaults["rerank_fusion_mode"])
        self.assertEqual("legacy_excerpt", defaults["embedding_context_mode"])
        self.assertTrue(defaults["enable_lexical_anchor_expansion"])

        clamped = _normalize(
            {
                "fts_index_mode": "invalid",
                "keyword_search_mode": "legacy_ts_rank",
                "keyword_section_weight": 5.0,
                "keyword_doc_weight": 1.2,
                "rerank_input": "content",
                "rerank_fusion_mode": "replace",
                "embedding_context_mode": "clean_heading",
                "enable_lexical_anchor_expansion": False,
            }
        )
        self.assertEqual("weighted_clean", clamped["fts_index_mode"])
        self.assertEqual("legacy_ts_rank", clamped["keyword_search_mode"])
        self.assertAlmostEqual(0.8, clamped["keyword_section_weight"])
        self.assertAlmostEqual(0.3, clamped["keyword_doc_weight"])
        self.assertEqual("content", clamped["rerank_input"])
        self.assertEqual("replace", clamped["rerank_fusion_mode"])
        self.assertEqual("clean_heading", clamped["embedding_context_mode"])
        self.assertFalse(clamped["enable_lexical_anchor_expansion"])

    def test_agentic_assess_retrieval_flags_all_weak_scores_as_ambiguous(self) -> None:
        weak = [_make_candidate(f"弱片段{i}", score=0.01) for i in range(4)]
        strong = [_make_candidate(f"强片段{i}", score=0.8) for i in range(3)]
        self.assertEqual("ambiguous", _assess_retrieval(weak))
        self.assertEqual("sufficient", _assess_retrieval(strong))


class DualChannelAndAnchorIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_bm25_section_keyword_search_executes_recall_and_df_stats(self) -> None:
        chunk_rare = SimpleNamespace(
            id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            document_version_id=uuid.uuid4(),
            knowledge_base_id=uuid.uuid4(),
            seq=0,
            content="排查 ERR_619 故障需要刷新凭证",
            heading_path="VPN故障",
            page_from=1,
            page_to=1,
            block_type="text",
            asset_id=None,
            source_ref="",
            parser_name="native",
            parse_confidence=1.0,
            bbox=None,
            block_metadata={"lexical_aliases": ["连不上内网"]},
        )
        chunk_common = SimpleNamespace(
            **{
                **chunk_rare.__dict__,
                "id": uuid.uuid4(),
                "content": "流程 流程 流程 说明",
                "heading_path": "通用流程",
                "block_metadata": {},
            }
        )

        class FakeBm25Session:
            def __init__(self) -> None:
                self.calls = 0

            async def execute(self, _stmt):
                self.calls += 1
                if self.calls == 1:
                    return SimpleNamespace(
                        all=lambda: [
                            (chunk_common, 0.9, "通用手册.pdf"),
                            (chunk_rare, 0.2, "VPN手册.pdf"),
                        ]
                    )
                # (total_docs, avg_doc_len, df_0, df_1, ...)
                return SimpleNamespace(one=lambda: (200, 20.0, 1, 1, 1, 180))

        db = FakeBm25Session()
        results = await keyword_search(
            db,
            "请问一下 ERR_619 流程",
            kb_ids=[uuid.uuid4()],
            top_k=2,
            mode="bm25_section",
            section_weight=0.35,
        )
        self.assertEqual(2, db.calls)
        self.assertEqual(chunk_rare.id, results[0].chunk_id)

    async def test_retrieve_many_routes_lexical_anchors_only_to_keyword_search(self) -> None:
        embed_calls: list[list[str]] = []

        class StubEmbedder:
            async def embed(self, texts: list[str]) -> list[list[float]]:
                embed_calls.append(list(texts))
                return [[1.0, 0.0] for _ in texts]

        hit = _make_candidate("命中片段", vector_score=0.9, score=0.9)
        kw_mock = AsyncMock(return_value=[])
        vec_mock = AsyncMock(return_value=[hit])
        runtime = {
            "vector_top_k": 20,
            "keyword_top_k": 20,
            "rrf_k": 60,
            "rerank_top_k": 5,
            "fusion_method": "convex",
            "fusion_vector_alpha": 0.7,
            "keyword_search_mode": "bm25_section",
            "keyword_section_weight": 0.35,
        }
        with (
            patch("app.retrieval.pipeline.get_embedder", return_value=StubEmbedder()),
            patch("app.retrieval.pipeline.vector_search", new=vec_mock),
            patch("app.retrieval.pipeline.keyword_search", new=kw_mock),
            patch("app.retrieval.rerank.get_reranker", return_value=None),
        ):
            results = await retrieve_many(
                SimpleNamespace(),
                ["电脑连不上内网怎么办"],
                [uuid.uuid4()],
                runtime_settings=runtime,
                lexical_anchors=["SSL-VPN", "ERR_619"],
            )

        self.assertEqual([hit.chunk_id], [item.chunk_id for item in results])
        # 向量嵌入输入只含语义原问句，未被零碎词法锚点污染
        self.assertEqual([["电脑连不上内网怎么办"]], embed_calls)
        # 词法路收到 extra_anchors 与 bm25_section 模式
        kw_kwargs = kw_mock.await_args.kwargs
        self.assertEqual(["SSL-VPN", "ERR_619"], kw_kwargs["extra_anchors"])
        self.assertEqual("bm25_section", kw_kwargs["mode"])

    async def test_execution_engine_anchor_expansion_rides_on_existing_plan_without_extra_single_turn_call(self) -> None:
        captured: dict = {}
        router_calls = 0
        hit = _make_candidate("连接失败请检查 SSL-VPN 根证书配置。", heading_path="VPN故障", score=0.9)

        async def fake_retrieve_many(db, queries, kb_ids, **kwargs):
            captured["queries"] = list(queries)
            captured["lexical_anchors"] = kwargs.get("lexical_anchors")
            return [hit]

        class StubLLM:
            def __init__(self, purpose: str) -> None:
                self.purpose = purpose

            async def generate(self, messages, **kwargs) -> LLMResult:
                nonlocal router_calls
                if self.purpose == "router":
                    router_calls += 1
                    return LLMResult(
                        content='{"standalone_question":"被改窄的问句","queries":["海外接入条件","VPN证书报错"],"lexical_anchors":["SSL-VPN","ERR_619"]}'
                    )
                return LLMResult(content="请检查 SSL-VPN 根证书配置 [1]。")

        async def fake_verify(answer, candidates, **kwargs) -> VerificationResult:
            return VerificationResult(
                answer=answer,
                supported=True,
                status="supported",
                confidence=0.95,
                citations=candidates,
                reason="ok",
                coverage="complete",
                verification_mode="llm_batch",
            )

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=fake_retrieve_many,
                llm_factory=lambda _rt, purpose="chat", **kw: StubLLM(purpose),
                verify_with_llm=fake_verify,
            )
        )
        base_rt = {
            "enable_query_rewrite": True,
            "enable_lexical_anchor_expansion": True,
            "enable_agentic": True,
            "enable_verifier": True,
            "rerank_provider": "none",
            "max_generation_context_chunks": 4,
        }
        # 1) 单轮简单题不额外触发规划调用，保持直出低延迟
        simple_completed = None
        async for event in engine.stream(
            RagExecutionRequest(
                db=SimpleNamespace(),
                question="电脑连不上公司内网怎么办",
                kb_ids=[uuid.uuid4()],
                history=[],
                memories=[],
                runtime_settings=base_rt,
            )
        ):
            if isinstance(event, RagCompleted):
                simple_completed = event
        assert simple_completed is not None
        self.assertEqual("direct", simple_completed.execution["path"])
        self.assertEqual(0, router_calls)

        # 2) 多跳/复杂题复用已有规划调用，顺带产出 lexical_anchors 并写入 turn_trace
        complex_completed = None
        async for event in engine.stream(
            RagExecutionRequest(
                db=SimpleNamespace(),
                question="海外接入的条件以及报错的异常处理分别是什么？",
                kb_ids=[uuid.uuid4()],
                history=[],
                memories=[],
                runtime_settings=base_rt,
            )
        ):
            if isinstance(event, RagCompleted):
                complex_completed = event

        assert complex_completed is not None
        self.assertEqual("complex_planned", complex_completed.execution["path"])
        self.assertEqual(1, router_calls)
        self.assertEqual("海外接入的条件以及报错的异常处理分别是什么？", complex_completed.execution["standalone_question"])
        self.assertEqual(["SSL-VPN", "ERR_619"], captured["lexical_anchors"])
        self.assertEqual(
            ["SSL-VPN", "ERR_619"],
            complex_completed.turn_trace["retrieval"][0]["lexical_anchors"],
        )

    async def test_contextualizer_parses_optional_aliases_without_breaking_legacy_json(self) -> None:
        parsed = ParsedDocument(blocks=[Block(text="VPN 客户端排查手册", heading_path=["VPN"], page=1)])
        drafts = [
            ChunkDraft(
                seq=0,
                content="若报 ERR_619 请重装证书。",
                heading_path="VPN > 故障",
                page_from=1,
                page_to=1,
                char_start=0,
                char_end=18,
                token_count=18,
            ),
            ChunkDraft(
                seq=1,
                content="申请新账号需提交 IT 表单。",
                heading_path="账号",
                page_from=1,
                page_to=1,
                char_start=19,
                char_end=35,
                token_count=16,
            ),
        ]

        class AliasLLM:
            async def generate(self, messages, **kwargs) -> LLMResult:
                return LLMResult(
                    content=(
                        '{"items":['
                        '{"seq":0,"context":"说明VPN证书故障","aliases":["连不上内网","SSLVPN","连不上内网"]},'
                        '{"seq":1,"context":"说明账号申请"}'
                        "]}"
                    )
                )

        result = await build_contextualized_contents_with_llm(
            filename="vpn.pdf",
            parsed=parsed,
            drafts=drafts,
            llm=AliasLLM(),
        )
        self.assertEqual([], result.warnings)
        self.assertEqual(["连不上内网", "SSLVPN"], result.aliases[0])
        self.assertEqual([], result.aliases[1])

    def test_parse_lexical_anchors_filters_faq_questions_long_titles_and_generic_headings(self) -> None:
        from app.rag.execution import _parse_lexical_anchors

        raw = [
            "GitLab Password Standards > Overview",
            "How Do I Submit a Request for a Contract and PO?",
            "What Happens after I submit my Request?",
            "Supply Chain Security for Open Source Dependencies and Libraries",
            "Important to Know",
            "Overview",
            "Virtual Card",
            "Accounts Payable",
            "IRP tabletop exercise",
            "ERR_619",
            "如何申请境外VPN接入权限的详细操作说明指南",
            "PO",
            "virtual card",
            "AppSec",
            "SLA",
        ]
        parsed = _parse_lexical_anchors(raw)
        self.assertEqual(
            (
                "GitLab Password Standards",
                "Virtual Card",
                "Accounts Payable",
                "IRP tabletop exercise",
                "ERR_619",
                "PO",
            ),
            parsed,
        )

    def test_keyword_queries_for_reattaches_dropped_identifiers_for_lexical_channel(self) -> None:
        from app.rag.execution import _keyword_queries_for, _summarize_tried_documents

        kw = _keyword_queries_for(
            "海外接入报 ERR_619 以及工单 FIN-2026-09 的处理方式？",
            ["海外远程接入异常排查", "工单处理步骤"],
        )
        assert kw is not None
        self.assertEqual(2, len(kw))
        self.assertIn("ERR_619", kw[0])
        self.assertIn("FIN-2026-09", kw[1])
        self.assertIsNone(_keyword_queries_for("普通中文问答无代码", ["普通中文问答"]))

        tried = _summarize_tried_documents(
            [_make_candidate("内容", heading_path="财务 > 差旅报销")]
        )
        self.assertEqual(1, len(tried))
        self.assertEqual(["财务 > 差旅报销"], tried[0]["headings"])

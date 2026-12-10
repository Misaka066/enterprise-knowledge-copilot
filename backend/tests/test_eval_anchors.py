"""W-05: evaluation evidence anchored to document text, not chunk UUIDs."""

import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.evaluation.anchors import (
    ANCHOR_AMBIGUOUS,
    ANCHOR_DOCUMENT_NOT_SERVED,
    ANCHOR_QUOTE_NOT_FOUND,
    LEGACY_CHUNKS_NOT_SERVED,
    EvidenceAnchorError,
    ServedChunk,
    anchor_identity,
    normalize_anchor,
    normalize_anchors,
    quote_digest,
    resolve_anchors,
)
from app.evaluation.provenance import dataset_identity, sha256
from app.models.eval import EvalQuestion, EvalRun
from app.rag.execution import RagCompleted
from app.rag.verifier import VerificationResult
from app.retrieval.vector_search import Candidate
from app.services.eval_service import (
    _previous_run,
    _question_evidence,
    _ServedSnapshot,
    run_eval,
)

DOC = str(uuid.uuid4())
OTHER_DOC = str(uuid.uuid4())
RUNTIME = {"vector_top_k": 8, "keyword_top_k": 8, "rrf_k": 60, "rerank_top_k": 8}


def chunk(content: str, *, document_id: str = DOC, seq: int = 0, heading: str = "差旅") -> ServedChunk:
    return ServedChunk(id=str(uuid.uuid4()), document_id=document_id, version_id="v1",
                       seq=seq, heading_path=heading, content=content)


def anchor(quote: str, document_id: str = DOC, **extra) -> dict:
    return {"document_id": document_id, "quote": quote, **extra}


def snapshot(chunks: list[ServedChunk]) -> _ServedSnapshot:
    versions = sorted({(item.document_id, item.version_id) for item in chunks})
    rows = [{"document_id": doc, "version_id": ver, "version_no": 1} for doc, ver in versions]
    return _ServedSnapshot(versions=rows, sha256=sha256(rows),
                           chunk_ids=frozenset(item.id for item in chunks), chunks=chunks)


def as_candidate(item: ServedChunk) -> Candidate:
    return Candidate(
        chunk_id=uuid.UUID(item.id), document_id=uuid.UUID(item.document_id),
        document_version_id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), seq=item.seq,
        content=item.content, heading_path=item.heading_path, page_from=1, page_to=1, score=0.9,
    )


class Session:
    def __init__(self, questions):
        self.questions = questions
        self.added = []

    async def scalars(self, statement):
        return self.questions

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        return None

    async def refresh(self, item):
        return None


class AnchorFormatTest(unittest.TestCase):
    def test_document_anchor_is_canonical_with_its_digest(self) -> None:
        normalized = normalize_anchor({"document_id": DOC.upper(), "quote": "7 天内提交", "heading_path": "差旅"})
        self.assertEqual(
            {"document_id": DOC, "quote": "7 天内提交", "quote_sha256": quote_digest("7 天内提交"),
             "heading_path": "差旅"},
            normalized,
        )
        self.assertEqual("原文", normalize_anchor("原文"))

    def test_invalid_anchors_are_rejected(self) -> None:
        for raw, code in (
            (anchor("x", quote_sha256="0" * 64), "evidence_anchor_quote_sha256_mismatch"),
            (anchor("x", page=3), "evidence_anchor_unknown_field"),
            (anchor("  "), "evidence_anchor_empty"),
            ({"document_id": "not-a-uuid", "quote": "x"}, "evidence_anchor_document_id_invalid"),
            (7, "evidence_anchor_invalid"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(EvidenceAnchorError, code):
                normalize_anchor(raw)
        with self.assertRaisesRegex(EvidenceAnchorError, "evidence_anchors_mixed"):
            normalize_anchors(["原文", anchor("原文")])

    def test_imported_quote_anchors_keep_their_dataset_hash(self) -> None:
        question = EvalQuestion(id=uuid.uuid4(), case_id="c1", question="q", question_type="business",
                                expected_answer="a", evidence_anchors=["b 原文", "a 原文"])
        rows = [{"case_id": "c1", "question": "q", "question_type": "business", "expected_answer": "a",
                 "evidence_anchors": ["a 原文", "b 原文"], "expected_chunk_ids": []}]
        # The pre-W-05 formula: plain quotes are hashed as their own text.
        self.assertEqual(sha256(rows), dataset_identity([question], suite_name="s", dataset_version="1")["dataset_hash"])
        self.assertEqual("原文", anchor_identity("原文"))
        self.assertEqual(anchor_identity(normalize_anchor(anchor("x"))),
                         anchor_identity(dict(reversed(list(normalize_anchor(anchor("x")).items())))))


class AnchorResolutionTest(unittest.TestCase):
    def test_quote_binds_to_every_overlapping_chunk_of_its_document(self) -> None:
        first = chunk("行程结束后 7 天内提交报销申请。", seq=1)
        overlap = chunk("…7天内提交报销申请。逾期需说明原因。", seq=2)
        elsewhere = chunk("行程结束后 7 天内提交报销申请。", document_id=OTHER_DOC)
        result = resolve_anchors([anchor("7 天内提交报销申请", heading_path="差旅")], [first, overlap, elsewhere])
        self.assertIsNone(result.unscorable_reason)
        self.assertEqual([{first.id, overlap.id}], result.groups)
        self.assertEqual([first.id, overlap.id], result.mapping[0]["matching_chunk_ids"])
        self.assertTrue(result.mapping[0]["heading_path_matched"])

    def test_unresolvable_anchors_name_their_reason(self) -> None:
        served = [chunk("行程结束后 7 天内提交报销申请。")]
        generic = [chunk(f"第{index}条 申请。", seq=index) for index in range(4)]
        for anchors, chunks, reason in (
            ([anchor("报销", document_id=OTHER_DOC)], served, ANCHOR_DOCUMENT_NOT_SERVED),
            ([anchor("30 天内提交")], served, ANCHOR_QUOTE_NOT_FOUND),
            ([anchor("申请")], generic, ANCHOR_AMBIGUOUS),
            # One bad anchor fails the question: scoring the rest would overstate recall.
            ([anchor("7 天内提交"), anchor("30 天内提交")], served, ANCHOR_QUOTE_NOT_FOUND),
        ):
            with self.subTest(reason=reason):
                result = resolve_anchors(anchors, chunks)
                self.assertIsNone(result.groups)
                self.assertEqual(reason, result.unscorable_reason)

    def test_reindexed_chunks_resolve_to_the_same_evidence(self) -> None:
        text = "行程结束后 7 天内提交报销申请。"
        before, after = [chunk(text)], [chunk(text)]
        self.assertNotEqual(before[0].id, after[0].id)
        self.assertEqual([{before[0].id}], resolve_anchors([anchor("7 天内提交")], before).groups)
        self.assertEqual([{after[0].id}], resolve_anchors([anchor("7 天内提交")], after).groups)


class QuestionEvidenceTest(unittest.TestCase):
    def question(self, **fields) -> EvalQuestion:
        return EvalQuestion(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), question="q", **fields)

    def test_evidence_sources_in_priority_order(self) -> None:
        served = chunk("行程结束后 7 天内提交报销申请。")
        snap = snapshot([served])
        harness = self.question(case_id="h", evidence_anchors=[anchor("7 天内")])
        self.assertEqual("harness_groups", _question_evidence(harness, {"h": [["x"]]}, snap).source)
        anchored = self.question(evidence_anchors=[anchor("7 天内")], expected_chunk_ids=["stale"])
        evidence = _question_evidence(anchored, None, snap)
        self.assertEqual(("document_anchors", {served.id}, None), (evidence.source, evidence.expected, evidence.unscorable_reason))
        imported = self.question(evidence_anchors=["7 天内"], expected_chunk_ids=[served.id])
        self.assertEqual("chunk_ids", _question_evidence(imported, None, snap).source)
        stale = self.question(expected_chunk_ids=[str(uuid.uuid4())])
        self.assertEqual(LEGACY_CHUNKS_NOT_SERVED, _question_evidence(stale, None, snap).unscorable_reason)
        self.assertEqual("unannotated", _question_evidence(self.question(), None, snap).source)
        # Without a snapshot (session doubles) legacy ids score as before.
        self.assertEqual("chunk_ids", _question_evidence(stale, None, None).source)


class AnchoredRunTest(unittest.IsolatedAsyncioTestCase):
    async def _run(self, questions, served, retrieved, **options):
        with (
            patch("app.services.eval_service.get_effective_settings", new=AsyncMock(return_value=RUNTIME)),
            patch("app.services.eval_service.retrieve", new=AsyncMock(return_value=retrieved)) as retrieve,
            patch("app.services.eval_service._load_served_snapshot", new=AsyncMock(return_value=served)) as load,
        ):
            run = await run_eval(Session(questions), uuid.uuid4(), **options)
        return run, retrieve, load

    async def test_unscorable_questions_are_counted_apart_not_scored_as_misses(self) -> None:
        served = chunk("行程结束后 7 天内提交报销申请。")
        kb_id = uuid.uuid4()
        found = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=kb_id, question="报销多久提交?",
                             evidence_anchors=[anchor("7 天内提交")])
        lost = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=kb_id, question="借款多久归还?",
                            evidence_anchors=[anchor("30 天内归还")])
        stale = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=kb_id, question="发票抬头?",
                             expected_chunk_ids=[str(uuid.uuid4())])
        pending = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=kb_id, question="新问题")
        run, _, load = await self._run([found, lost, stale, pending], snapshot([served]), [as_candidate(served)])

        self.assertTrue(load.await_args.kwargs["with_content"])
        self.assertEqual(1.0, run.metrics["recall_at_k"])
        self.assertEqual(1, run.detail["scored"])
        coverage = run.detail["scoring_coverage"]
        original_coverage = {
            "questions": 4, "scored": 1, "unscorable": 2, "unannotated": 1,
            "unscorable_reasons": {ANCHOR_QUOTE_NOT_FOUND: 1, LEGACY_CHUNKS_NOT_SERVED: 1},
        }
        self.assertEqual(original_coverage, {key: coverage[key] for key in original_coverage})
        self.assertEqual(set(original_coverage) | {"observations"}, set(coverage))
        observations = coverage["observations"]
        self.assertEqual(4, observations["planned_cases"])
        self.assertEqual(4, observations["observed_cases"])
        self.assertEqual(0, observations["generation_completed"])
        self.assertEqual(0.0, observations["generation_completion_rate"])
        self.assertEqual({"value": None, "scored": 0, "unscored": 4, "coverage": 0.0},
                         observations["metrics"]["answer_correctness"])
        rows = {row["question"]: row for row in run.detail["questions"]}
        self.assertEqual("hit", rows["报销多久提交?"]["failure_reason"])
        self.assertEqual("document_anchors", rows["报销多久提交?"]["evidence_source"])
        self.assertEqual([served.id], rows["报销多久提交?"]["anchor_mapping"][0]["matching_chunk_ids"])
        self.assertEqual(("unscorable", ANCHOR_QUOTE_NOT_FOUND),
                         (rows["借款多久归还?"]["failure_reason"], rows["借款多久归还?"]["unscorable_reason"]))
        self.assertIsNone(rows["借款多久归还?"]["recall_at_k"])
        self.assertEqual("unscored", rows["新问题"]["failure_reason"])
        self.assertEqual(snapshot([served]).versions, run.config["served_versions"])
        self.assertEqual(snapshot([served]).sha256, run.config["served_versions_sha256"])
        self.assertFalse(run.config["preview"])

    async def test_recall_is_unchanged_after_reindexing_the_same_text(self) -> None:
        text = "行程结束后 7 天内提交报销申请。"
        question = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), question="报销多久提交?",
                                evidence_anchors=[anchor("7 天内提交")])
        recalls = []
        for served in (chunk(text), chunk(text)):
            run, _, _ = await self._run([question], snapshot([served]), [as_candidate(served)])
            recalls.append(run.metrics["recall_at_k"])
        self.assertEqual([1.0, 1.0], recalls)

    async def test_strict_run_refuses_evidence_it_cannot_locate_before_spending(self) -> None:
        question = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), case_id="c1",
                                question="借款多久归还?", question_type="business", expected_answer="30 天",
                                evidence_anchors=[anchor("30 天内归还")])
        engine = SimpleNamespace(stream=AsyncMock())
        with (
            patch("app.services.eval_service.resolve_runtime_pricing"),
            self.assertRaisesRegex(RuntimeError, "eval_anchor_unscorable"),
        ):
            await self._run([question], snapshot([chunk("无关内容。")]), [],
                            run_generation=True, strict_judge=True, rag_engine=engine)
        engine.stream.assert_not_called()

    async def test_preview_run_passes_versions_to_retrieval_and_disables_the_graph(self) -> None:
        version_id = uuid.uuid4()
        question = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), question="q")
        with (
            patch("app.services.eval_service.get_effective_settings",
                  new=AsyncMock(return_value={**RUNTIME, "enable_graphrag": True})),
            patch("app.services.eval_service.retrieve", new=AsyncMock(return_value=[])) as retrieve,
            patch("app.services.eval_service._load_served_snapshot", new=AsyncMock(return_value=None)) as load,
        ):
            run = await run_eval(Session([question]), uuid.uuid4(), preview_version_ids=[version_id])
        self.assertEqual([version_id], retrieve.await_args.kwargs["preview_version_ids"])
        self.assertFalse(retrieve.await_args.kwargs["runtime_settings"]["enable_graphrag"])
        self.assertEqual([version_id], load.await_args.args[2])
        self.assertEqual((True, [str(version_id)]), (run.config["preview"], run.config["preview_version_ids"]))

        seen = []

        class Engine:
            async def stream(self, request):
                seen.append(request.preview_version_ids)
                yield RagCompleted(
                    answer="无依据。", candidates=[], messages=[], trace_id="t", route="simple",
                    tool_calls=[], execution={"path": "refused", "cost": 0.0},
                    verification=VerificationResult(answer="无依据。", supported=False, status="unsupported",
                                                    confidence=0.1, citations=[], reason="no_context"),
                )

        with (
            patch("app.services.eval_service.get_effective_settings", new=AsyncMock(return_value=RUNTIME)),
            patch("app.services.eval_service._load_served_snapshot", new=AsyncMock(return_value=None)),
            patch("app.services.eval_service.answer_relevancy", new=AsyncMock(return_value=0.0)),
            patch("app.services.eval_service.answer_assessment", new=AsyncMock(return_value={"correctness": None, "semantic_refusal": True})),
            patch("app.services.eval_service.faithfulness", new=AsyncMock(return_value=None)),
        ):
            await run_eval(Session([question]), uuid.uuid4(), run_generation=True, rag_engine=Engine(),
                           preview_version_ids=[version_id])
        self.assertEqual([[version_id]], seen)

    async def test_changed_knowledge_is_labelled_and_not_gated_as_a_regression(self) -> None:
        served = chunk("行程结束后 7 天内提交报销申请。")
        previous = EvalRun(id=uuid.uuid4(), recall_at_k=1.0, mrr=1.0, metrics={}, config={})
        question = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), question="q",
                                evidence_anchors=[anchor("7 天内提交")])
        for changed in (True, False):
            with self.subTest(knowledge_changed=changed), patch(
                "app.services.eval_service._previous_run", new=AsyncMock(return_value=(previous, changed))
            ) as previous_run:
                run, _, _ = await self._run([question], snapshot([served]), [])
            self.assertEqual(snapshot([served]).sha256, previous_run.await_args.kwargs["served_versions_sha256"])
            self.assertEqual(changed, run.comparison["knowledge_changed"])
            self.assertEqual(-1.0, run.comparison["deltas"]["recall_at_k"])


class PreviousRunQueryTest(unittest.IsolatedAsyncioTestCase):
    async def test_same_knowledge_is_preferred_and_previews_are_never_baselines(self) -> None:
        older = EvalRun(id=uuid.uuid4())

        class Capture(AsyncSession):
            def __init__(self, results):
                self.results = list(results)
                self.statements: list[str] = []

            async def scalar(self, statement):
                self.statements.append(str(statement.compile(
                    dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})))
                return self.results.pop(0)

        identity = {"kb_id": uuid.uuid4(), "suite_name": "kb-live", "dataset_hash": "h"}
        db = Capture([older])
        self.assertEqual((older, False), await _previous_run(db, **identity, served_versions_sha256="abc"))
        self.assertIn("served_versions_sha256", db.statements[0])
        self.assertIn("'abc'", db.statements[0])
        self.assertIn("preview", db.statements[0])

        db = Capture([None, older])
        self.assertEqual((older, True), await _previous_run(db, **identity, served_versions_sha256="abc"))
        self.assertNotIn("served_versions_sha256", db.statements[1])

        db = Capture([None, None])
        self.assertEqual((None, False), await _previous_run(db, **identity, served_versions_sha256="abc"))


if __name__ == "__main__":
    unittest.main()

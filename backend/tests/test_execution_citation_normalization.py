import json
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from app.providers.base import LLMResult
from app.rag.execution import (
    RagCompleted,
    RagCorrectionStart,
    RagDelta,
    RagExecutionDependencies,
    RagExecutionEngine,
    RagExecutionRequest,
    _normalize_semicolon_citations,
)
from app.rag.generator import FALLBACK_NOT_GROUNDED
from app.rag.verifier import split_cited_claims
from app.retrieval.vector_search import Candidate


def _candidate(content):
    return Candidate(
        chunk_id=uuid.uuid4(), document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(),
        seq=0, content=content, heading_path="测试资料", page_from=1, page_to=1, score=0.9,
    )


def _request(**settings):
    return RagExecutionRequest(
        db=SimpleNamespace(), question="申请有哪些要求？", kb_ids=[uuid.uuid4()],
        history=[], memories=[], runtime_settings={
            "enable_graphrag": False, "enable_agentic": False,
            "enable_query_rewrite": False, "enable_regenerate": False,
            "enable_verifier": True, **settings,
        },
    )


class _DraftLLM:
    def __init__(self, answer):
        self.answer = answer
        self.messages = []

    async def stream(self, messages, **kwargs):
        self.messages = messages
        for index in range(0, len(self.answer), 5):
            yield self.answer[index:index + 5]


class _VerifierLLM:
    def __init__(self, *batches):
        self.batches = iter(batches)
        self.messages = []

    async def generate(self, messages, **kwargs):
        self.messages.append(messages)
        statuses = next(self.batches)
        return LLMResult(content=json.dumps({
            "coverage": "complete" if all(s == "supported" for s in statuses) else "partial",
            "missing_questions": [],
            "claims": [
                {"index": i, "status": s, "reason": "fixture evidence judgment"}
                for i, s in enumerate(statuses, 1)
            ],
        }))


class CitationNormalizationTest(unittest.TestCase):
    def test_only_trailing_single_reference_is_copied_within_sentence(self):
        for answer, expected in (
            ("甲方提交；乙方审批 [1]。", "甲方提交 [1]；乙方审批 [1]。"),
            ("甲方提交;乙方审批;丙方存档[2]", "甲方提交 [2];乙方审批 [2];丙方存档[2]"),
            ("甲方提交；乙方审批。[1]", "甲方提交 [1]；乙方审批。[1]"),
            ("既有事实 [2]。甲方提交；乙方审批 [1]。",
             "既有事实 [2]。甲方提交 [1]；乙方审批 [1]。"),
        ):
            with self.subTest(answer=answer):
                actual = _normalize_semicolon_citations(answer, 2)
                self.assertEqual(expected, actual)
                self.assertEqual(actual, _normalize_semicolon_citations(actual, 2))
                self.assertEqual(
                    [c.text for c in split_cited_claims(answer)],
                    [c.text for c in split_cited_claims(actual)],
                )

    def test_ambiguous_or_structured_references_stay_unchanged(self):
        answers = [
            "甲方提交。乙方审批 [1]。", "甲方提交;\n乙方审批 [1]。",
            "甲方提交；乙方审批。丙方存档 [1]。",
            "First clause; second clause. Final sentence [1].",
            "甲方提交 [1]；乙方审批 [2]。", "甲方提交；乙方审批 [1][2]。",
            "甲方提交；乙方审批 [3]。", "甲方提交；乙方审批 [0]。",
            "甲方提交；乙方审批 [1,2]。", "甲方提交；乙方审批 [1]再补充",
            "甲方提交；[1]", "甲方提交；；乙方审批[1]", "甲方提交；乙方审批",
            "# 甲方提交；乙方审批 [1]。", "`甲方提交；乙方审批 [1]。`",
            "```text\n甲方提交；乙方审批 [1]。\n```",
            "| 名称 | 要求 |\n| --- | --- |\n| 申请 | 甲方提交；乙方审批 [1]。 |",
        ]
        for answer in answers:
            with self.subTest(answer=answer):
                self.assertEqual(answer, _normalize_semicolon_citations(answer, 2))


class CitationNormalizationExecutionTest(unittest.IsolatedAsyncioTestCase):
    async def _run(self, answer, candidates, verifier, *, correction=None, **settings):
        draft = _DraftLLM(answer)
        corrected = _DraftLLM(correction or "")

        async def retrieve_many(*args, **kwargs):
            return candidates

        engine = RagExecutionEngine(answer_profile="baseline-v3", dependencies=RagExecutionDependencies(
            retrieve_many=retrieve_many,
            llm_factory=lambda runtime, *, purpose: corrected if purpose == "regenerate" else draft,
        ))
        with patch("app.rag.verifier.get_llm", return_value=verifier):
            events = [e async for e in engine.stream(_request(**settings))]
        self.assertIsInstance(events[-1], RagCompleted)
        displayed = ""
        for event in events:
            if isinstance(event, RagCorrectionStart):
                displayed = ""
            elif isinstance(event, RagDelta):
                displayed += event.delta
        self.assertEqual(events[-1].answer, displayed)
        return events, corrected

    async def test_stream_replaces_original_with_verified_normalized_answer(self):
        answer = "甲方提交；乙方审批 [1]。"
        verifier = _VerifierLLM(["supported", "supported"])
        events, _ = await self._run(answer, [_candidate("甲方提交，乙方审批。")], verifier)
        completed = events[-1]
        self.assertTrue(completed.verification.supported)
        self.assertEqual(2, completed.verification.claims_total)
        self.assertEqual("甲方提交 [1]；乙方审批 [1]。", completed.answer)
        self.assertEqual(1, sum(isinstance(e, RagCorrectionStart) for e in events))
        self.assertEqual(0, completed.execution["corrections"])
        self.assertEqual(answer, "".join(e.delta for e in events if isinstance(e, RagDelta) and e.provisional))
        prompt = verifier.messages[0][-1]["content"]
        self.assertIn('"citations": [1]', prompt)
        self.assertEqual(2, prompt.count('"citations": [1]'))

    async def test_disabled_llm_verifier_does_not_repair_citations(self):
        verifier = _VerifierLLM()
        events, _ = await self._run(
            "甲方提交；乙方审批 [1]。", [_candidate("甲方提交，乙方审批。")],
            verifier, enable_verifier=False,
        )
        self.assertEqual([], verifier.messages)
        self.assertFalse(events[-1].verification.supported)
        self.assertEqual(FALLBACK_NOT_GROUNDED, events[-1].answer)

    async def test_unsupported_clauses_remain_rejected_even_with_other_uncited_evidence(self):
        for first, second, evidence, other in (
            ("甲方提交", "乙方审批", "乙方审批。", []),
            ("甲方提交", "乙方审批", "乙方审批。", [_candidate("甲方提交，独有未引用证据。")]),
            ("银行用途是投资", "账户仅用于报销", "账户仅用于报销。", []),
        ):
            with self.subTest(first=first, other=bool(other)):
                verifier = _VerifierLLM(["unsupported", "supported"])
                events, _ = await self._run(
                    f"{first}；{second} [1]。", [_candidate(evidence), *other], verifier,
                )
                completed = events[-1]
                self.assertFalse(completed.verification.supported)
                self.assertNotIn(first, completed.answer)
                self.assertIn(f"{second} [1]", completed.answer)
                self.assertEqual("partial", completed.verification.status)
                prompt = verifier.messages[0]
                self.assertIn("不得用未被该断言引用的证据补强", prompt[0]["content"])
                self.assertNotIn("独有未引用证据", prompt[-1]["content"])

    async def test_partial_retention_keeps_supported_first_clause_from_checked_answer(self):
        verifier = _VerifierLLM(["supported", "unsupported"])
        events, _ = await self._run(
            "甲方提交；乙方审批 [1]。", [_candidate("甲方提交。")], verifier,
        )
        self.assertIn("甲方提交 [1]", events[-1].answer)
        self.assertNotIn("乙方审批", events[-1].answer)
        self.assertEqual("partial", events[-1].execution["path"])

    async def test_failed_correction_falls_back_to_original_checked_claims(self):
        verifier = _VerifierLLM(["supported", "unsupported"], ["unsupported", "unsupported"])
        events, corrected = await self._run(
            "甲方提交；乙方审批 [1]。", [_candidate("甲方提交。")], verifier,
            correction="错误重试；虚构重试 [1]。", enable_regenerate=True,
        )
        self.assertEqual(2, len(verifier.messages))
        self.assertIn("甲方提交 [1]", events[-1].answer)
        self.assertNotIn("乙方审批", events[-1].answer)
        self.assertNotIn("重试", events[-1].answer)
        feedback = json.loads(corrected.messages[-2]["content"].split("\n", 1)[1])
        self.assertEqual("甲方提交 [1]；乙方审批 [1]。", feedback["previous_draft"])
        self.assertIn("错误重试 [1]；虚构重试 [1]。", verifier.messages[1][-1]["content"])

    async def test_corrected_partial_retention_uses_corrected_checked_answer(self):
        verifier = _VerifierLLM(["unsupported", "unsupported"], ["supported", "unsupported"])
        events, _ = await self._run(
            "错误初稿；虚构初稿 [1]。", [_candidate("甲方提交。")], verifier,
            correction="甲方提交；乙方审批 [1]。", enable_regenerate=True,
        )
        self.assertIn("甲方提交 [1]", events[-1].answer)
        self.assertNotIn("乙方审批", events[-1].answer)
        self.assertNotIn("初稿", events[-1].answer)


if __name__ == "__main__":
    unittest.main()

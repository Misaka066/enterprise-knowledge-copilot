import json
import unittest
import uuid
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

from app.observability.budget import ModelBudgetExceededError
from app.observability.execution_meter import (
    MeteredEmbedding,
    MeteredLLM,
    current_execution_meter,
    use_execution_meter,
)
from app.ingestion.tokenizer import estimate_tokens
from app.providers.base import LLMResult
from app.rag.execution import (
    RagCompleted,
    RagCorrectionStart,
    RagDelta,
    RagExecutionDependencies,
    RagExecutionEngine,
    RagExecutionRequest,
    RagProgress,
    RagVerification,
    _diversify_recovery_queries,
)
from app.rag.generator import FALLBACK_NO_CONTEXT, FALLBACK_NOT_GROUNDED
from app.rag.prompt import (
    build_chat_messages_with_budget,
    build_correction_messages_with_budget,
)
from app.rag.verifier import (
    VERIFIER_UNAVAILABLE_MESSAGE,
    VerificationResult,
    split_cited_claims,
)
from app.retrieval.vector_search import Candidate


def _candidate() -> Candidate:
    return Candidate(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=0,
        content="Scribe 持续记录事故时间线。",
        heading_path="Roles > Scribe",
        page_from=1,
        page_to=1,
        score=0.9,
    )


class _Embedding:
    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2] for _ in texts]


class _LLM:
    def __init__(self, content: str) -> None:
        self.content = content

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        return LLMResult(content=self.content, token_in=10, token_out=5, cost=0.01)


class _FailingLLM:
    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        raise RuntimeError("provider unavailable")


class CorrectionPromptBudgetTest(unittest.TestCase):
    def test_feedback_clips_or_omits_old_draft_without_displacing_packed_evidence(self) -> None:
        first = replace(_candidate(), content="蓝组件由外壳保护。", heading_path="蓝组件")
        oversized = replace(_candidate(), content="过长的次要资料" * 3000)
        last = replace(_candidate(), content="橙组件有两个接口。", heading_path="橙组件")
        question = "蓝组件如何保护，橙组件有什么接口？"
        base, context_trace = build_chat_messages_with_budget(
            question, [first, oversized, last], answer_profile="baseline-v3", max_prompt_tokens=1500,
        )
        original = deepcopy(base)
        self.assertEqual([first.chunk_id, last.chunk_id], [
            candidate.chunk_id for candidate in context_trace["_packed_candidates"]
        ])
        self.assertIn("[2]\n标题: 橙组件", base[-1]["content"])
        kwargs = {
            "reason": "missing_or_invalid_citation",
            "missing_questions": ["橙组件有什么接口？"],
            "unsupported_claims": ['橙组件有两个"接口"'],
        }
        without_draft, _ = build_correction_messages_with_budget(
            base, previous_answer="", **kwargs, answer_profile="baseline-v3", max_prompt_tokens=1500,
        )
        feedback_only_budget = sum(estimate_tokens(row["content"]) + 4 for row in without_draft)
        draft = "蓝组件由外壳保护 [1]。" * 2000

        for budget, expect_prefix in ((1500, True), (feedback_only_budget, False)):
            with self.subTest(budget=budget):
                packed, trace = build_correction_messages_with_budget(
                    base, previous_answer=draft, **kwargs, answer_profile="baseline-v3", max_prompt_tokens=budget,
                )
                feedback = json.loads(packed[-2]["content"].split("\n", 1)[1])
                kept_draft = feedback.get("previous_draft", "")
                self.assertEqual(expect_prefix, bool(kept_draft))
                self.assertTrue(draft.startswith(kept_draft))
                self.assertLess(len(kept_draft), len(draft))
                self.assertEqual(kwargs["unsupported_claims"][0], feedback["unsupported_claims"])
                self.assertEqual(kwargs["missing_questions"][0], feedback["missing_questions"])
                self.assertEqual(original, base)
                self.assertEqual(original, packed[:-2] + [packed[-1]])
                self.assertIn(question, packed[-1]["content"])
                actual = sum(estimate_tokens(row["content"]) + 4 for row in packed)
                self.assertEqual(actual, trace["actual_prompt_tokens"])
                self.assertLessEqual(actual, budget)
                self.assertFalse(trace["correction_feedback_omitted"])
                self.assertTrue(trace["previous_draft_truncated"])
                self.assertEqual((packed, trace), build_correction_messages_with_budget(
                    base, previous_answer=draft, **kwargs, answer_profile="baseline-v3", max_prompt_tokens=budget,
                ))


class RagExecutionEngineTest(unittest.IsolatedAsyncioTestCase):
    async def test_early_stream_close_restores_execution_meter_context(self) -> None:
        engine = RagExecutionEngine()
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="close before retrieval",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={},
        )
        events = engine.stream(request)

        first = await anext(events)
        self.assertIsInstance(first, RagProgress)
        self.assertEqual("retrieving", first.stage)
        self.assertIsNotNone(current_execution_meter())

        await events.aclose()
        self.assertIsNone(current_execution_meter())

    def test_recovery_queries_split_role_comparison_and_keep_other_topic(self) -> None:
        queries = _diversify_recovery_queries(
            [
                "Incident Commander 与 Scribe 各自的具体分工划分",
                "postmortem owner 的指定者与时间",
            ]
        )

        self.assertEqual(
            [
                "Incident Commander 的职责",
                "Scribe 的职责",
                "postmortem owner 的指定者与时间",
            ],
            queries,
        )

    async def test_no_context_refuses_without_provider_generation(self) -> None:
        async def retrieve_many(db, queries, kb_ids, **kwargs):
            return []

        def unexpected_llm_factory(runtime, **kwargs):
            raise AssertionError("empty retrieval must not call a generation provider")

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=unexpected_llm_factory,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="知识库没有覆盖的问题是什么？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={
                "enable_graphrag": False,
                "enable_regenerate": False,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
            },
        )

        events = [event async for event in engine.stream(request)]
        stages = [event.stage for event in events if isinstance(event, RagProgress)]
        completed = events[-1]
        displayed = "".join(
            event.delta for event in events if isinstance(event, RagDelta)
        )

        self.assertEqual(
            ["retrieving", "context_packed", "no_context", "generating"],
            stages,
        )
        self.assertIsInstance(completed, RagCompleted)
        self.assertEqual(FALLBACK_NO_CONTEXT, displayed)
        self.assertEqual(FALLBACK_NO_CONTEXT, completed.answer)
        self.assertEqual([], completed.candidates)
        self.assertFalse(completed.verification.supported)
        self.assertEqual("no_context", completed.verification.reason)
        self.assertEqual("not_answered", completed.verification.coverage)
        self.assertEqual([], completed.verification.citations)
        self.assertEqual("refused", completed.execution["path"])

    def _no_context_recovery_settings(self, **overrides) -> dict:
        return {
            "enable_agentic": True,
            "enable_graphrag": False,
            "enable_verifier": True,
            "enable_regenerate": True,
            "enable_query_rewrite": True,
            "max_generation_context_chunks": 6,
            "max_prompt_tokens": 6000,
            "rerank_provider": "none",
            **overrides,
        }

    @staticmethod
    def _no_context_verification(question: str) -> VerificationResult:
        return VerificationResult(
            answer=FALLBACK_NO_CONTEXT,
            supported=False,
            status="unsupported",
            confidence=0.1,
            citations=[],
            reason="no_context",
            coverage="not_answered",
            verification_mode="llm_batch",
            missing_questions=[question],
        )

    async def test_no_context_with_candidates_recovers_when_corrective_retrieval_finds_new_evidence(self) -> None:
        # R-04: a first-pass refusal is not terminal when a bounded corrective
        # retrieval surfaces evidence the first pass never saw.
        unrelated = replace(_candidate(), content="差旅报销须在七个工作日内提交。", heading_path="财务 > 报销")
        relevant = replace(_candidate(), content="VPN 首次接入需要完成 MFA 绑定。", heading_path="IT > VPN")
        retrieve_queries: list[list[str]] = []
        verify_calls = 0
        sequence: list[str] = []

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            retrieve_queries.append(list(queries))
            await MeteredEmbedding(_Embedding(), estimated_cost=0.01).embed(queries)
            if len(retrieve_queries) == 1:
                return [unrelated]
            self.assertIn(unrelated, kwargs.get("extra_candidates") or [])
            return [unrelated, relevant]

        async def verify(answer, candidates, **kwargs):
            nonlocal verify_calls
            verify_calls += 1
            sequence.append(f"verify_{verify_calls}")
            await MeteredLLM(_LLM("{}"), purpose="verifier").generate([])
            if verify_calls == 1:
                return self._no_context_verification(kwargs["question"])
            self.assertEqual([unrelated.chunk_id, relevant.chunk_id], [c.chunk_id for c in candidates])
            return VerificationResult(
                answer=answer,
                supported=True,
                status="supported",
                confidence=0.85,
                citations=[relevant],
                reason="llm_claims_supported:1/1",
                claims_total=1,
                claims_supported=1,
                coverage="complete",
                verification_mode="llm_batch",
            )

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            sequence.append(purpose)
            content = {
                "chat": "未在知识库中找到充分依据，无法基于知识库回答。",
                "router": '{"standalone_question":"VPN 首次接入要求","queries":["VPN 首次接入 MFA","VPN 接入 前置条件"]}',
                "regenerate": "VPN 首次接入需要完成 MFA 绑定 [2]。",
            }[purpose]
            return MeteredLLM(_LLM(content), purpose=purpose)

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(), question="VPN 首次接入需要什么？", kb_ids=[uuid.uuid4()],
            history=[], memories=[], runtime_settings=self._no_context_recovery_settings(),
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))
        correction_index = next(i for i, e in enumerate(events) if isinstance(e, RagCorrectionStart))
        displayed_after_correction = ""
        for event in events[correction_index:]:
            if isinstance(event, RagCorrectionStart):
                displayed_after_correction = ""
            elif isinstance(event, RagDelta):
                displayed_after_correction += event.delta

        self.assertEqual(["chat", "verify_1", "router", "regenerate", "verify_2"], sequence)
        self.assertEqual(2, len(retrieve_queries))
        self.assertEqual(["VPN 首次接入 MFA", "VPN 接入 前置条件"], retrieve_queries[1])
        self.assertEqual("answer_not_grounded", events[correction_index].reason)
        self.assertEqual("VPN 首次接入需要完成 MFA 绑定 [1]。", completed.answer)
        self.assertEqual([relevant.chunk_id], [item.chunk_id for item in completed.verification.citations])
        self.assertEqual(completed.answer, displayed_after_correction)
        self.assertTrue(completed.verification.supported)
        self.assertEqual([relevant.chunk_id], [c.chunk_id for c in completed.verification.citations])
        self.assertEqual("corrected", completed.execution["path"])
        stages = completed.turn_trace["stages"]
        self.assertEqual([1, 2], [s["round"] for s in stages if s["name"] == "verification"])
        self.assertEqual(["regenerate", "verification", "delivery"], [s["name"] for s in stages[-3:]])
        self.assertEqual(1, completed.execution["corrections"])
        self.assertEqual(7, completed.execution["model_calls"])
        corrective = next(c for c in completed.tool_calls if c.get("args", {}).get("corrective_round") == 1)
        self.assertEqual("answer_not_grounded", corrective["args"]["reason"])

    async def test_no_context_without_new_evidence_refuses_without_regeneration(self) -> None:
        # True knowledge gaps must not pay for regeneration: when the corrective
        # retrieval returns nothing new, the refusal stands after one router call.
        candidate = _candidate()
        llm_purposes: list[str] = []
        retrieve_calls = 0

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            nonlocal retrieve_calls
            retrieve_calls += 1
            await MeteredEmbedding(_Embedding(), estimated_cost=0.01).embed(queries)
            return [candidate]

        async def verify(answer, candidates, **kwargs):
            await MeteredLLM(_LLM("{}"), purpose="verifier").generate([])
            return self._no_context_verification(kwargs["question"])

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            llm_purposes.append(purpose)
            if purpose == "regenerate":
                raise AssertionError("no new evidence must not trigger regeneration")
            content = {
                "chat": "未在知识库中找到充分依据，无法基于知识库回答。",
                "router": '{"queries":["VPN 报销 政策"]}',
            }[purpose]
            return MeteredLLM(_LLM(content), purpose=purpose)

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(), question="VPN 可以报销吗？", kb_ids=[uuid.uuid4()],
            history=[], memories=[], runtime_settings=self._no_context_recovery_settings(),
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))
        stages = [event.stage for event in events if isinstance(event, RagProgress)]

        self.assertEqual(["chat", "router"], llm_purposes)
        self.assertEqual(2, retrieve_calls)
        self.assertNotIn("regenerating", stages)
        self.assertEqual(FALLBACK_NOT_GROUNDED, completed.answer)
        self.assertEqual("answer_not_grounded", completed.verification.reason)
        self.assertEqual("not_answered", completed.verification.coverage)
        self.assertEqual([], completed.verification.citations)
        self.assertEqual("refused", completed.execution["path"])
        self.assertEqual(0, completed.execution["corrections"])
        self.assertEqual(5, completed.execution["model_calls"])
        skipped = next(c for c in completed.tool_calls if c["tool"] == "regenerate")
        self.assertEqual("skipped", skipped["status"])
        self.assertEqual("no_new_evidence", skipped["result"]["reason"])

    async def test_no_context_recovery_requires_agentic_retrieval(self) -> None:
        candidate = _candidate()
        llm_purposes: list[str] = []
        retrieve_calls = 0

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            nonlocal retrieve_calls
            retrieve_calls += 1
            return [candidate]

        async def verify(answer, candidates, **kwargs):
            return self._no_context_verification(kwargs["question"])

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            llm_purposes.append(purpose)
            if purpose != "chat":
                raise AssertionError("no_context without agentic retrieval must stay terminal")
            return _LLM("未在知识库中找到充分依据，无法基于知识库回答。")

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(), question="VPN 可以报销吗？", kb_ids=[uuid.uuid4()],
            history=[], memories=[],
            runtime_settings=self._no_context_recovery_settings(enable_agentic=False),
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))

        self.assertEqual(["chat"], llm_purposes)
        self.assertEqual(1, retrieve_calls)
        self.assertEqual(FALLBACK_NOT_GROUNDED, completed.answer)
        self.assertEqual("answer_not_grounded", completed.verification.reason)
        self.assertEqual("refused", completed.execution["path"])
        self.assertEqual(0, completed.execution["corrections"])

    async def test_empty_retrieval_never_starts_recovery(self) -> None:
        # Retrieval has no score floor: an empty pool means no accessible chunk
        # exists, so a second search cannot change the outcome.
        retrieve_calls = 0

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            nonlocal retrieve_calls
            retrieve_calls += 1
            return []

        def unexpected_llm_factory(runtime, **kwargs):
            raise AssertionError("empty retrieval must not call any provider")

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=unexpected_llm_factory,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(), question="知识库没有覆盖的问题是什么？", kb_ids=[uuid.uuid4()],
            history=[], memories=[], runtime_settings=self._no_context_recovery_settings(),
        )

        events = [event async for event in engine.stream(request)]
        completed = events[-1]

        self.assertIsInstance(completed, RagCompleted)
        self.assertEqual(1, retrieve_calls)
        self.assertEqual(FALLBACK_NO_CONTEXT, completed.answer)
        self.assertEqual("no_context", completed.verification.reason)
        self.assertEqual("refused", completed.execution["path"])
        self.assertEqual(0, completed.execution["model_calls"])

    async def test_verifier_unavailable_is_not_presented_as_no_context(self) -> None:
        candidate = _candidate()

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            return [candidate]

        async def verify(answer, candidates, **kwargs):
            return VerificationResult(
                answer=FALLBACK_NO_CONTEXT,
                supported=False,
                status="unsupported",
                confidence=0.1,
                citations=[],
                reason="verifier_unavailable",
                coverage="not_answered",
                verification_mode="llm_batch",
                degraded_reason="verifier_unavailable",
            )

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=lambda runtime, **kwargs: _LLM(
                    "响应时间为 30 分钟 [1]。"
                ),
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="这个项目的响应时间是什么？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={
                "enable_verifier": True,
                "enable_regenerate": True,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))

        self.assertEqual(VERIFIER_UNAVAILABLE_MESSAGE, completed.answer)
        self.assertEqual("verifier_unavailable", completed.verification.reason)
        self.assertEqual("verifier_unavailable", completed.execution["degraded_reason"])
        self.assertEqual("refused", completed.execution["path"])
        self.assertNotIn(
            "regenerating",
            [event.stage for event in events if isinstance(event, RagProgress)],
        )

    async def test_supported_but_unresponsive_answer_is_refused_by_execution_contract(self) -> None:
        candidate = _candidate()

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            return [candidate]

        async def verify(answer, candidates, **kwargs):
            return VerificationResult(
                answer=answer,
                supported=True,
                status="supported",
                confidence=0.9,
                citations=[candidate],
                reason="llm_claims_supported:1/1",
                claims_total=1,
                claims_supported=1,
                coverage="not_answered",
                verification_mode="llm_batch",
            )

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=lambda runtime, **kwargs: _LLM(
                    "Scribe 负责持续记录事故时间线 [1]。"
                ),
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="VPN 可以报销吗？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={
                "enable_agentic": True,
                "enable_graphrag": False,
                "enable_verifier": True,
                "enable_regenerate": True,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))

        self.assertEqual(FALLBACK_NOT_GROUNDED, completed.answer)
        self.assertEqual("answer_not_grounded", completed.verification.reason)
        self.assertEqual("not_answered", completed.verification.coverage)
        self.assertEqual([], completed.verification.citations)
        self.assertEqual("refused", completed.execution["path"])

    async def test_supported_claims_with_partial_coverage_are_delivered_with_the_gap(self) -> None:
        # R-05: every claim is supported but a sub-question is missing. The
        # verified content stays; the gap is stated instead of refusing outright.
        candidate = _candidate()

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            return [candidate]

        async def verify(answer, candidates, **kwargs):
            return VerificationResult(
                answer=answer,
                supported=True,
                status="supported",
                confidence=0.9,
                citations=[candidate],
                reason="llm_claims_supported:1/1",
                claims_total=1,
                claims_supported=1,
                coverage="partial",
                verification_mode="llm_batch",
                missing_questions=["Incident Commander 的职责"],
            )

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=lambda runtime, **kwargs: _LLM(
                    "Scribe 负责持续记录事故时间线 [1]。"
                ),
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="Incident Commander 与 Scribe 如何分工？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={
                "enable_graphrag": False,
                "enable_verifier": True,
                "enable_regenerate": False,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))
        correction_index = next(i for i, e in enumerate(events) if isinstance(e, RagCorrectionStart))
        displayed = "".join(e.delta for e in events[correction_index:] if isinstance(e, RagDelta))

        self.assertEqual(
            "Scribe 负责持续记录事故时间线 [1]。\n\n本轮尚未确认以下问题的充分依据：Incident Commander 的职责",
            completed.answer,
        )
        self.assertEqual(completed.answer, displayed)
        self.assertEqual("coverage_incomplete", events[correction_index].reason)
        self.assertFalse(completed.verification.supported)
        self.assertEqual("partial", completed.verification.status)
        self.assertEqual("coverage_incomplete", completed.verification.reason)
        self.assertEqual("partial", completed.verification.coverage)
        self.assertEqual([candidate.chunk_id], [c.chunk_id for c in completed.verification.citations])
        self.assertEqual("partial", completed.execution["path"])
        self.assertEqual(0, completed.execution["corrections"])

    async def test_partial_support_keeps_verified_claims_and_renumbers_citations(self) -> None:
        scribe = replace(_candidate(), content="Scribe 持续记录事故时间线。", heading_path="Roles > Scribe")
        commander = replace(_candidate(), content="Incident Commander 统筹事故响应。", heading_path="Roles > IC")
        owner = replace(_candidate(), content="postmortem owner 由 IC 在复盘会上指定。", heading_path="Postmortem")
        draft = (
            "Incident Commander 负责批准所有变更 [2]。"
            "Scribe 负责持续记录事故时间线 [1]。"
            "postmortem owner 由 Incident Commander 指定 [3]。"
        )

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            return [scribe, commander, owner]

        async def verify(answer, candidates, **kwargs):
            return VerificationResult(
                answer=FALLBACK_NO_CONTEXT,
                supported=False,
                status="partial",
                confidence=0.35,
                citations=[],
                reason="llm_claims_partial:2/3",
                claims_total=3,
                claims_supported=2,
                coverage="complete",
                verification_mode="llm_batch",
                unsupported_claims=["Incident Commander 负责批准所有变更"],
            )

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=lambda runtime, **kwargs: _LLM(draft),
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="Incident Commander 与 Scribe 如何分工，并由谁指定 postmortem owner？",
            kb_ids=[uuid.uuid4()], history=[], memories=[],
            runtime_settings={
                "enable_graphrag": False, "enable_verifier": True, "enable_regenerate": False,
                "max_generation_context_chunks": 6, "max_prompt_tokens": 6000,
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))

        self.assertEqual(
            "Scribe 负责持续记录事故时间线 [1]。postmortem owner 由 Incident Commander 指定 [2]。"
            "\n\n其余内容本轮未能确认充分依据，已略去。",
            completed.answer,
        )
        self.assertNotIn("批准所有变更", completed.answer)
        self.assertEqual([scribe.chunk_id, owner.chunk_id], [c.chunk_id for c in completed.verification.citations])
        self.assertEqual("partial", completed.verification.status)
        self.assertEqual("llm_claims_partial:2/3", completed.verification.reason)
        self.assertEqual("partial", completed.execution["path"])

    async def test_failed_correction_falls_back_to_the_drafts_supported_claims(self) -> None:
        # The correction round made things worse (fully unsupported). The
        # user still receives the claims the first verification supported.
        scribe = replace(_candidate(), content="Scribe 持续记录事故时间线。", heading_path="Roles > Scribe")
        other = replace(_candidate(), content="postmortem 需在 5 个工作日内完成。", heading_path="Postmortem")
        verify_calls = 0

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            await MeteredEmbedding(_Embedding(), estimated_cost=0.01).embed(queries)
            return [scribe, other]

        async def verify(answer, candidates, **kwargs):
            nonlocal verify_calls
            verify_calls += 1
            await MeteredLLM(_LLM("{}"), purpose="verifier").generate([])
            if verify_calls == 1:
                return VerificationResult(
                    answer=FALLBACK_NO_CONTEXT, supported=False, status="partial", confidence=0.35,
                    citations=[], reason="coverage_incomplete", claims_total=2, claims_supported=1,
                    coverage="partial", verification_mode="llm_batch",
                    unsupported_claims=["Incident Commander 在 10 分钟内接管"],
                    missing_questions=["Incident Commander 的响应时限"],
                )
            return VerificationResult(
                answer=FALLBACK_NO_CONTEXT, supported=False, status="unsupported", confidence=0.1,
                citations=[], reason="llm_claims_unsupported:0/1", claims_total=1, claims_supported=0,
                coverage="complete", verification_mode="llm_batch",
                unsupported_claims=["Incident Commander 在 5 分钟内接管"],
            )

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            content = {
                "chat": "Scribe 负责持续记录事故时间线 [1]。Incident Commander 在 10 分钟内接管 [2]。",
                "router": '{"queries":["Incident Commander 响应时限"]}',
                "regenerate": "Incident Commander 在 5 分钟内接管 [2]。",
            }[purpose]
            return MeteredLLM(_LLM(content), purpose=purpose)

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(), question="Scribe 做什么，Incident Commander 多久内接管？",
            kb_ids=[uuid.uuid4()], history=[], memories=[],
            runtime_settings=self._no_context_recovery_settings(),
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))
        final_deltas = "".join(
            e.delta for e in events if isinstance(e, RagDelta) and not e.provisional
        )

        self.assertEqual(2, verify_calls)
        self.assertEqual(
            "Scribe 负责持续记录事故时间线 [1]。\n\n本轮尚未确认以下问题的充分依据：Incident Commander 的响应时限",
            completed.answer,
        )
        self.assertEqual(completed.answer, final_deltas)
        self.assertEqual([scribe.chunk_id], [c.chunk_id for c in completed.verification.citations])
        self.assertEqual("partial", completed.verification.status)
        self.assertEqual("coverage_incomplete", completed.verification.reason)
        self.assertEqual("partial", completed.execution["path"])
        self.assertEqual(1, completed.execution["corrections"])
        self.assertLessEqual(completed.execution["model_calls"], 7)

    async def test_partial_without_any_supported_claim_still_refuses(self) -> None:
        candidate = _candidate()

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            return [candidate]

        async def verify(answer, candidates, **kwargs):
            return VerificationResult(
                answer=FALLBACK_NO_CONTEXT,
                supported=False,
                status="partial",
                confidence=0.35,
                citations=[],
                reason="coverage_incomplete",
                claims_total=1,
                claims_supported=0,
                coverage="partial",
                verification_mode="llm_batch",
                unsupported_claims=["知识库未说明 Scribe 的职责"],
                missing_questions=["Scribe 的职责"],
            )

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=lambda runtime, **kwargs: _LLM("知识库未说明 Scribe 的职责 [1]。"),
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(), question="Scribe 的职责是什么？", kb_ids=[uuid.uuid4()],
            history=[], memories=[],
            runtime_settings={
                "enable_graphrag": False, "enable_verifier": True, "enable_regenerate": False,
                "max_generation_context_chunks": 6, "max_prompt_tokens": 6000,
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))

        self.assertEqual(FALLBACK_NOT_GROUNDED, completed.answer)
        self.assertEqual("unsupported", completed.verification.status)
        self.assertEqual([], completed.verification.citations)
        self.assertEqual("refused", completed.execution["path"])

        from app.models.conversation import Message
        from app.services.feedback_service import allowed_feedback_kinds, REPORT_ONLY
        saved = Message(role="assistant", message_kind="chat", content=completed.answer,
                        verification_status=completed.verification.status,
                        verification_reason=completed.verification.reason)
        self.assertEqual(REPORT_ONLY, allowed_feedback_kinds(saved))

    async def test_provider_failure_exposes_metered_cost_to_the_route(self) -> None:
        candidate = _candidate()

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            await MeteredEmbedding(_Embedding(), estimated_cost=0.01).embed(queries)
            return [candidate]

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=lambda runtime, **kwargs: MeteredLLM(
                    _FailingLLM(),
                    purpose=kwargs.get("purpose", "chat"),
                    estimated_cost=0.01,
                ),
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="Scribe 的职责是什么？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={
                "enable_graphrag": False,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
            },
        )

        with self.assertRaises(RuntimeError) as captured:
            _ = [event async for event in engine.stream(request)]

        execution = captured.exception.rag_execution
        self.assertEqual(2, execution["model_calls"])
        self.assertEqual(0.02, execution["cost"])
        self.assertEqual("provider_error", execution["degraded_reason"])

    async def test_direct_answer_uses_three_model_calls_and_streams_only_after_verification(self) -> None:
        candidate = _candidate()

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            await MeteredEmbedding(_Embedding(), estimated_cost=0.01).embed(queries)
            return [candidate]

        async def verify(answer, candidates, **kwargs):
            await MeteredLLM(_LLM("{}"), purpose="verifier").generate([])
            return VerificationResult(
                answer=answer,
                supported=True,
                status="supported",
                confidence=0.85,
                citations=[candidate],
                reason="llm_claims_supported:1/1",
                claims_total=1,
                claims_supported=1,
                coverage="complete",
                verification_mode="llm_batch",
            )

        deps = RagExecutionDependencies(
            retrieve_many=retrieve_many,
            graph_search=lambda *args, **kwargs: _empty_candidates(),
            llm_factory=lambda runtime, **kwargs: MeteredLLM(
                _LLM("Scribe 负责持续记录事故时间线 [1]。"),
                purpose=kwargs.get("purpose", "chat"),
            ),
            verify_with_llm=verify,
        )
        engine = RagExecutionEngine(dependencies=deps)
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="Scribe 的职责是什么？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={
                "enable_agentic": True,
                "enable_graphrag": False,
                "enable_verifier": True,
                "enable_regenerate": True,
                "enable_query_rewrite": True,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
                "rerank_provider": "none",
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))
        displayed = "".join(event.delta for event in events if isinstance(event, RagDelta))

        self.assertEqual(completed.answer, displayed)
        self.assertEqual(3, completed.execution["model_calls"])
        self.assertEqual(
            {"embedding": 1, "chat": 1, "verifier": 1},
            completed.execution["calls_by_purpose"],
        )
        self.assertEqual("direct", completed.execution["path"])

    async def test_failed_first_answer_recovers_once_without_exceeding_seven_calls(self) -> None:
        candidate = _candidate()
        supplemental = _candidate()
        retrieve_calls = 0
        verify_calls = 0
        regenerate_messages: list[dict] = []
        router_messages: list[dict] = []
        sequence: list[str] = []

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            nonlocal retrieve_calls
            retrieve_calls += 1
            await MeteredEmbedding(_Embedding(), estimated_cost=0.01).embed(queries)
            if retrieve_calls == 1:
                return [candidate]
            self.assertIn(candidate, kwargs.get("extra_candidates") or [])
            return [candidate, supplemental]

        async def verify(answer, candidates, **kwargs):
            nonlocal verify_calls
            verify_calls += 1
            sequence.append(f"verify_{verify_calls}_called")
            await MeteredLLM(_LLM("{}"), purpose="verifier").generate([])
            if verify_calls == 1:
                return VerificationResult(
                    answer="知识库中没有找到足够依据。",
                    supported=False,
                    status="partial",
                    confidence=0.35,
                    citations=[],
                    reason="coverage_incomplete",
                    claims_total=2,
                    claims_supported=1,
                    coverage="partial",
                    verification_mode="llm_batch",
                    unsupported_claims=["谁指定 postmortem owner"],
                    missing_questions=["谁指定 postmortem owner？"],
                )
            return VerificationResult(
                answer=answer,
                supported=True,
                status="supported",
                confidence=0.85,
                citations=[candidate],
                reason="llm_claims_supported:1/1",
                claims_total=1,
                claims_supported=1,
                coverage="complete",
                verification_mode="llm_batch",
            )

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            content = {
                "chat": "记录工作由某个角色完成 [1]。",
                "router": (
                    '{"standalone_question":"事故时间线由谁记录",'
                    '"queries":["事故时间线 记录角色"]}'
                ),
                "regenerate": "Scribe 负责持续记录事故时间线 [1]。",
            }[purpose]

            class _CapturingLLM(_LLM):
                async def generate(self, messages, **generate_kwargs):
                    if purpose == "regenerate":
                        sequence.append("regenerate_called")
                        regenerate_messages.extend(messages)
                    if purpose == "router":
                        router_messages.extend(messages)
                    return await super().generate(messages, **generate_kwargs)

            return MeteredLLM(_CapturingLLM(content), purpose=purpose)

        # Asserts the baseline-v3 correction layout and wording; candidate-v4 is
        # covered in test_answer_profiles.
        engine = RagExecutionEngine(
            answer_profile="baseline-v3",
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="Incident Commander 与 Scribe 如何分工，并由谁指定 postmortem owner？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={
                "enable_agentic": True,
                "enable_graphrag": False,
                "enable_verifier": True,
                "enable_regenerate": True,
                "enable_query_rewrite": True,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
                "rerank_provider": "none",
            },
        )

        events = []
        async for event in engine.stream(request):
            if isinstance(event, RagProgress) and event.stage in {
                "regenerating",
                "verifying",
            }:
                sequence.append(event.stage)
            events.append(event)
        completed = next(event for event in events if isinstance(event, RagCompleted))

        self.assertEqual(
            [
                "verifying",
                "verify_1_called",
                "regenerating",
                "regenerate_called",
                "verifying",
                "verify_2_called",
            ],
            sequence,
        )
        self.assertTrue(completed.verification.supported)
        self.assertEqual("corrected", completed.execution["path"])
        self.assertEqual(1, completed.execution["corrections"])
        self.assertEqual(7, completed.execution["model_calls"])
        correction_prompt = "\n".join(
            str(message.get("content", "")) for message in regenerate_messages
        )
        feedback = json.loads(regenerate_messages[-2]["content"].split("\n", 1)[1])
        self.assertEqual("记录工作由某个角色完成 [1]。", feedback["previous_draft"])
        self.assertEqual("谁指定 postmortem owner", feedback["unsupported_claims"])
        self.assertEqual("谁指定 postmortem owner？", feedback["missing_questions"])
        self.assertIn("重新覆盖原问题的每个明确子问题", correction_prompt)
        self.assertIn(request.question, regenerate_messages[-1]["content"])
        self.assertEqual(regenerate_messages, completed.messages)
        self.assertLessEqual(sum(estimate_tokens(row["content"]) + 4 for row in regenerate_messages), 6000)
        router_prompt = "\n".join(
            str(message.get("content", "")) for message in router_messages
        )
        self.assertIn("不同角色的职责应分别检索", router_prompt)
        self.assertIn("指定者与指定时间应合并", router_prompt)

    async def test_complete_coverage_claim_failure_rewrites_without_second_retrieval(self) -> None:
        candidate = _candidate()
        retrieve_calls = 0
        verify_calls = 0

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            nonlocal retrieve_calls
            retrieve_calls += 1
            await MeteredEmbedding(_Embedding(), estimated_cost=0.01).embed(queries)
            return [candidate]

        async def verify(answer, candidates, **kwargs):
            nonlocal verify_calls
            verify_calls += 1
            await MeteredLLM(_LLM("{}"), purpose="verifier").generate([])
            if verify_calls == 1:
                return VerificationResult(
                    answer="知识库中没有找到足够依据。",
                    supported=False,
                    status="unsupported",
                    confidence=0.1,
                    citations=[],
                    reason="llm_claims_unsupported:0/1",
                    claims_total=1,
                    claims_supported=0,
                    coverage="complete",
                    verification_mode="llm_batch",
                    unsupported_claims=["Scribe 负责批准事故变更"],
                )
            return VerificationResult(
                answer=answer,
                supported=True,
                status="supported",
                confidence=0.85,
                citations=[candidate],
                reason="llm_claims_supported:1/1",
                claims_total=1,
                claims_supported=1,
                coverage="complete",
                verification_mode="llm_batch",
            )

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            if purpose == "router":
                raise AssertionError("complete coverage must not trigger another retrieval")
            content = (
                "Scribe 负责批准事故变更 [1]。"
                if purpose == "chat"
                else "Scribe 负责持续记录事故时间线 [1]。"
            )
            return MeteredLLM(_LLM(content), purpose=purpose)

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="Scribe 的职责是什么？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={
                "enable_agentic": True,
                "enable_graphrag": False,
                "enable_verifier": True,
                "enable_regenerate": True,
                "enable_query_rewrite": True,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
                "rerank_provider": "none",
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))

        self.assertTrue(completed.verification.supported)
        self.assertEqual(1, retrieve_calls)
        self.assertNotIn("router", completed.execution["calls_by_purpose"])
        self.assertEqual(5, completed.execution["model_calls"])

    async def test_recovery_uses_displayed_draft_and_stops_after_one_failed_correction(self) -> None:
        blue = replace(_candidate(), content="蓝组件由外壳保护。", heading_path="蓝组件")
        orange = replace(_candidate(), content="橙组件有两个接口。", heading_path="橙组件")
        draft = "蓝组件由外壳保护 [1]。橙组件有两个接口。"
        captured: list[dict] = []
        purposes: list[str] = []

        class CapturingLLM(_LLM):
            async def generate(self, messages, **kwargs):
                captured.extend(messages)
                return await super().generate(messages, **kwargs)

        def llm_factory(runtime, **kwargs):
            purposes.append(kwargs["purpose"])
            return MeteredLLM(
                CapturingLLM("蓝组件由外壳保护。橙组件有两个接口 [1]。"),
                purpose=kwargs["purpose"],
            )

        # Asserts the baseline-v3 correction layout and wording; candidate-v4 is
        # covered in test_answer_profiles.
        engine = RagExecutionEngine(
            answer_profile="baseline-v3",
            dependencies=RagExecutionDependencies(llm_factory=llm_factory),
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(), question="蓝组件如何保护，橙组件有什么接口？",
            kb_ids=[uuid.uuid4()], history=[], memories=[],
            runtime_settings={"enable_agentic": False, "enable_verifier": False,
                              "enable_regenerate": True, "max_prompt_tokens": 6000},
        )
        # Recovery has repacked the candidates in the opposite order. The old
        # draft is preserved as data, while only the current context owns [1]/[2].
        context = engine._stage_context(request, [orange, blue])
        verification = VerificationResult(
            answer=FALLBACK_NO_CONTEXT, supported=False, status="unsupported",
            confidence=0.1, citations=[], reason="missing_or_invalid_citation",
            unsupported_claims=["橙组件有两个接口"],
        )
        with use_execution_meter(call_limit=7) as meter:
            events = [event async for event in engine._stage_recover(
                request, candidates=context.candidates, messages=context.messages,
                answer=FALLBACK_NO_CONTEXT, verification=verification,
                route="simple", path="direct", corrections=0, token_in=10, token_out=10,
                tool_calls=[], meter=meter, max_chunks=6, displayed_answer=draft,
            )]
        recovery = events[-1]
        feedback = json.loads(captured[-2]["content"].split("\n", 1)[1])
        self.assertEqual(draft, feedback["previous_draft"])
        self.assertNotEqual(FALLBACK_NO_CONTEXT, feedback["previous_draft"])
        self.assertEqual("橙组件有两个接口", feedback["unsupported_claims"])
        self.assertIn("旧引用编号必须按当前知识库片段重新核对", captured[-2]["content"])
        self.assertIn("[1]\n标题: 橙组件", captured[-1]["content"])
        self.assertIn("[2]\n标题: 蓝组件", captured[-1]["content"])
        self.assertEqual([orange.chunk_id, blue.chunk_id], [c.chunk_id for c in recovery.candidates])
        self.assertEqual(["regenerate"], purposes)
        self.assertEqual(1, meter.summary().model_calls)
        self.assertEqual(1, recovery.corrections)
        self.assertEqual("refused", recovery.path)
        self.assertEqual(FALLBACK_NOT_GROUNDED, recovery.answer)
        self.assertEqual("missing_or_invalid_citation", recovery.verification.reason)
        self.assertEqual(captured, recovery.messages)

    async def test_full_prompt_budget_skips_correction_without_another_model_call(self) -> None:
        candidate = replace(_candidate(), content="蓝组件由外壳保护。")
        _, trace = build_chat_messages_with_budget(
            "蓝组件如何保护？", [candidate], max_prompt_tokens=1024,
        )
        candidate = replace(candidate, content=candidate.content + "填" * (1024 - trace["actual_prompt_tokens"]))
        purposes: list[str] = []

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            return [candidate]

        def llm_factory(runtime, **kwargs):
            purpose = kwargs["purpose"]
            purposes.append(purpose)
            self.assertEqual("chat", purpose)
            return MeteredLLM(_LLM("蓝组件由外壳保护。"), purpose=purpose)

        engine = RagExecutionEngine(dependencies=RagExecutionDependencies(
            retrieve_many=retrieve_many, llm_factory=llm_factory,
        ))
        request = RagExecutionRequest(
            db=SimpleNamespace(), question="蓝组件如何保护？", kb_ids=[uuid.uuid4()],
            history=[], memories=[],
            runtime_settings={"enable_agentic": False, "enable_graphrag": False,
                              "enable_verifier": False, "enable_regenerate": True,
                              "enable_query_rewrite": False, "max_generation_context_chunks": 6,
                              "max_prompt_tokens": 1024, "rerank_provider": "none"},
        )
        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))
        skipped = next(event for event in events if isinstance(event, RagProgress)
                       and event.stage == "regeneration_skipped")
        self.assertTrue(skipped.details["correction_feedback_omitted"])
        self.assertLessEqual(skipped.details["actual_prompt_tokens"], 1024)
        self.assertIn(request.question, completed.messages[-1]["content"])
        self.assertEqual(["chat"], purposes)
        self.assertEqual(1, completed.execution["model_calls"])
        self.assertEqual(0, completed.execution["corrections"])
        self.assertEqual("missing_or_invalid_citation", completed.verification.reason)
        self.assertEqual(FALLBACK_NOT_GROUNDED, completed.answer)
        skipped_call = next(call for call in completed.tool_calls if call["tool"] == "regenerate")
        self.assertEqual("skipped", skipped_call["status"])
        self.assertEqual("prompt_budget_exhausted", skipped_call["result"]["reason"])

    async def test_citation_only_recovery_reserves_no_verifier_call(self) -> None:
        candidate = _candidate()

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            await MeteredEmbedding(_Embedding(), estimated_cost=0.01).embed(queries)
            return [candidate]

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            content = {
                "chat": "Scribe 负责记录事故时间线。",
                "router": '{"queries":["Scribe 事故时间线 职责"]}',
                "regenerate": "Scribe 负责记录事故时间线 [1]。",
            }[purpose]
            return MeteredLLM(_LLM(content), purpose=purpose)

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
            ),
            call_limit=5,
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="Scribe 的职责是什么？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={
                "enable_agentic": True,
                "enable_graphrag": False,
                "enable_verifier": False,
                "enable_regenerate": True,
                "enable_query_rewrite": True,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
                "rerank_provider": "none",
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))

        self.assertTrue(completed.verification.supported)
        self.assertEqual("corrected", completed.execution["path"])
        self.assertEqual(3, completed.execution["model_calls"])
        self.assertNotIn("verifier", completed.execution["calls_by_purpose"])
        self.assertNotIn("router", completed.execution["calls_by_purpose"])

    async def test_trailing_citation_only_answer_is_refused_when_regenerate_is_off(self) -> None:
        # 真实候选模型把多个子句用「；」串成一句、只在句末标一个引用编号。
        # 逐子句校验会把首个子句判为无引用；关闭重生成时必须 fail closed，
        # 不得把这类「看起来有引用」的答案直接交付。
        candidate = _candidate()

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            return [candidate]

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            if purpose == "regenerate":
                raise AssertionError("enable_regenerate=false must not regenerate")
            return _LLM("Scribe 持续记录事故时间线；Incident Commander 负责统一指挥 [1]。")

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="Scribe 和 Incident Commander 的职责是什么？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={
                "enable_agentic": False,
                "enable_graphrag": False,
                "enable_verifier": False,
                "enable_regenerate": False,
                "enable_query_rewrite": False,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
                "rerank_provider": "none",
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))
        verifications = [event for event in events if isinstance(event, RagVerification)]

        self.assertEqual("missing_or_invalid_citation", verifications[0].reason)
        self.assertNotIn(
            "regenerating",
            [event.stage for event in events if isinstance(event, RagProgress)],
        )
        self.assertEqual(FALLBACK_NOT_GROUNDED, completed.answer)
        self.assertEqual("refused", completed.execution["path"])
        self.assertEqual(0, completed.execution["corrections"])

    async def test_trailing_citation_only_answer_recovers_with_one_regeneration(self) -> None:
        # 同一首轮答案在 enable_regenerate=true 时，应由单次重生成补齐逐子句引用，
        # 交付路径为 corrected，且交付答案的每个断言都带合法引用编号——
        # 这是严格评测能算出 citation_accuracy 的前提。
        candidate = _candidate()
        purposes: list[str] = []

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            return [candidate]

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            purposes.append(purpose)
            content = {
                "chat": "Scribe 持续记录事故时间线；Incident Commander 负责统一指挥 [1]。",
                "regenerate": "Scribe 持续记录事故时间线 [1]。Incident Commander 负责统一指挥 [1]。",
            }[purpose]
            return _LLM(content)

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="Scribe 和 Incident Commander 的职责是什么？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={
                "enable_agentic": False,
                "enable_graphrag": False,
                "enable_verifier": False,
                "enable_regenerate": True,
                "enable_query_rewrite": False,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
                "rerank_provider": "none",
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))
        corrections = [event for event in events if isinstance(event, RagCorrectionStart)]
        stages = [event.stage for event in events if isinstance(event, RagProgress)]

        self.assertEqual(["chat", "regenerate"], purposes)
        self.assertEqual("missing_or_invalid_citation", corrections[0].reason)
        self.assertIn("regenerating", stages)
        self.assertTrue(completed.verification.supported)
        self.assertEqual("corrected", completed.execution["path"])
        self.assertEqual(1, completed.execution["corrections"])
        self.assertNotEqual(FALLBACK_NO_CONTEXT, completed.answer)
        self.assertEqual(
            [{"tool": "regenerate", "args": {"round": 1}, "result": {"status": "supported"}, "status": "ok"}],
            [call for call in completed.tool_calls if call.get("tool") == "regenerate"],
        )
        delivered_claims = split_cited_claims(completed.answer)
        self.assertTrue(delivered_claims)
        for claim in delivered_claims:
            self.assertTrue(claim.citation_indexes, claim.text)
            for index in claim.citation_indexes:
                self.assertTrue(1 <= index <= len(completed.candidates))

    async def test_history_reference_uses_one_combined_plan_and_four_calls(self) -> None:
        candidate = _candidate()
        observed_queries: list[list[str]] = []

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            observed_queries.append(queries)
            await MeteredEmbedding(_Embedding(), estimated_cost=0.01).embed(queries)
            return [candidate]

        async def verify(answer, candidates, **kwargs):
            await MeteredLLM(_LLM("{}"), purpose="verifier").generate([])
            return VerificationResult(
                answer=answer,
                supported=True,
                status="supported",
                confidence=0.85,
                citations=[candidate],
                reason="llm_claims_supported:1/1",
                claims_total=1,
                claims_supported=1,
                coverage="complete",
                verification_mode="llm_batch",
            )

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            content = (
                '{"standalone_question":"Scribe 的主要职责是什么",'
                '"queries":["Scribe 主要职责"]}'
                if purpose == "router"
                else "Scribe 负责持续记录事故时间线 [1]。"
            )
            return MeteredLLM(_LLM(content), purpose=purpose)

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="它的主要职责呢？",
            kb_ids=[uuid.uuid4()],
            history=[
                {"role": "user", "content": "谁是 Scribe？"},
                {"role": "assistant", "content": "Scribe 是记录角色 [1]。"},
            ],
            memories=[],
            runtime_settings={
                "enable_agentic": True,
                "enable_graphrag": False,
                "enable_verifier": True,
                "enable_regenerate": True,
                "enable_query_rewrite": True,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
                "rerank_provider": "none",
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))

        self.assertEqual([["Scribe 主要职责"]], observed_queries)
        self.assertEqual("history_planned", completed.execution["path"])
        self.assertEqual(4, completed.execution["model_calls"])
        self.assertEqual(1, completed.execution["calls_by_purpose"]["router"])

    async def test_named_memory_context_plans_a_question_without_history(self) -> None:
        candidate = _candidate()
        observed_queries: list[list[str]] = []
        observed_router_messages: list[dict] = []

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            observed_queries.append(queries)
            return [candidate]

        async def verify(answer, candidates, **kwargs):
            return VerificationResult(
                answer=answer,
                supported=True,
                status="supported",
                confidence=0.9,
                citations=[candidate],
                reason="supported",
                claims_total=1,
                claims_supported=1,
                coverage="complete",
                verification_mode="deterministic",
            )

        class RouterLLM:
            async def generate(self, messages, **kwargs):
                observed_router_messages.extend(messages)
                return LLMResult(
                    content=(
                        '{"standalone_question":"VPN 接入治理的响应时间是什么",'
                        '"queries":["VPN 接入治理 响应时间"]}'
                    ),
                    token_in=10,
                    token_out=5,
                    cost=0.01,
                )

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            provider = (
                RouterLLM()
                if purpose == "router"
                else _LLM("响应时间为 30 分钟 [1]。")
            )
            return MeteredLLM(provider, purpose=purpose)

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
                verify_with_llm=verify,
            )
        )
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question="VPN 接入治理项目的响应时间是什么？",
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[
                {
                    "key": "project_context",
                    "value": "VPN 接入治理",
                    "scope": "workspace_shared",
                    "memory_type": "project_fact",
                    "confidence": 0.9,
                    "source": "chat",
                }
            ],
            runtime_settings={
                "enable_query_rewrite": True,
                "enable_graphrag": False,
                "enable_verifier": True,
                "enable_regenerate": False,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))
        router_prompt = "\n".join(message["content"] for message in observed_router_messages)

        self.assertEqual([["VPN 接入治理 响应时间"]], observed_queries)
        self.assertEqual("memory_planned", completed.execution["path"])
        self.assertIn("<memory_context>", router_prompt)
        self.assertIn("VPN 接入治理", router_prompt)

    async def test_unresolved_singleton_memory_does_not_rewrite_question_without_history(self) -> None:
        observed_queries: list[list[str]] = []

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            observed_queries.append(queries)
            return []

        def unexpected_llm_factory(runtime, **kwargs):
            raise AssertionError("an unresolved singleton memory must not trigger entity planning")

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=unexpected_llm_factory,
            )
        )
        question = "这个项目的响应时间是什么？"
        request = RagExecutionRequest(
            db=SimpleNamespace(), question=question, kb_ids=[uuid.uuid4()], history=[],
            memories=[{
                "key": "project_context", "value": "VPN 接入治理",
                "scope": "workspace_shared", "memory_type": "project_fact",
                "confidence": 0.9, "source": "chat",
            }],
            runtime_settings={
                "enable_query_rewrite": True, "enable_graphrag": False,
                "enable_verifier": True, "enable_regenerate": False,
                "max_generation_context_chunks": 6, "max_prompt_tokens": 6000,
            },
        )

        events = [event async for event in engine.stream(request)]
        completed = next(event for event in events if isinstance(event, RagCompleted))

        self.assertEqual([], observed_queries)
        self.assertIn("项目名称", completed.answer)
        self.assertEqual("clarify", completed.route)
        self.assertEqual([], completed.candidates)
        self.assertEqual([], completed.verification.citations)
        self.assertNotIn("VPN 接入治理", completed.answer)
        self.assertEqual("clarification", completed.execution["path"])
        self.assertEqual(0, completed.execution["model_calls"])

    async def test_current_new_entity_reaches_retrieval_without_old_memory_injection(self) -> None:
        for question in ("这个项目：Boreal；请查询状态", "这个项目 Boreal 的状态是什么？"):
            observed = []
            async def retrieve_many(db, queries, kb_ids, **kwargs):
                observed.extend(queries)
                return []
            def unexpected_model(*args, **kwargs):
                raise AssertionError("empty explicit-target retrieval must not call a model")
            engine = RagExecutionEngine(dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many, llm_factory=unexpected_model,
            ))
            request = RagExecutionRequest(
                db=SimpleNamespace(), question=question, kb_ids=[uuid.uuid4()], history=[],
                memories=[{"key":"project_context", "value":"Atlas", "scope":"workspace_shared",
                           "memory_type":"project_fact", "confidence":.9, "source":"chat"}],
                runtime_settings={"enable_query_rewrite":True},
            )
            events = [event async for event in engine.stream(request)]
            completed = next(event for event in events if isinstance(event, RagCompleted))
            self.assertEqual([question], observed)
            self.assertNotIn("Atlas", " ".join(observed))
            self.assertNotEqual("clarify", completed.route)
            self.assertEqual(0, completed.execution["model_calls"])

    async def test_memory_planner_failure_falls_back_to_original_question(self) -> None:
        candidate = _candidate()
        observed_queries: list[list[str]] = []

        async def retrieve_many(db, queries, kb_ids, **kwargs):
            observed_queries.append(queries)
            return [candidate]

        async def verify(answer, candidates, **kwargs):
            return VerificationResult(
                answer=answer,
                supported=True,
                status="supported",
                confidence=0.9,
                citations=[candidate],
                reason="supported",
                claims_total=1,
                claims_supported=1,
                coverage="complete",
                verification_mode="deterministic",
            )

        def llm_factory(runtime, **kwargs):
            purpose = kwargs.get("purpose", "chat")
            provider = (
                _FailingLLM()
                if purpose == "router"
                else _LLM("响应时间见制度 [1]。")
            )
            return MeteredLLM(provider, purpose=purpose)

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                retrieve_many=retrieve_many,
                graph_search=lambda *args, **kwargs: _empty_candidates(),
                llm_factory=llm_factory,
                verify_with_llm=verify,
            )
        )
        question = "VPN 接入治理项目的响应时间是什么？"
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question=question,
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[
                {
                    "key": "project_context",
                    "value": "VPN 接入治理",
                    "scope": "workspace_shared",
                    "memory_type": "project_fact",
                    "confidence": 0.9,
                    "source": "chat",
                }
            ],
            runtime_settings={
                "enable_query_rewrite": True,
                "enable_graphrag": False,
                "enable_verifier": True,
                "enable_regenerate": False,
                "max_generation_context_chunks": 6,
                "max_prompt_tokens": 6000,
            },
        )

        events = [event async for event in engine.stream(request)]

        self.assertTrue(any(isinstance(event, RagCompleted) for event in events))
        self.assertEqual([[question]], observed_queries)
        completed = next(event for event in events if isinstance(event, RagCompleted))
        self.assertEqual(1, completed.execution["calls_by_purpose"]["router"])

    async def test_memory_planner_budget_failure_falls_back_to_original_question(self) -> None:
        exhausted = ModelBudgetExceededError(
            budget_date=date(2026, 7, 18),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.01"),
        )

        class ExhaustedRouter:
            async def generate(self, messages, **kwargs):
                raise exhausted

        engine = RagExecutionEngine(
            dependencies=RagExecutionDependencies(
                llm_factory=lambda runtime, **kwargs: ExhaustedRouter(),
            )
        )
        question = "这个项目的响应时间是什么？"
        request = RagExecutionRequest(
            db=SimpleNamespace(),
            question=question,
            kb_ids=[uuid.uuid4()],
            history=[],
            memories=[],
            runtime_settings={},
        )

        planned = await engine._plan(
            request,
            question,
            memory_context=[{"key": "project_context", "value": "VPN 接入治理"}],
        )

        self.assertEqual((question, [question], "simple"), planned)


async def _empty_candidates():
    return []


if __name__ == "__main__":
    unittest.main()

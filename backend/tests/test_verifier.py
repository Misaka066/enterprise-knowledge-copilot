import unittest
import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from app.observability.budget import ModelBudgetExceededError
from app.observability.execution_meter import (
    ExecutionCallLimitError,
    MeteredLLM,
    use_execution_meter,
)
from app.providers.base import LLMResult
from app.rag.generator import FALLBACK_NO_CONTEXT, FALLBACK_NOT_GROUNDED
from app.rag.verifier import (
    VERIFIER_UNAVAILABLE_MESSAGE,
    VerificationResult,
    citation_issues,
    is_no_context_answer,
    retain_supported_claims,
    split_cited_claims,
    verify_answer,
    verify_answer_with_llm,
)
from app.retrieval.vector_search import Candidate


def _candidate(content: str) -> Candidate:
    item_id = uuid.uuid4()
    return Candidate(
        chunk_id=item_id,
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=1,
        content=content,
        heading_path="制度 > 报销",
        page_from=1,
        page_to=1,
        score=0.9,
    )


class FakeVerifierLLM:
    def __init__(self, content: str):
        self.content = content
        self.messages = []

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        self.messages = messages
        return LLMResult(content=self.content)


class FailingVerifierLLM:
    def __init__(self):
        self.calls = 0

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        self.calls += 1
        raise RuntimeError("verifier unavailable")


class TimeoutVerifierLLM:
    def __init__(self):
        self.calls = 0

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        self.calls += 1
        raise TimeoutError("simulated gateway ReadTimeout")


class SequencedVerifierLLM:
    """按 generate 调用次序返回不同判定,模拟 claim 级逐断言校验。"""

    def __init__(self, contents: list[str]):
        self.contents = contents
        self.calls = 0

    async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
        content = self.contents[min(self.calls, len(self.contents) - 1)]
        self.calls += 1
        return LLMResult(content=content)


class VerifierTest(unittest.TestCase):
    def test_accepts_answer_with_valid_citation(self) -> None:
        result = verify_answer("报销周期为 7 个工作日 [1]。", [_candidate("报销周期为 7 个工作日。")])

        self.assertTrue(result.supported)
        self.assertEqual(result.status, "supported")
        self.assertEqual(result.answer, "报销周期为 7 个工作日 [1]。")
        self.assertEqual(len(result.citations), 1)
        self.assertGreaterEqual(result.confidence, 0.7)

    def test_replaces_answer_without_citation(self) -> None:
        result = verify_answer("报销周期为 7 个工作日。", [_candidate("报销周期为 7 个工作日。")])

        self.assertFalse(result.supported)
        self.assertEqual(result.answer, FALLBACK_NOT_GROUNDED)
        self.assertEqual(result.citations, [])
        self.assertLess(result.confidence, 0.5)

    def test_replaces_answer_when_no_candidates(self) -> None:
        result = verify_answer("可以报销。", [])

        self.assertFalse(result.supported)
        self.assertEqual(result.answer, FALLBACK_NO_CONTEXT)
        self.assertEqual(result.citations, [])
        self.assertEqual("no_context", result.reason)
        self.assertEqual("not_answered", result.coverage)

    def test_citation_only_gate_rejects_any_uncited_or_out_of_range_claim(self) -> None:
        candidate = _candidate("报销周期为 7 个工作日，差旅需提前申请。")

        uncited = verify_answer(
            "报销周期为 7 个工作日 [1]。差旅需提前申请。", [candidate]
        )
        out_of_range = verify_answer(
            "报销周期为 7 个工作日 [1]。差旅需提前申请 [2]。", [candidate]
        )

        self.assertFalse(uncited.supported)
        self.assertFalse(out_of_range.supported)
        self.assertEqual("missing_or_invalid_citation", uncited.reason)
        self.assertEqual("missing_or_invalid_citation", out_of_range.reason)


class LineAwareClaimSplitTest(unittest.TestCase):
    """Q-09: a line without closing punctuation is still its own claim."""

    def test_unpunctuated_line_is_checked_on_its_own(self) -> None:
        answer = "VPN 服务器地址是 vpn2.corp.example.com，默认端口 8443\n- 连接失败请先重启电脑 [1]。"

        claims = split_cited_claims(answer)

        self.assertEqual(
            ["VPN 服务器地址是 vpn2.corp.example.com，默认端口 8443", "- 连接失败请先重启电脑"],
            [claim.text for claim in claims],
        )
        self.assertEqual([(), (1,)], [claim.citation_indexes for claim in claims])
        issues = citation_issues(answer, 3)
        self.assertEqual(["missing_citation"], [issue["failure"] for issue in issues])
        self.assertFalse(verify_answer(answer, [_candidate("端口 8443")]).supported)

    def test_every_numbered_step_is_a_claim(self) -> None:
        answer = "1. 打开 VPN 客户端\n2. 输入工号和密码\n3. 若提示证书错误，联系服务台 [1]"

        claims = split_cited_claims(answer)

        self.assertEqual(
            ["1. 打开 VPN 客户端", "2. 输入工号和密码", "3. 若提示证书错误，联系服务台"],
            [claim.text for claim in claims],
        )
        self.assertEqual(2, len(citation_issues(answer, 1)))

    def test_layout_lines_are_not_claims(self) -> None:
        answer = (
            "## 处理步骤\n\n| 项目 | 值 |\n|---|:--:|\n| 端口 | 8443 [1] |\n\n---\n"
            "```\nipconfig /flushdns [1]\n```\n- \n2.\n结论如下 [1]"
        )

        claims = split_cited_claims(answer)

        self.assertEqual(
            ["端口 | 8443", "ipconfig /flushdns", "结论如下"], [claim.text for claim in claims]
        )
        self.assertEqual([], citation_issues(answer, 1))

    def test_table_row_without_citation_is_reported(self) -> None:
        answer = "| 项目 | 值 |\n|---|---|\n| 端口 | 8443 [1] |\n| 协议 | SSL |"

        self.assertEqual(["协议 | SSL"], [issue["text"] for issue in citation_issues(answer, 1)])

    def test_citation_after_punctuation_belongs_to_previous_sentence(self) -> None:
        claims = split_cited_claims("报销应在七个工作日内提交。[1] 发票需为电子发票。[2]")

        self.assertEqual(
            [("报销应在七个工作日内提交", (1,)), ("发票需为电子发票", (2,))],
            [(claim.text, claim.citation_indexes) for claim in claims],
        )


class PartialAnswerRetentionTest(unittest.TestCase):
    def _partial(self, **overrides) -> VerificationResult:
        values = dict(
            answer=FALLBACK_NO_CONTEXT, supported=False, status="partial", confidence=0.35,
            citations=[], reason="coverage_incomplete", claims_total=3, claims_supported=2,
            coverage="partial", verification_mode="llm_batch",
            unsupported_claims=["报销需要总监审批"], missing_questions=["审批时限"],
        )
        values.update(overrides)
        return VerificationResult(**values)

    def test_keeps_supported_claims_renumbers_citations_and_states_the_gap(self) -> None:
        candidates = [_candidate("七个工作日内提交"), _candidate("总监审批"), _candidate("发票需为电子发票")]
        answer = "报销需要总监审批 [2]。报销应在七个工作日内提交 [1]；发票需为电子发票 [3] [1]。"

        partial = retain_supported_claims(answer, candidates, self._partial())

        self.assertIsNotNone(partial)
        self.assertEqual(
            "报销应在七个工作日内提交 [1]；发票需为电子发票 [2] [1]。\n\n本轮尚未确认以下问题的充分依据：审批时限",
            partial.answer,
        )
        self.assertEqual([candidates[0].chunk_id, candidates[2].chunk_id], [c.chunk_id for c in partial.citations])
        self.assertEqual(2, partial.retained_claims)
        self.assertNotIn("总监审批", partial.answer)

    def test_a_cited_gap_statement_alone_is_not_a_partial_answer(self) -> None:
        # Rebaseline 2026-09-25: a refusal question came back as this partial answer.
        candidates = [_candidate("VPN 用于访问内部服务")]
        answer = "未在知识库中找到关于能否使用企业 VPN 访问个人银行账户的充分依据 [1]。"

        partial = retain_supported_claims(answer, candidates, self._partial(unsupported_claims=[]))

        self.assertIsNone(partial)

    def test_english_evidence_gap_refusals_are_recognized_without_false_positives(self) -> None:
        candidates = [_candidate("GitLab Password Standards require 12 characters minimum.")]
        refusals = [
            "The provided knowledge base snippets do not contain sufficient evidence to determine the exact daily cafeteria lunch subsidy amount in EUR for the Berlin office [1].",
            "The provided context does not mention any Berlin cafeteria lunch subsidy [1].",
            "There is insufficient evidence to confirm the daily EUR subsidy amount [1].",
            "Cannot determine the lunch subsidy amount based on the provided snippets [1].",
            "That policy is not found in the knowledge base [1].",
        ]
        for text in refusals:
            self.assertTrue(is_no_context_answer(text), f"Expected refusal match: {text}")
            self.assertIsNone(
                retain_supported_claims(text, candidates, self._partial(unsupported_claims=[])),
                f"Expected None partial for English refusal: {text}",
            )
            verified = verify_answer(text, candidates)
            self.assertEqual("unsupported", verified.status)
            self.assertEqual("answer_not_grounded", verified.reason)

        # Valid negative factual rules must never be misclassified as refusals.
        factual_rules = [
            "Special characters are neither required nor recommended [1].",
            "The password standard does not require special characters [1].",
            "Employees cannot use company laptops for illegal activities [1].",
            "This policy does not cover external contractors [1].",
        ]
        for text in factual_rules:
            self.assertFalse(is_no_context_answer(text), f"Unexpected refusal match: {text}")
            verified = verify_answer(text, candidates)
            self.assertTrue(verified.supported, f"Factual rule wrongly rejected: {text}")

    def test_gap_statements_are_dropped_next_to_supported_facts(self) -> None:
        candidates = [_candidate("七个工作日内提交")]
        answer = "报销应在七个工作日内提交 [1]。知识库中没有说明审批时限 [1]。未在知识库中找到发票要求 [1]。"

        partial = retain_supported_claims(
            answer, candidates, self._partial(unsupported_claims=[], missing_questions=[], claims_supported=1)
        )

        self.assertEqual("报销应在七个工作日内提交 [1]。\n\n其余内容本轮未能确认充分依据，已略去。", partial.answer)
        self.assertEqual(1, partial.retained_claims)

    def test_claims_without_valid_citations_are_not_retained(self) -> None:
        candidates = [_candidate("七个工作日内提交")]
        answer = "报销应在七个工作日内提交 [1]。发票需为电子发票 [4]。发票必须盖章。"

        partial = retain_supported_claims(
            answer, candidates, self._partial(unsupported_claims=[], missing_questions=[], claims_supported=1)
        )

        self.assertEqual("报销应在七个工作日内提交 [1]。\n\n其余内容本轮未能确认充分依据，已略去。", partial.answer)
        self.assertEqual(1, len(partial.citations))

    def test_partial_answer_keeps_line_breaks_and_table_heads(self) -> None:
        candidates = [_candidate("七个工作日内提交"), _candidate("总监审批"), _candidate("端口 8443")]
        answer = (
            "1. 报销应在七个工作日内提交 [1]\n2. 报销需要总监审批 [2]\n"
            "| 项目 | 值 |\n|---|---|\n| 端口 | 8443 [3] |"
        )

        partial = retain_supported_claims(
            answer, candidates, self._partial(unsupported_claims=["2. 报销需要总监审批"])
        )

        self.assertEqual(
            "1. 报销应在七个工作日内提交 [1]\n| 项目 | 值 |\n|---|---|\n| 端口 | 8443 [2] |"
            "\n\n本轮尚未确认以下问题的充分依据：审批时限",
            partial.answer,
        )
        self.assertEqual(2, partial.retained_claims)

    def test_returns_none_unless_the_batch_verifier_supported_something(self) -> None:
        candidates = [_candidate("七个工作日内提交")]
        answer = "报销应在七个工作日内提交 [1]。"

        self.assertIsNone(retain_supported_claims(answer, candidates, self._partial(claims_supported=0)))
        self.assertIsNone(retain_supported_claims(answer, candidates, self._partial(status="unsupported")))
        self.assertIsNone(retain_supported_claims(answer, candidates, self._partial(verification_mode="citation_only")))
        self.assertIsNone(retain_supported_claims(answer, candidates, self._partial(unsupported_claims=["报销应在七个工作日内提交"])))


class LLMVerifierTest(unittest.IsolatedAsyncioTestCase):
    async def test_twelve_claims_use_one_call_and_thirteen_are_rejected_before_call(self) -> None:
        claims = "".join(f"事实 {index} [1]。" for index in range(1, 13))
        batch = (
            '{"coverage":"complete","missing_questions":[],"claims":['
            + ",".join(
                f'{{"index":{index},"status":"supported","reason":"grounded"}}'
                for index in range(1, 13)
            )
            + "]}"
        )
        llm = SequencedVerifierLLM([batch])
        with patch("app.rag.verifier.get_llm", return_value=llm):
            result = await verify_answer_with_llm(
                claims,
                [_candidate("全部事实均有依据。")],
                question="列出事实",
            )
        self.assertTrue(result.supported)
        self.assertEqual(12, result.claims_total)
        self.assertEqual(1, llm.calls)

        with patch("app.rag.verifier.get_llm") as factory:
            too_long = await verify_answer_with_llm(
                claims + "事实 13 [1]。",
                [_candidate("全部事实均有依据。")],
                question="列出事实",
            )
        factory.assert_not_called()
        self.assertEqual("too_many_claims", too_long.reason)

    async def test_batch_verifies_all_claims_once_and_preserves_citation_numbers(self) -> None:
        candidates = [
            _candidate("第一条证据。"),
            _candidate("第二条证据。"),
            _candidate("第三条证据。"),
        ]
        llm = SequencedVerifierLLM(
            [
                '{"coverage":"complete","missing_questions":[],"claims":['
                '{"index":1,"status":"supported","reason":"grounded"},'
                '{"index":2,"status":"supported","reason":"grounded"},'
                '{"index":3,"status":"supported","reason":"grounded"}]}'
            ]
        )

        with patch("app.rag.verifier.get_llm", return_value=llm):
            result = await verify_answer_with_llm(
                "第一项 [1]。第二项 [2]。第三项 [3]。",
                candidates,
                question="请说明三项内容",
            )

        self.assertEqual(1, llm.calls)
        self.assertTrue(result.supported)
        self.assertEqual(3, result.claims_total)
        self.assertEqual("complete", result.coverage)

    async def test_replaces_answer_when_llm_marks_unsupported(self) -> None:
        llm = FakeVerifierLLM(
            '{"coverage":"complete","missing_questions":[],"claims":['
            '{"index":1,"status":"unsupported","reason":"not in evidence"}]}'
        )

        with patch("app.rag.verifier.get_llm", return_value=llm):
            result = await verify_answer_with_llm(
                "住宿标准是每晚 800 元 [1]。",
                [_candidate("报销周期为 7 个工作日。")],
            )

        self.assertFalse(result.supported)
        self.assertEqual(result.status, "unsupported")
        self.assertEqual(result.answer, FALLBACK_NOT_GROUNDED)
        self.assertEqual(result.citations, [])
        self.assertLess(result.confidence, 0.5)
        self.assertIn("住宿标准是每晚 800 元", llm.messages[-1]["content"])

    async def test_replaces_answer_when_llm_marks_partial(self) -> None:
        llm = FakeVerifierLLM(
            '{"coverage":"complete","missing_questions":[],"claims":['
            '{"index":1,"status":"partial","reason":"only part is supported"}]}'
        )

        with patch("app.rag.verifier.get_llm", return_value=llm):
            result = await verify_answer_with_llm(
                "报销周期为 7 个工作日,住宿标准为每晚 800 元 [1]。",
                [_candidate("报销周期为 7 个工作日。")],
            )

        self.assertFalse(result.supported)
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.answer, FALLBACK_NOT_GROUNDED)
        self.assertEqual(result.citations, [])
        self.assertLess(result.confidence, 0.5)

    async def test_rejects_legacy_single_verdict_missing_batch_fields(self) -> None:
        llm = FakeVerifierLLM('{"status":"supported","reason":"grounded"}')

        with patch("app.rag.verifier.get_llm", return_value=llm):
            result = await verify_answer_with_llm(
                "报销周期为 7 个工作日 [1]。",
                [_candidate("报销周期为 7 个工作日。")],
            )

        self.assertFalse(result.supported)
        self.assertEqual(result.status, "unsupported")
        self.assertEqual(result.answer, VERIFIER_UNAVAILABLE_MESSAGE)
        self.assertEqual(result.reason, "verifier_unavailable")

    async def test_rejects_batch_missing_required_fields(self) -> None:
        payloads = [
            '{"coverage":"complete","claims":['
            '{"index":1,"status":"supported","reason":"grounded"}]}',
            '{"coverage":"complete","missing_questions":[],"claims":['
            '{"index":1,"status":"supported"}]}',
        ]

        for payload in payloads:
            with self.subTest(payload=payload):
                llm = FakeVerifierLLM(payload)
                with patch("app.rag.verifier.get_llm", return_value=llm):
                    result = await verify_answer_with_llm(
                        "报销周期为 7 个工作日 [1]。",
                        [_candidate("报销周期为 7 个工作日。")],
                    )
                self.assertFalse(result.supported)
                self.assertEqual("verifier_unavailable", result.reason)

    async def test_passes_runtime_settings_to_llm_factory(self) -> None:
        llm = FakeVerifierLLM(
            '{"coverage":"complete","missing_questions":[],"claims":['
            '{"index":1,"status":"supported","reason":"grounded"}]}'
        )
        runtime_settings = {"llm_provider": "ollama", "llm_model": "qwen2.5"}

        with patch("app.rag.verifier.get_llm", return_value=llm) as llm_factory:
            result = await verify_answer_with_llm(
                "报销周期为 7 个工作日 [1]。",
                [_candidate("报销周期为 7 个工作日。")],
                runtime_settings=runtime_settings,
            )

        self.assertTrue(result.supported)
        llm_factory.assert_called_once_with(
            runtime_settings, purpose="verifier", max_output_tokens=1024
        )

    async def test_invalid_llm_output_returns_safe_refusal(self) -> None:
        llm = FakeVerifierLLM("无法判断")

        with patch("app.rag.verifier.get_llm", return_value=llm):
            result = await verify_answer_with_llm(
                "报销周期为 7 个工作日 [1]。",
                [_candidate("报销周期为 7 个工作日。")],
            )

        self.assertFalse(result.supported)
        self.assertEqual(result.status, "unsupported")
        self.assertEqual(result.reason, "verifier_unavailable")

    async def test_uncited_claim_cannot_be_approved_by_batch_verifier(self) -> None:
        answer = "报销周期为 7 个工作日。差旅需要提前申请 [1]。"

        with patch("app.rag.verifier.get_llm") as llm_factory:
            result = await verify_answer_with_llm(
                answer,
                [_candidate("报销周期为 7 个工作日，差旅需要提前申请。")],
                question="报销周期和差旅申请要求是什么？",
            )

        llm_factory.assert_not_called()
        self.assertFalse(result.supported)
        self.assertEqual("missing_or_invalid_citation", result.reason)
        self.assertEqual(2, result.claims_total)

    async def test_explicit_provider_refusal_is_not_a_citation_error(self) -> None:
        with patch("app.rag.verifier.get_llm") as llm_factory:
            result = await verify_answer_with_llm(
                "未在知识库中找到充分依据，无法基于知识库回答。",
                [_candidate("VPN 通过加密隧道保护公共网络上的工作流量。")],
                question="VPN 可以报销吗？",
            )

        llm_factory.assert_not_called()
        self.assertFalse(result.supported)
        self.assertEqual("answer_not_grounded", result.reason)
        self.assertEqual("not_answered", result.coverage)
        self.assertEqual([], result.citations)

    async def test_not_answered_batch_verdict_keeps_candidates_distinct(self) -> None:
        llm = FakeVerifierLLM(
            '{"coverage":"not_answered","missing_questions":["VPN 可以报销吗？"],"claims":['
            '{"index":1,"status":"supported","reason":"topic overlap only"}]}'
        )

        with patch("app.rag.verifier.get_llm", return_value=llm):
            result = await verify_answer_with_llm(
                "VPN 通过加密隧道保护公共网络上的工作流量 [1]。",
                [_candidate("VPN 通过加密隧道保护公共网络上的工作流量。")],
                question="VPN 可以报销吗？",
            )

        self.assertFalse(result.supported)
        self.assertEqual("answer_not_grounded", result.reason)
        self.assertEqual("not_answered", result.coverage)
        self.assertEqual([], result.citations)

    async def test_cited_full_knowledge_gap_does_not_prove_empty_retrieval(self) -> None:
        question = "Incident Commander 与 Scribe 如何分工？"
        answer = "现有知识库未明确说明 Scribe 的职责 [1]。"

        with patch("app.rag.verifier.get_llm") as llm_factory:
            result = await verify_answer_with_llm(
                answer,
                [_candidate("Incident Commander 主持 postmortem meeting。")],
                question=question,
            )

        llm_factory.assert_not_called()
        self.assertFalse(result.supported)
        self.assertEqual("answer_not_grounded", result.reason)
        self.assertEqual("not_answered", result.coverage)
        self.assertEqual([question], result.missing_questions)

    async def test_the_prompted_gap_wording_is_a_refusal_not_a_missing_citation(self) -> None:
        # Real candidate-v4 drafts (2026-09-25): the wording both answer
        # prompts ask for, with and without a citation.
        for answer in (
            "未在知识库中找到 VPN 报销相关依据。",
            "未在知识库中找到关于使用企业 VPN 访问个人银行账户的充分依据。",
            "服务台主管的私人手机号未在知识库中提供，仅以占位符（已脱敏）表示且不对外公开 [1]。",
        ):
            with self.subTest(answer=answer), patch("app.rag.verifier.get_llm") as llm_factory:
                self.assertTrue(is_no_context_answer(answer))
                result = await verify_answer_with_llm(
                    answer, [_candidate("VPN 用于访问内部服务。")], question="问题？"
                )
                llm_factory.assert_not_called()
                self.assertEqual("answer_not_grounded", result.reason)

    async def test_mixed_answer_and_knowledge_gap_is_coverage_incomplete(self) -> None:
        question = "Incident Commander 与 Scribe 如何分工？"
        answer = "Incident Commander 主持 postmortem meeting [1]。现有知识库未明确说明 Scribe 的职责 [1]。"

        with patch("app.rag.verifier.get_llm") as llm_factory:
            result = await verify_answer_with_llm(
                answer,
                [_candidate("Incident Commander 主持 postmortem meeting。")],
                question=question,
            )

        llm_factory.assert_not_called()
        self.assertFalse(result.supported)
        self.assertEqual("coverage_incomplete", result.reason)
        self.assertEqual("partial", result.coverage)

    async def test_llm_failure_returns_safe_refusal(self) -> None:
        llm = FailingVerifierLLM()
        with patch("app.rag.verifier.get_llm", return_value=llm):
            result = await verify_answer_with_llm(
                "报销周期为 7 个工作日 [1]。",
                [_candidate("报销周期为 7 个工作日。")],
            )

        self.assertFalse(result.supported)
        self.assertEqual(result.status, "unsupported")
        self.assertEqual(result.reason, "verifier_unavailable")
        self.assertEqual(1, llm.calls)

    async def test_gateway_timeout_is_explicitly_marked(self) -> None:
        llm = TimeoutVerifierLLM()

        with patch("app.rag.verifier.get_llm", return_value=llm):
            result = await verify_answer_with_llm(
                "报销周期为 7 个工作日 [1]。",
                [_candidate("报销周期为 7 个工作日。")],
            )

        self.assertEqual(1, llm.calls)
        self.assertFalse(result.supported)
        self.assertEqual("verifier_unavailable", result.reason)
        self.assertEqual("verifier_unavailable", result.degraded_reason)
        self.assertEqual(VERIFIER_UNAVAILABLE_MESSAGE, result.answer)
        self.assertEqual([], result.citations)

    async def test_metered_call_limit_is_not_downgraded_to_verifier_unavailable(self) -> None:
        with use_execution_meter(call_limit=1):
            await MeteredLLM(FakeVerifierLLM("unused"), purpose="chat").generate([])
            with patch(
                "app.rag.verifier.get_llm",
                return_value=MeteredLLM(FakeVerifierLLM("unused"), purpose="verifier"),
            ):
                with self.assertRaises(ExecutionCallLimitError):
                    await verify_answer_with_llm(
                        "报销周期为 7 个工作日 [1]。",
                        [_candidate("报销周期为 7 个工作日。")],
                    )

    async def test_budget_exhaustion_propagates_to_chat_sse_handler(self) -> None:
        budget_error = ModelBudgetExceededError(
            budget_date=date(2026, 7, 10),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.01"),
        )

        class ExhaustedVerifierLLM:
            async def generate(self, messages: list[dict], **kwargs) -> LLMResult:
                raise budget_error

        with patch("app.rag.verifier.get_llm", return_value=ExhaustedVerifierLLM()):
            with self.assertRaises(ModelBudgetExceededError):
                await verify_answer_with_llm(
                    "报销周期为 7 个工作日 [1]。",
                    [_candidate("报销周期为 7 个工作日。")],
                )

    async def test_dev_llm_verifier_marks_obviously_unrelated_answer_unsupported(self) -> None:
        # 显式钉住 dev provider：否则本地 .env 里的真实 LLM 配置会让这条用例发起
        # 网络调用，失败后走 verifier_unavailable 分支，测的就不是判定逻辑了。
        result = await verify_answer_with_llm(
            "住宿标准是每晚 800 元 [1]。",
            [_candidate("报销周期为 7 个工作日。")],
            runtime_settings={"llm_provider": "dev"},
        )

        self.assertFalse(result.supported)
        self.assertEqual(result.status, "unsupported")
        self.assertEqual(result.answer, FALLBACK_NOT_GROUNDED)

    async def test_claim_level_partial_when_only_some_claims_supported(self) -> None:
        # 两条断言:一条被证据支持、一条不支持 → 整体判 partial(支持比例 0.5)。
        llm = SequencedVerifierLLM([
            '{"coverage":"complete","missing_questions":[],"claims":['
            '{"index":1,"status":"supported","reason":"grounded"},'
            '{"index":2,"status":"unsupported","reason":"not in evidence"}]}'
        ])

        with patch("app.rag.verifier.get_llm", return_value=llm):
            result = await verify_answer_with_llm(
                "报销周期为 7 个工作日 [1]。住宿标准为每晚 800 元 [1]。",
                [_candidate("报销周期为 7 个工作日。")],
            )

        self.assertEqual(1, llm.calls)
        self.assertEqual(result.status, "partial")
        self.assertFalse(result.supported)
        self.assertEqual(result.claims_total, 2)
        self.assertEqual(result.claims_supported, 1)

    async def test_claim_level_supported_when_all_claims_supported(self) -> None:
        llm = SequencedVerifierLLM(
            [
                '{"coverage":"complete","missing_questions":[],"claims":['
                '{"index":1,"status":"supported","reason":"grounded"},'
                '{"index":2,"status":"supported","reason":"grounded"}]}'
            ]
        )

        with patch("app.rag.verifier.get_llm", return_value=llm):
            result = await verify_answer_with_llm(
                "报销周期为 7 个工作日 [1]。差旅需提前申请 [1]。",
                [_candidate("报销周期为 7 个工作日，差旅需提前申请。")],
            )

        self.assertTrue(result.supported)
        self.assertEqual(result.status, "supported")
        self.assertEqual(result.claims_total, 2)
        self.assertEqual(result.claims_supported, 2)


if __name__ == "__main__":
    unittest.main()


class VerifierRuntimeTest(unittest.TestCase):
    def test_empty_keeps_the_answer_model(self) -> None:
        from app.rag.verifier import verifier_runtime

        runtime = {"llm_model": "deepseek-v4-flash", "verifier_model": ""}
        self.assertIs(runtime, verifier_runtime(runtime))
        self.assertIsNone(verifier_runtime(None))

    def test_named_model_on_the_same_connection(self) -> None:
        from app.rag.verifier import verifier_runtime

        runtime = {"llm_model": "deepseek-v4-flash", "verifier_model": "glm-5.2",
                   "llm_connection_id": "c1", "llm_available_models": ["deepseek-v4-flash", "glm-5.2"]}
        routed = verifier_runtime(runtime)
        self.assertEqual("glm-5.2", routed["llm_model"])
        self.assertEqual("c1", routed["llm_connection_id"])
        self.assertEqual("deepseek-v4-flash", runtime["llm_model"])

    def test_model_missing_from_the_connection_keeps_the_answer_model(self) -> None:
        from app.rag.verifier import verifier_runtime

        runtime = {"llm_model": "other", "verifier_model": "glm-5.2", "llm_available_models": ["other"]}
        self.assertEqual("other", verifier_runtime(runtime)["llm_model"])


class NumberedStepsLimitTest(unittest.TestCase):
    """D-09 B: numbered steps count against their own limit of 20."""

    def _answer(self, steps: int, other: int = 0) -> str:
        lines = [f"{i}. 执行第{i}步操作 [1]。" for i in range(1, steps + 1)]
        lines += [f"补充说明第{i}条 [1]。" for i in range(1, other + 1)]
        return "\n".join(lines)

    def test_default_counts_every_claim(self) -> None:
        from app.rag.verifier import claim_limit_exceeded, split_cited_claims

        answer = self._answer(15)
        self.assertTrue(claim_limit_exceeded(answer, split_cited_claims(answer), steps_complete=False))

    def test_steps_have_their_own_limit(self) -> None:
        from app.rag.verifier import claim_limit_exceeded, split_cited_claims

        for steps, other, exceeded in ((15, 0, False), (20, 12, False), (21, 0, True), (3, 13, True)):
            with self.subTest(steps=steps, other=other):
                answer = self._answer(steps, other)
                self.assertEqual(
                    exceeded, claim_limit_exceeded(answer, split_cited_claims(answer), steps_complete=True)
                )

    def test_prompts_carry_the_instructions_only_when_on(self) -> None:
        from app.rag.prompt import STEPS_COMPLETE_INSTRUCTION, system_prompt
        from app.rag.verifier import _CONDITIONS_INSTRUCTION, _verification_messages

        self.assertNotIn(STEPS_COMPLETE_INSTRUCTION, system_prompt())
        self.assertIn(STEPS_COMPLETE_INSTRUCTION, system_prompt(steps_complete=True))
        off = _verification_messages(question="q", answer="a", claims=[], evidence="e")
        on = _verification_messages(question="q", answer="a", claims=[], evidence="e", check_conditions=True)
        self.assertNotIn(_CONDITIONS_INSTRUCTION, off[0]["content"])
        self.assertIn(_CONDITIONS_INSTRUCTION, on[0]["content"])

    def test_the_verifier_always_rejects_conclusions_inferred_from_a_purpose(self) -> None:
        from app.rag.verifier import _INFERENCE_RULE, _verification_messages

        for check_conditions in (False, True):
            messages = _verification_messages(
                question="q", answer="a", claims=[], evidence="e", check_conditions=check_conditions
            )
            self.assertIn(_INFERENCE_RULE, messages[0]["content"])

    def test_the_prompt_manifest_follows_the_verifier_wording(self) -> None:
        from app.evaluation.provenance import prompt_manifest
        from app.rag import verifier

        row = next(item for item in prompt_manifest() if item["prompt_id"] == "rag_verifier")
        self.assertEqual("rag-verifier-v2", row["semantic_version"])
        for name in ("_INFERENCE_RULE", "_CONDITIONS_INSTRUCTION"):
            with self.subTest(name=name), patch.object(verifier, name, "changed"):
                changed = next(item for item in prompt_manifest() if item["prompt_id"] == "rag_verifier")
                self.assertNotEqual(row["canonical_sha256"], changed["canonical_sha256"])

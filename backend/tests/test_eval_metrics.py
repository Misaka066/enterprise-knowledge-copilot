"""P2-A RAGAS 式指标单测。DevLLM 打分器确定性,无需 mock LLM。

涉及 token 重叠的判定依赖 jieba 切词,无 jieba 时跳过(回退原文会让中文重叠失真)。
"""
import unittest
import uuid
from typing import Any
from unittest.mock import patch

import httpx

from app.config import settings
from app.providers.base import LLMResult
from app.rag.eval_metrics import (
    answer_relevancy,
    citation_accuracy,
    citation_coverage,
    context_precision,
    faithfulness,
    split_claims,
)
from app.rag.verifier import split_cited_claims
from app.retrieval.vector_search import Candidate

try:
    import jieba  # noqa: F401

    _HAS_JIEBA = True
except ImportError:
    _HAS_JIEBA = False

DEV = {"llm_provider": "dev"}


def _cand(content: str, cid: uuid.UUID | None = None) -> Candidate:
    return Candidate(
        chunk_id=cid or uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=0,
        content=content,
        heading_path="",
        page_from=1,
        page_to=1,
        score=0.5,
    )


class SplitClaimsTest(unittest.TestCase):
    def test_splits_sentences_and_strips_citations(self):
        claims = split_claims("员工应在7天内提交报销[1]。原始凭证必须齐全。")
        self.assertEqual(2, len(claims))
        self.assertNotIn("[1]", "".join(claims))

    def test_empty_answer_yields_no_claims(self):
        self.assertEqual([], split_claims("[1]"))

    def test_matches_the_production_verifier_splitter(self):
        answers = [
            "员工应在7天内提交报销[1]。原始凭证必须齐全。",
            "VPN 服务器地址是 vpn2.corp.example.com，默认端口 8443\n- 连接失败请先重启电脑 [1]。",
            "1. 打开 VPN 客户端\n2. 输入工号和密码\n3. 若提示证书错误，联系服务台 [1]",
            "## 标题\n| 项目 | 值 |\n|---|---|\n| 端口 | 8443 [1] |\n结论。[2] 其余见附件；详见制度 [1]",
        ]
        for answer in answers:
            with self.subTest(answer=answer):
                self.assertEqual(
                    [claim.text for claim in split_cited_claims(answer)], split_claims(answer)
                )

    def test_citation_coverage_counts_unpunctuated_lines(self):
        self.assertEqual(0.5, citation_coverage("第一行没有引用\n第二行有引用 [1]", 1))


class MetricsTest(unittest.IsolatedAsyncioTestCase):
    def test_citation_coverage_counts_only_valid_indices(self):
        self.assertEqual(0.5, citation_coverage("第一条事实[1]。第二条事实[9]。", 2))
        self.assertIsNone(citation_coverage("[1]", 1))

    @unittest.skipUnless(_HAS_JIEBA, "jieba 未安装")
    async def test_faithfulness_high_when_claims_grounded(self):
        context = "员工应在行程结束后7天内提交报销申请。原始凭证必须齐全。"
        answer = "员工应在行程结束后7天内提交报销申请[1]。"
        score = await faithfulness(answer, context, DEV)
        self.assertIsNotNone(score)
        self.assertGreaterEqual(score, 0.5)

    async def test_faithfulness_none_when_no_claims(self):
        self.assertIsNone(await faithfulness("[1]", "任意上下文", DEV))

    @unittest.skipUnless(_HAS_JIEBA, "jieba 未安装")
    async def test_answer_relevancy_relevant_vs_irrelevant(self):
        question = "差旅报销的提交期限是多久"
        relevant = await answer_relevancy(question, "差旅报销的提交期限是7天", DEV)
        irrelevant = await answer_relevancy(question, "公司年会将在下周举办", DEV)
        self.assertEqual(1.0, relevant)
        self.assertEqual(0.0, irrelevant)

    async def test_context_precision_at_k_with_expected_ids(self):
        c1, c2 = _cand("x"), _cand("y")
        precision = await context_precision("q", [c1, c2], {str(c1.chunk_id)}, DEV)
        self.assertEqual(0.5, precision)

    async def test_context_precision_none_without_candidates(self):
        self.assertIsNone(await context_precision("q", [], {"x"}, DEV))

    async def test_citation_accuracy_with_expected_ids(self):
        c1, c2 = _cand("x"), _cand("y")
        accuracy = await citation_accuracy("q", [c1, c2], {str(c1.chunk_id)}, DEV)
        self.assertEqual(0.5, accuracy)

    async def test_citation_accuracy_none_without_citations(self):
        self.assertIsNone(await citation_accuracy("q", [], {"x"}, DEV))


class StrictJudgeRetryTest(unittest.IsolatedAsyncioTestCase):
    """严格门禁下 judge 的退避重试：只重试网络类失败，不掩盖判定类失败。"""

    def _response(self, status: int) -> httpx.HTTPStatusError:
        request = httpx.Request("POST", "https://judge.invalid/v1/chat/completions")
        return httpx.HTTPStatusError(
            "gateway error", request=request, response=httpx.Response(status, request=request)
        )

    async def _run_with(self, side_effects: list, *, strict: bool) -> tuple[Any, list[float]]:
        slept: list[float] = []

        async def fake_sleep(delay: float) -> None:
            slept.append(delay)

        calls = {"n": 0}

        class FlakyJudge:
            async def generate(self, messages, **kwargs):
                index = calls["n"]
                calls["n"] += 1
                effect = side_effects[min(index, len(side_effects) - 1)]
                if isinstance(effect, BaseException):
                    raise effect
                return LLMResult(content=effect, token_in=10, token_out=5, cost=0.001)

        with (
            patch("app.rag.eval_metrics.get_llm", return_value=FlakyJudge()),
            patch("app.rag.eval_metrics._judge_sleep", new=fake_sleep),
            patch.multiple(
                settings,
                eval_judge_retry_attempts=4,
                eval_judge_retry_base_seconds=2.0,
                eval_judge_retry_max_seconds=20.0,
            ),
        ):
            verdict = await faithfulness(
                "报销周期为 7 个工作日 [1]。",
                "报销周期为 7 个工作日。",
                {"llm_provider": "openai", "llm_model": "judge"},
                strict=strict,
            )
        return verdict, slept

    async def test_transient_gateway_errors_are_retried_before_failing_the_gate(self) -> None:
        verdict, slept = await self._run_with(
            [self._response(503), self._response(503), '{"verdict": true}'], strict=True
        )

        self.assertEqual(1.0, verdict)
        self.assertEqual(2, len(slept))
        self.assertTrue(all(0.0 <= delay <= 20.0 for delay in slept), slept)

    async def test_exhausted_retries_still_fail_closed(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "eval_judge_unavailable"):
            await self._run_with([self._response(503)], strict=True)

    async def test_non_retryable_status_is_not_retried(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "eval_judge_unavailable"):
            await self._run_with([self._response(400)], strict=True)

    async def test_invalid_judge_json_is_not_retried(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "eval_judge_invalid_response"):
            await self._run_with(["not json at all"], strict=True)

    async def test_interactive_scoring_keeps_the_default_provider_policy(self) -> None:
        verdict, slept = await self._run_with([self._response(503)], strict=False)

        self.assertIsNone(verdict)
        self.assertEqual([], slept)

    async def test_governed_judge_does_not_add_a_second_retry_layer(self):
        from unittest.mock import AsyncMock
        from types import SimpleNamespace
        call = AsyncMock(side_effect=self._response(503))
        with patch("app.rag.eval_metrics.get_llm", return_value=SimpleNamespace(generate=call)):
            with self.assertRaisesRegex(RuntimeError, "eval_judge_unavailable"):
                await faithfulness("答案", "证据", {"provider_resilience_enabled": True}, strict=True)
        call.assert_awaited_once()


class AnswerCorrectnessJudgeTest(unittest.IsolatedAsyncioTestCase):
    async def _judge_messages(self, **kwargs) -> str:
        from app.rag import eval_metrics

        seen: list[list[dict]] = []

        class Judge:
            async def generate(self, messages, **kwargs):
                seen.append(messages)
                return LLMResult(content='{"correctness": true, "semantic_refusal": false}')

        with patch("app.rag.eval_metrics.get_llm", return_value=Judge()):
            score = await eval_metrics.answer_correctness(
                "财务部的外发审批邮箱是哪个？", "fin-sec@svc.chengwan.example [1]。",
                "fin-sec@svc.chengwan.example，备用 fin-office@svc.chengwan.example。",
                "证据", strict=True, **kwargs,
            )
        self.assertEqual(1.0, score)
        return seen[0][0]["content"] + "\n" + seen[0][1]["content"]

    async def test_without_a_rubric_the_reference_answer_is_the_standard(self):
        from app.rag import eval_metrics

        prompt = await self._judge_messages()
        self.assertIn(eval_metrics.ANSWER_CORRECTNESS_TASK, prompt)
        self.assertIn("标准答案:fin-sec", prompt)
        self.assertNotIn("评分规则:\n", prompt)
        self.assertNotIn(eval_metrics.REFUSAL_RULE, prompt)

    async def test_a_rubric_decides_and_the_reference_only_illustrates(self):
        from app.rag import eval_metrics

        prompt = await self._judge_messages(scoring_rubric={
            "required": ["fin-sec@svc.chengwan.example"],
            "optional": ["备用 fin-office@svc.chengwan.example"],
            "forbidden": [],
        })
        self.assertIn(eval_metrics.RUBRIC_CORRECTNESS_TASK, prompt)
        self.assertIn("参考答案:fin-sec", prompt)
        self.assertIn("必答要点:fin-sec@svc.chengwan.example", prompt)
        self.assertIn("可提及要点（不作要求）:备用 fin-office@svc.chengwan.example", prompt)
        self.assertIn("禁止情形:无", prompt)

    async def test_refusal_questions_get_their_own_rule(self):
        from app.rag import eval_metrics

        for rubric in (None, {"required": ["明确说明资料中没有该信息、无法基于知识库回答"],
                              "optional": [], "forbidden": ["给出任何具体手机号"]}):
            with self.subTest(rubric=bool(rubric)):
                prompt = await self._judge_messages(scoring_rubric=rubric, refusal=True)
                self.assertIn(eval_metrics.REFUSAL_RULE, prompt)

    def test_the_manifest_records_every_judge_text(self):
        from app.evaluation.provenance import prompt_manifest
        from app.rag import eval_metrics

        judge = next(row for row in prompt_manifest() if row["prompt_id"] == "eval_judge")
        self.assertEqual("eval-judge-v4", judge["semantic_version"])
        for name in ("ANSWER_CORRECTNESS_TASK", "RUBRIC_CORRECTNESS_TASK", "REFUSAL_RULE", "SEMANTIC_REFUSAL_TASK", "JOINT_OUTPUT_PROTOCOL"):
            texts = tuple("changed" if text == getattr(eval_metrics, name) else text
                          for text in eval_metrics.JUDGE_TASK_TEXTS)
            with self.subTest(name=name), patch.object(eval_metrics, "JUDGE_TASK_TEXTS", texts):
                changed = next(row for row in prompt_manifest() if row["prompt_id"] == "eval_judge")
                self.assertNotEqual(judge["canonical_sha256"], changed["canonical_sha256"])

if __name__ == "__main__":
    unittest.main()

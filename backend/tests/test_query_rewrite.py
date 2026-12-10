"""P0-2 多轮记忆 + 历史感知查询改写单测。

覆盖:
1. build_chat_messages 历史注入(位置、条数/token 双重截断、脏数据过滤)。
2. rewrite_query 开关/无历史回退、LLM 改写、异常回退。
3. DevLLM 查询改写分支的确定性(返回末轮问题,供 CI)。
"""
import unittest
import uuid
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from app.observability.budget import ModelBudgetExceededError
from app.providers.base import LLMResult
from app.providers.dev import DevLLM
from app.rag.prompt import build_chat_messages
from app.rag.query_rewrite import _build_messages, rewrite_query
from app.retrieval.vector_search import Candidate


def _candidate(content: str = "差旅报销申请须在7天内提交。") -> Candidate:
    return Candidate(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        seq=0,
        content=content,
        heading_path="差旅报销",
        page_from=1,
        page_to=1,
        score=0.5,
    )


class BuildChatMessagesHistoryTest(unittest.TestCase):
    def test_history_injected_between_system_and_final_user(self):
        history = [
            {"role": "user", "content": "差旅报销期限多久?"},
            {"role": "assistant", "content": "行程结束后7天内提交。[1]"},
        ]
        messages = build_chat_messages("它需要哪些凭证?", [_candidate()], history=history)
        self.assertEqual(["system", "user", "assistant", "user"], [m["role"] for m in messages])
        self.assertIn("它需要哪些凭证?", messages[-1]["content"])
        self.assertEqual("差旅报销期限多久?", messages[1]["content"])

    def test_no_history_keeps_system_then_user(self):
        messages = build_chat_messages("问题", [_candidate()], history=None)
        self.assertEqual(["system", "user"], [m["role"] for m in messages])

    def test_history_truncated_by_message_cap_keeps_recent(self):
        history = [{"role": "user", "content": f"q{i}"} for i in range(40)]
        messages = build_chat_messages("现在", [_candidate()], history=history)
        injected = messages[1:-1]
        self.assertLessEqual(len(injected), 12)
        self.assertEqual("q39", injected[-1]["content"])  # 保留最近的

    def test_history_truncated_by_token_budget(self):
        big = "报销规定" * 2000  # 远超 token 预算
        history = [
            {"role": "user", "content": big},
            {"role": "assistant", "content": big},
            {"role": "user", "content": "最近一条短消息"},
        ]
        injected = build_chat_messages("现在", [_candidate()], history=history)[1:-1]
        self.assertEqual("最近一条短消息", injected[-1]["content"])
        self.assertLess(len(injected), 3)  # 预算下放不下两条巨型消息

    def test_skips_blank_and_unknown_roles(self):
        history = [
            {"role": "system", "content": "应被忽略"},
            {"role": "user", "content": "   "},
            {"role": "assistant", "content": "有效内容"},
        ]
        injected = build_chat_messages("现在", [_candidate()], history=history)[1:-1]
        self.assertEqual([{"role": "assistant", "content": "有效内容"}], injected)


class FakeLLM:
    def __init__(self, content: str):
        self.content = content
        self.messages = None

    async def generate(self, messages, **kwargs) -> LLMResult:
        self.messages = messages
        return LLMResult(content=self.content)


class RewriteQueryTest(unittest.IsolatedAsyncioTestCase):
    async def test_returns_original_when_disabled(self):
        out = await rewrite_query(
            "它的期限呢?",
            [{"role": "user", "content": "差旅报销?"}],
            {"enable_query_rewrite": False},
        )
        self.assertEqual("它的期限呢?", out)

    async def test_returns_original_when_no_history(self):
        out = await rewrite_query("报销期限多久?", [], {"enable_query_rewrite": True})
        self.assertEqual("报销期限多久?", out)

    async def test_calls_llm_and_returns_first_nonempty_line(self):
        llm = FakeLLM("差旅报销申请的提交期限是多久?\n(附说明,应被丢弃)")
        with patch("app.rag.query_rewrite.get_llm", return_value=llm):
            out = await rewrite_query(
                "它的期限呢?",
                [{"role": "user", "content": "差旅报销怎么提交?"}],
                {"enable_query_rewrite": True},
            )
        self.assertEqual("差旅报销申请的提交期限是多久?", out)
        # 历史与最新问题都进入改写 prompt
        self.assertIn("最新问题:它的期限呢?", llm.messages[-1]["content"])
        self.assertIn("差旅报销怎么提交?", llm.messages[-1]["content"])

    async def test_falls_back_to_original_on_llm_error(self):
        class Boom:
            async def generate(self, *args, **kwargs):
                raise RuntimeError("llm down")

        with patch("app.rag.query_rewrite.get_llm", return_value=Boom()):
            out = await rewrite_query(
                "它的期限呢?",
                [{"role": "user", "content": "差旅报销?"}],
                {"enable_query_rewrite": True},
            )
        self.assertEqual("它的期限呢?", out)

    async def test_budget_exhaustion_propagates_to_chat_sse_handler(self):
        budget_error = ModelBudgetExceededError(
            budget_date=date(2026, 7, 10),
            limit=Decimal("1"),
            spent=Decimal("1"),
            reserved=Decimal("0"),
            requested=Decimal("0.01"),
        )

        class Exhausted:
            async def generate(self, *args, **kwargs):
                raise budget_error

        with patch("app.rag.query_rewrite.get_llm", return_value=Exhausted()):
            with self.assertRaises(ModelBudgetExceededError):
                await rewrite_query(
                    "它的期限呢?",
                    [{"role": "user", "content": "差旅报销?"}],
                    {"enable_query_rewrite": True},
                )

    async def test_preserves_exact_identifiers_dropped_by_prose_rewrite(self):
        llm = FakeLLM("远程接入连不上报错应该如何排查?")
        with patch("app.rag.query_rewrite.get_llm", return_value=llm):
            out = await rewrite_query(
                "它报 ERR_619 并且关联 FIN-2026-09 怎么处理?",
                [{"role": "user", "content": "SSL-VPN 无法连接"}],
                {"enable_query_rewrite": True},
            )
        self.assertIn("远程接入连不上报错应该如何排查?", out)
        self.assertIn("ERR_619", out)
        self.assertIn("FIN-2026-09", out)

    async def test_dev_llm_rewrite_branch_is_deterministic(self):
        # DevLLM 识别"查询改写器"并返回末轮问题,保证 CI 可复现。
        messages = _build_messages(
            "它的期限呢?", [{"role": "user", "content": "差旅报销怎么提交?"}]
        )
        result = await DevLLM().generate(messages)
        self.assertEqual("它的期限呢?", result.content)


if __name__ == "__main__":
    unittest.main()

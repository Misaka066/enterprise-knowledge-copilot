"""Embedding and rerank calls settle on the usage the provider reports.

Before this, both wrappers charged the full conservative reservation
(``missing_usage``); batch 4 booked 1.54 USD of rerank reservations for well
under 0.01 USD of actual use.
"""
import unittest
from decimal import Decimal
from unittest.mock import patch

from app.observability.budget import BudgetedEmbedding, BudgetedReranker
from app.observability.execution_meter import (
    InvocationPricing,
    MeteredEmbedding,
    MeteredReranker,
    use_execution_meter,
)
from app.providers import openai_compatible
from app.providers.base import collect_call_usage, report_call_usage
from app.providers.openai_compatible import (
    OpenAICompatibleEmbedding,
    OpenAICompatibleRerank,
    billed_input_tokens,
)

_PRICING = InvocationPricing(
    input_price=Decimal("0.5"), output_price=Decimal("0"), request_price=Decimal("0"),
    billing_mode="per_token", cost_basis="provider_price", currency="CNY",
)


class _FakeResp:
    headers = {"content-type": "application/json"}
    text = "{}"

    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        return None

    def json(self):
        return self._data


class _FakeClient:
    def __init__(self, responses):
        self._responses = responses

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, headers=None, json=None):
        return _FakeResp(self._responses.pop(0))


class _SettlingGateway:
    """Runs the operation and records what the ledger would settle on."""

    def __init__(self):
        self.settled = None

    async def invoke(self, operation, *, result_usage=None, **kwargs):
        result = await operation()
        self.settled = result_usage(result) if result_usage else "charge_full"
        return result


class _Reporting:
    def __init__(self, tokens):
        self.tokens = tokens

    async def rerank(self, query, docs):
        if self.tokens is not None:
            report_call_usage(token_in=self.tokens)
        return [0.5 for _ in docs]

    async def embed(self, texts):
        if self.tokens is not None:
            report_call_usage(token_in=self.tokens)
        return [[0.0] for _ in texts]


class BilledTokensTest(unittest.TestCase):
    def test_reads_the_documented_usage_fields(self):
        self.assertEqual(79, billed_input_tokens({"usage": {"total_tokens": 79}}))
        self.assertEqual(12, billed_input_tokens({"usage": {"prompt_tokens": 12, "total_tokens": 12}}))
        self.assertEqual(5, billed_input_tokens({"usage": {"input_tokens": 5}}))
        for data in ({}, {"usage": None}, {"usage": {"total_tokens": -1}},
                     {"usage": {"total_tokens": "9"}}, {"usage": {"total_tokens": True}}):
            with self.subTest(data=data):
                self.assertIsNone(billed_input_tokens(data))


class ProviderReportTest(unittest.IsolatedAsyncioTestCase):
    async def test_native_dashscope_rerank_reports_total_tokens(self):
        data = {"output": {"results": [{"index": 0, "relevance_score": 0.2},
                                       {"index": 1, "relevance_score": 0.9}]},
                "usage": {"total_tokens": 79}}
        reranker = OpenAICompatibleRerank(
            "https://dashscope.aliyuncs.com/compatible-mode/v1", "synthetic-key",
            "qwen3.7-text-rerank",
        )
        with patch.object(openai_compatible.httpx, "AsyncClient",
                          lambda **kwargs: _FakeClient([data])), collect_call_usage() as usage:
            await reranker.rerank("question", ["a", "b"])
        self.assertTrue(usage.reported)
        self.assertEqual((79, 0), (usage.token_in, usage.token_out))

    async def test_batched_embedding_adds_up_every_request(self):
        responses = [
            {"data": [{"embedding": [0.1]}, {"embedding": [0.2]}], "usage": {"prompt_tokens": 7}},
            {"data": [{"embedding": [0.3]}], "usage": {"prompt_tokens": 4}},
        ]
        embedder = OpenAICompatibleEmbedding("http://gw/v1", "k", "m", max_batch=2)
        with patch.object(openai_compatible.httpx, "AsyncClient",
                          lambda **kwargs: _FakeClient(responses)), collect_call_usage() as usage:
            await embedder.embed(["a", "b", "c"])
        self.assertEqual(11, usage.token_in)

    async def test_a_response_without_usage_reports_nothing(self):
        data = {"results": [{"index": 0, "relevance_score": 0.3}]}
        reranker = OpenAICompatibleRerank("http://gw/v1", "k", "m")
        with patch.object(openai_compatible.httpx, "AsyncClient",
                          lambda **kwargs: _FakeClient([data])), collect_call_usage() as usage:
            await reranker.rerank("q", ["a"])
        self.assertFalse(usage.reported)


class LedgerSettlementTest(unittest.IsolatedAsyncioTestCase):
    async def test_rerank_and_embedding_settle_on_reported_tokens(self):
        for tokens, expected in ((42, (42, 0)), (None, (None, None))):
            gateway = _SettlingGateway()
            reranker = BudgetedReranker(_Reporting(tokens), runtime_settings={},
                                        provider="openai", model="m", gateway=gateway)
            await reranker.rerank("q", ["a", "b"])
            self.assertEqual(expected, gateway.settled)
            gateway = _SettlingGateway()
            embedder = BudgetedEmbedding(_Reporting(tokens), runtime_settings={},
                                         provider="openai", model="m", gateway=gateway)
            await embedder.embed(["a"])
            self.assertEqual(expected, gateway.settled)


class MeterSettlementTest(unittest.IsolatedAsyncioTestCase):
    async def test_meter_prices_reported_usage_and_falls_back_to_the_estimate(self):
        with patch("app.observability.execution_meter.log_event"), \
                use_execution_meter(call_limit=4) as meter:
            await MeteredReranker(_Reporting(1000), pricing=_PRICING, provider="openai",
                                  model="m").rerank("q", ["a"])
            await MeteredEmbedding(_Reporting(2000), pricing=_PRICING, provider="openai",
                                   model="m").embed(["a"])
            await MeteredReranker(_Reporting(None), pricing=_PRICING, provider="openai",
                                  model="m").rerank("q", ["a"])
        costs = [record.cost for record in meter.records]
        self.assertEqual(_PRICING.actual_cost(1000, 0), costs[0])
        self.assertEqual(_PRICING.actual_cost(2000, 0), costs[1])
        self.assertEqual(_PRICING.reserved_cost({"query": "q", "documents": ["a"]}, 1), costs[2])


if __name__ == "__main__":
    unittest.main()

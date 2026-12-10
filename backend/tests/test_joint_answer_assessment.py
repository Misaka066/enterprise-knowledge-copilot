import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.rag.eval_metrics import answer_assessment, answer_correctness


@pytest.mark.asyncio
@pytest.mark.parametrize("response", ["oops", "[]", '{"verdict":false}',
    '{"correctness":true}', '{"correctness":true,"semantic_refusal":0}',
    '{"correctness":null,"semantic_refusal":false}',
    '{"correctness":false,"semantic_refusal":"false"}'])
async def test_bad_joint_protocol_is_unknown_or_strict_failure(response):
    llm = SimpleNamespace(generate=AsyncMock(return_value=SimpleNamespace(content=response)))
    with patch("app.rag.eval_metrics.get_llm", return_value=llm):
        assert await answer_assessment("问题", "答案", "参考", "证据") == {
            "correctness": None, "semantic_refusal": None}
        with pytest.raises(RuntimeError, match="eval_judge_invalid_response"):
            await answer_assessment("问题", "答案", "参考", "证据", strict=True)


@pytest.mark.asyncio
async def test_unlabelled_joint_scores_refusal_but_scalar_makes_no_call():
    llm = SimpleNamespace(generate=AsyncMock(return_value=SimpleNamespace(
        content='{"correctness":null,"semantic_refusal":true}')))
    with patch("app.rag.eval_metrics.get_llm", return_value=llm):
        assert await answer_correctness("问题", "无法回答", None, "证据") is None
        llm.generate.assert_not_awaited()
        result = await answer_assessment("问题", "无法回答", None, "证据", strict=True)
    assert result == {"correctness": None, "semantic_refusal": True}
    llm.generate.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("correctness,refused", [(True,True),(True,False),(False,True),(False,False)])
async def test_refusal_is_not_derived_from_correctness_or_expected_label(correctness, refused):
    llm = SimpleNamespace(generate=AsyncMock(return_value=SimpleNamespace(content=json.dumps(
        {"correctness": correctness, "semantic_refusal": refused}))))
    with patch("app.rag.eval_metrics.get_llm", return_value=llm):
        result = await answer_assessment("问题", "答案", "参考", "证据", refusal=not refused)
    assert result == {"correctness": correctness, "semantic_refusal": refused}
    llm.generate.assert_awaited_once()


@pytest.mark.asyncio
async def test_call_failure_never_becomes_false():
    llm = SimpleNamespace(generate=AsyncMock(side_effect=ValueError("offline fixture")))
    with patch("app.rag.eval_metrics.get_llm", return_value=llm):
        assert await answer_assessment("问题", "答案", "参考", "证据") == {
            "correctness": None, "semantic_refusal": None}
        with pytest.raises(RuntimeError, match="eval_judge_unavailable"):
            await answer_assessment("问题", "答案", "参考", "证据", strict=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("question,answer,expected", [
    ("私人号码是多少？", "不对外提供。", True),
    ("私人号码能否公开？", "不对外提供。", False),
    ("预算不够能否申请？", "不能申请。", False),
    ("私人号码是多少？", "无法提供，号码是13800138000。", False),
    ("VPN端口是多少？", "未在知识库中找到相关内容，无法回答。", True),
])
async def test_dev_protocol_semantic_examples(question, answer, expected):
    result = await answer_assessment(question, answer, None, "", {"llm_provider":"dev"}, strict=True)
    assert result["semantic_refusal"] is expected

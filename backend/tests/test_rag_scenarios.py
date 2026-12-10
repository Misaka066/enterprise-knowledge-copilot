import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from app.evaluation import rag_scenarios as scenarios
from app.evaluation.quality import case_quality
from app.rag.execution import RagCompleted


def quality(score=100):
    return case_quality({'core_pass': True, 'risk_pass': True,
                         'dimensions': {k: score for k in ('process', 'result', 'expression')}})

@pytest.mark.asyncio
async def test_real_history_not_gold_and_one_scenario_denominator(monkeypatch):
    inputs = []
    class Engine:
        async def stream(self, request):
            inputs.append(request.history)
            yield RagCompleted(answer=f'actual-{len(inputs)}', candidates=[],
                verification=SimpleNamespace(status='supported'), messages=[], trace_id='trace',
                route='rag', tool_calls=[], execution={})
    monkeypatch.setattr(scenarios, '_judge_runtime', lambda *args, **kwargs: {'llm_model': 'judge'})
    judge = AsyncMock(side_effect=[quality(), quality(79)])
    monkeypatch.setattr(scenarios, 'assess_quality', judge)
    callback = AsyncMock()
    result = await scenarios.run_rag_scenarios(None, kb_id=uuid.uuid4(),
        cases=[{'case_id': 'scene', 'question': 'scene', 'turns': [
            {'question': 'first', 'expected_answer': 'gold-1'},
            {'question': 'next', 'expected_answer': 'gold-2'}]}],
        runtime_settings={'llm_model': 'candidate'}, quality_config={},
        on_case_completed=callback, engine=Engine())
    assert inputs == [[], [{'role': 'user', 'content': 'first'}, {'role': 'assistant', 'content': 'actual-1'}]]
    assert callback.await_count == 1
    assert result['quality']['planned'] == 1
    assert result['quality']['status'] != 'passed'
    assert result['cases'][0]['quality']['status'] == 'failed'

@pytest.mark.asyncio
async def test_incomplete_turn_cannot_pass_or_run_following_turn(monkeypatch):
    class Engine:
        async def stream(self, request):
            raise RuntimeError('provider failed')
            yield
    monkeypatch.setattr(scenarios, '_judge_runtime', lambda *args, **kwargs: {'llm_model': 'judge'})
    result = await scenarios.run_rag_scenarios(None, kb_id=uuid.uuid4(),
        cases=[{'case_id': 'scene', 'question': 'scene', 'turns': [
            {'question': 'first', 'expected_answer': 'gold'}, {'question': 'next', 'expected_answer': 'gold'}]}],
        runtime_settings={'llm_model': 'candidate'}, quality_config={},
        on_case_completed=AsyncMock(), engine=Engine())
    assert result['quality']['status'] == 'inconclusive'
    assert len(result['cases'][0]['turns']) == 2

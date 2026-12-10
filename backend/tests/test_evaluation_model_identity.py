"""真实适配器边界，HTTP 响应全部来自 MockTransport，不发送模型请求。"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.providers.base import ProviderModelMismatchError
from app.providers import registry
from app.providers.resilience import is_retryable_provider_error


def install_transport(monkeypatch, *, stream=False, returned_model='gpt-6-luna', late=False):
    requests = []

    def handler(request):
        requests.append(request)
        if stream:
            chunks = []
            if late:
                chunks.append({'model': 'deepseek-v4-1-flash-1017', 'choices': [{'delta': {'content': 'first'}}]})
            chunks.append({'model': returned_model, 'choices': [{'delta': {'content': 'substituted'}}]})
            body = ''.join(f'data: {json.dumps(chunk)}\n\n' for chunk in chunks) + 'data: [DONE]\n\n'
            return httpx.Response(200, text=body, headers={'content-type': 'text/event-stream'})
        return httpx.Response(200, json={'model': returned_model,
            'choices': [{'message': {'content': 'answer'}}],
            'usage': {'prompt_tokens': 10, 'completion_tokens': 1}})

    original = httpx.AsyncClient
    monkeypatch.setattr('app.providers.openai_compatible.httpx.AsyncClient',
                        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs))
    return requests


def llm():
    return registry._raw_llm('openai', 'deepseek-v4.1-flash', 'https://fixture.invalid/v1',
                             'test-key', 100, 'generation', True)


@pytest.mark.asyncio
async def test_cross_family_generate_is_rejected(monkeypatch):
    calls = install_transport(monkeypatch)
    with pytest.raises(ProviderModelMismatchError, match='provider_model_mismatch') as caught:
        await llm().generate([])
    assert len(calls) == 1
    assert not is_retryable_provider_error(caught.value)


@pytest.mark.asyncio
@pytest.mark.parametrize('sse', [True, False])
async def test_cross_family_stream_and_json_fallback_emit_no_answer(monkeypatch, sse):
    calls = install_transport(monkeypatch, stream=sse)
    emitted = []
    with pytest.raises(ProviderModelMismatchError):
        async for delta in llm().stream([]):
            emitted.append(delta)
    assert not emitted
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_late_stream_identity_change_still_fails(monkeypatch):
    install_transport(monkeypatch, stream=True, late=True)
    emitted = []
    with pytest.raises(ProviderModelMismatchError):
        async for delta in llm().stream([]):
            emitted.append(delta)
    assert emitted == ['first']


@pytest.mark.asyncio
async def test_same_family_alias_remains_compatible(monkeypatch):
    install_transport(monkeypatch, returned_model='deepseek-v4-1-flash-1017')
    assert (await llm().generate([])).content == 'answer'


@pytest.mark.asyncio
async def test_planner_does_not_retry_or_execute_substituted_model(monkeypatch):
    from app.agent import planner
    generate = AsyncMock(side_effect=ProviderModelMismatchError())
    monkeypatch.setattr(planner, 'get_llm', lambda *a, **k: SimpleNamespace(generate=generate))
    with pytest.raises(ProviderModelMismatchError):
        await planner.plan_agent_task('更新工单IT-101', strict=True)
    generate.assert_awaited_once()


def test_model_mismatch_cannot_pass_rag_quality_and_has_safe_task_error():
    from app.evaluation.quality import apply_execution_outcome
    from app.worker.evaluation import dispatch_error_code
    quality = {'dimensions': {'process': 100, 'result': 100, 'expression': 100},
               'core_pass': True, 'risk_pass': True, 'reasons': []}
    result = apply_execution_outcome(quality, execution={'degraded_reason': 'provider_model_mismatch'})
    assert result['status'] == 'failed'
    assert dispatch_error_code(ProviderModelMismatchError()) == 'provider_model_mismatch'


def test_swallowed_module_identity_conflict_still_fails_quality():
    from app.evaluation.quality import apply_execution_outcome
    result = apply_execution_outcome(
        {'dimensions': {'process': 100, 'result': 100, 'expression': 100},
         'core_pass': True, 'risk_pass': True, 'reasons': []},
        execution={'degraded_reason': None, 'invocations': [
            {'purpose': 'router', 'status': 'failed:ProviderModelMismatchError'}]},
    )
    assert result['status'] == 'failed'
    assert result['core_pass'] is False


@pytest.mark.asyncio
async def test_rag_query_planner_identity_conflict_aborts_before_retrieval(monkeypatch):
    import uuid
    from app.rag.execution import RagExecutionEngine, RagExecutionDependencies, RagExecutionRequest, RagCompleted
    calls = install_transport(monkeypatch)
    retrieve = AsyncMock()
    engine = RagExecutionEngine(dependencies=RagExecutionDependencies(
        retrieve_many=retrieve, llm_factory=lambda *a, **k: llm()))
    completed = []
    with pytest.raises(ProviderModelMismatchError):
        async for event in engine.stream(RagExecutionRequest(
            db=None, question='它需要多久？', kb_ids=[uuid.uuid4()],
            history=[{'role': 'user', 'content': 'VPN审批流程是什么？'}], memories=[],
            runtime_settings={'enable_query_rewrite': True, 'enable_agentic': True},
        )):
            if isinstance(event, RagCompleted):
                completed.append(event)
    assert not completed
    assert len(calls) == 1
    retrieve.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('returned', ['grok-4.7', None])
@pytest.mark.parametrize('sse', [True, False])
async def test_authorized_grok_pair_rejects_same_family_version_substitution(monkeypatch, returned, sse):
    install_transport(monkeypatch, stream=sse, returned_model=returned)
    exact = registry._raw_llm('openai', 'grok-4.5', 'https://fixture.invalid/v1',
                              'test-key', 100, 'generation', True, True)
    with pytest.raises(ProviderModelMismatchError):
        async for _ in exact.stream([]):
            pass


@pytest.mark.asyncio
async def test_authorized_grok_pair_accepts_exact_version_generate(monkeypatch):
    install_transport(monkeypatch, returned_model='grok-4.5')
    exact = registry._raw_llm('openai', 'grok-4.5', 'https://fixture.invalid/v1',
                              'test-key', 100, 'generation', True, True)
    assert (await exact.generate([])).content == 'answer'


@pytest.mark.asyncio
@pytest.mark.parametrize('purpose,model,expected', [
    ('verifier','grok-4.7','low'), ('eval_metric','grok-4.7','low'),
    ('router','grok-4.7','low'), ('query_rewrite','grok-4.7','low'),
    ('agent_planner','grok-4.7',None), ('chat','grok-4.7',None),
    ('generation','grok-4.7',None), ('eval_metric','glm-5.3-flash',None),
])
@pytest.mark.parametrize('sse', [False, True])
async def test_structured_effort_reaches_wire_without_changing_generation(monkeypatch, purpose, model, expected, sse):
    calls = install_transport(monkeypatch, stream=sse, returned_model=model)
    monkeypatch.setattr(registry, 'budget_enabled', lambda runtime: False)
    monkeypatch.setattr(registry, '_resilience_enabled', lambda runtime: False)
    llm = registry._resilient_llm({'evaluation_structured_reasoning_effort':'low'},
        provider='openai', model=model, base_url='https://fixture.invalid/v1', api_key='test-key', cap=128, purpose=purpose)
    if sse:
        async for _ in llm.stream([]):
            pass
    else:
        await llm.generate([])
    assert json.loads(calls[0].content).get('reasoning_effort') == expected


@pytest.mark.asyncio
async def test_unconfigured_structured_effort_keeps_provider_default(monkeypatch):
    calls = install_transport(monkeypatch, returned_model='grok-4.7')
    llm = registry._raw_llm('openai','grok-4.7','https://fixture.invalid/v1','test-key',128,'eval_metric')
    await llm.generate([])
    assert 'reasoning_effort' not in json.loads(calls[0].content)

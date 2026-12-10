from unittest.mock import AsyncMock
from types import SimpleNamespace
import pytest
from app.evaluation.runtime import ConfiguredLLM, resolve_variant, module_runtime, validate_parameters

@pytest.mark.asyncio
async def test_generation_model_does_not_change_inherited_verifier_or_judge():
    base = {"llm_provider": "dev", "llm_model": "base", "llm_available_models": ["base", "candidate"]}
    runtime = await resolve_variant(None, base, module="generation", parameters={"llm_model": "candidate"})
    assert module_runtime(runtime, "chat")["llm_model"] == "candidate"
    assert module_runtime(runtime, "verifier")["llm_model"] == "base"
    assert module_runtime(runtime, "router")["llm_model"] == "base"
    assert module_runtime({**runtime, "llm_model": "judge"}, "eval_metric")["llm_model"] == "judge"
    assert base["llm_model"] == "base"

@pytest.mark.asyncio
async def test_prompt_and_parameters_reach_budget_delegate_as_actual_request():
    delegate = SimpleNamespace(generate=AsyncMock(return_value="result"))
    llm = ConfiguredLLM(delegate, prompt="new", temperature=.5)
    messages = [{"role": "system", "content": "old"}, {"role": "user", "content": "actual evidence"}]
    await llm.generate(messages, temperature=0)
    delegate.generate.assert_awaited_once_with([
        {"role": "system", "content": "new"}, {"role": "user", "content": "actual evidence"}], temperature=.5)
    assert messages[0]["content"] == "old"

@pytest.mark.parametrize("parameters", [{"llm_api_key": "secret"}, {"max_cost_usd": 100},
                                        {"llm_base_url": "http://invalid"}, {"temperature": float("nan")}])
def test_parameters_cannot_escape_module(parameters):
    with pytest.raises(ValueError):
        validate_parameters("generation", parameters)

@pytest.mark.asyncio
async def test_fixed_route_required():
    with pytest.raises(ValueError, match="fixed_route"):
        await resolve_variant(None, {"llm_fallback": {"llm_model": "other"}}, module="generation", parameters={})


@pytest.mark.asyncio
async def test_rerank_connection_reaches_factory_without_changing_llm_routes(monkeypatch):
    from app.providers.registry import get_reranker
    connection_id = '00000000-0000-4000-8000-000000000001'
    ready = AsyncMock(return_value=SimpleNamespace())
    async def attach_quote(db, runtime, **kwargs):
        runtime.setdefault('approved_price_quotes', {})[f'{connection_id}:rerank:reranker-b'] = {
            'id':'00000000-0000-4000-8000-000000000002','input_price':1,'billing_mode':'per_token'}
    quote = AsyncMock(side_effect=attach_quote)
    monkeypatch.setattr('app.services.provider_connection_service.require_ready_provider_connection', ready)
    monkeypatch.setattr('app.services.provider_connection_service.resolve_connection_runtime', lambda *args: {
        'rerank_provider':'openai','rerank_base_url':'https://example.invalid/v1','rerank_api_key':'test',
        'rerank_connection_id':connection_id,'rerank_available_models':['reranker-b'],
    })
    monkeypatch.setattr('app.services.model_price_service.attach_approved_quote', quote)
    base = {'llm_provider':'dev','llm_model':'candidate','rerank_provider':'none'}
    runtime = await resolve_variant(None, base, module='rerank', parameters={
        'rerank_connection_id':connection_id,'rerank_model':'reranker-b'})
    assert get_reranker(runtime).model == 'reranker-b'
    assert module_runtime(runtime, 'chat')['llm_model'] == 'candidate'
    assert module_runtime(runtime, 'verifier')['llm_model'] == 'candidate'
    assert base['rerank_provider'] == 'none'
    assert ready.await_args.args[2] == 'rerank'
    assert quote.await_args.kwargs['capability'] == 'rerank'


@pytest.mark.asyncio
async def test_rerank_experiment_rejects_missing_approved_price(monkeypatch):
    monkeypatch.setattr('app.services.model_price_service.attach_approved_quote', AsyncMock())
    with pytest.raises(ValueError, match='experiment_price_not_approved'):
        await resolve_variant(None, {'rerank_provider':'openai','rerank_connection_id':
            '00000000-0000-4000-8000-000000000001'}, module='rerank', parameters={'rerank_model':'new'})


@pytest.mark.asyncio
async def test_model_only_override_cannot_silently_leave_reranking_disabled():
    with pytest.raises(ValueError, match='experiment_rerank_disabled'):
        await resolve_variant(None, {'rerank_provider':'none'}, module='rerank', parameters={'rerank_model':'new'})


def test_grok_variants_share_one_judge_family():
    from app.evaluation.provenance import model_family
    assert model_family('xai/grok-4.7') == model_family('grok-4.7-fast') == 'grok'


@pytest.mark.asyncio
async def test_full_engine_retrieval_does_not_hide_failed_experiment_reranking(monkeypatch):
    import uuid
    from app.rag.execution import RagExecutionEngine, RagExecutionRequest, RagPlanningState
    from app.retrieval.vector_search import Candidate
    candidate = Candidate(chunk_id=uuid.uuid4(), document_id=uuid.uuid4(), document_version_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(), content='证据', heading_path='标题', seq=0,
        page_from=1, page_to=1, score=.5)
    monkeypatch.setattr('app.retrieval.pipeline.recall_candidates', AsyncMock(return_value=[candidate]))
    failing = SimpleNamespace(rerank=AsyncMock(side_effect=RuntimeError('rerank_provider_unavailable')))
    monkeypatch.setattr('app.retrieval.rerank.get_reranker', lambda runtime: failing)
    runtime = await resolve_variant(None, {'llm_provider':'dev','llm_model':'candidate',
        'rerank_provider':'dev','rerank_top_k':3}, module='rerank', parameters={})
    request = RagExecutionRequest(db=None,question='问题',kb_ids=[],history=[],memories=[],runtime_settings=runtime)
    planning = RagPlanningState(question='问题',queries=['问题'],route='rag',path='rag')
    with pytest.raises(RuntimeError, match='rerank_provider_unavailable'):
        await RagExecutionEngine()._stage_retrieve(request,planning)
    # Ordinary retrieval retains the established optional-reranker behavior.
    request = RagExecutionRequest(db=None,question='问题',kb_ids=[],history=[],memories=[],
        runtime_settings={'rerank_provider':'dev','rerank_top_k':3})
    assert (await RagExecutionEngine()._stage_retrieve(request,planning)).candidates == [candidate]

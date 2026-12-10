from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from pydantic import ValidationError
from app.schemas.evaluation_platform import TaskInput
from app.services.evaluation_platform_service import public_runtime, publish_dataset


def test_runtime_never_persists_credentials():
    assert public_runtime(
        {
            "llm_model": "test",
            "llm_api_key": "private",
            "password": "private",
            "api_token": "private",
        }
    ) == {"llm_model": "test"}


def test_task_requires_positive_explicit_budget():
    import uuid

    for value in (0, -1, float("nan")):
        with pytest.raises(ValidationError):
            TaskInput(dataset_version_id=uuid.uuid4(), max_cost_usd=value)


@pytest.mark.asyncio
async def test_unannotated_draft_cannot_publish():
    dataset = SimpleNamespace(id="id", kind="rag", draft_cases=[{"question": "question"}])
    db = SimpleNamespace(get=AsyncMock(return_value=dataset))
    with pytest.raises(ValueError, match="dataset_annotation_required"):
        await publish_dataset(db, dataset, None)


@pytest.mark.asyncio
async def test_revoked_execution_cannot_checkpoint(monkeypatch):
    from app.worker.evaluation import guard, active_task

    db = SimpleNamespace(
        get=AsyncMock(return_value=SimpleNamespace(execution_token=2, status="running"))
    )

    class Session:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *args):
            pass

    monkeypatch.setattr("app.worker.evaluation.SessionLocal", Session)
    token = active_task.set(("task", 1))
    try:
        with pytest.raises(RuntimeError, match="evaluation_execution_revoked"):
            await guard()
    finally:
        active_task.reset(token)


def test_runtime_freezes_token_limits():
    assert public_runtime({"max_prompt_tokens": 100, "max_output_tokens": 200}) == {
        "max_prompt_tokens": 100,
        "max_output_tokens": 200,
    }


@pytest.mark.asyncio
async def test_offline_runtime_freezes_retry_policy_even_in_debug(monkeypatch):
    from app.services import evaluation_platform_service as platform
    from app.config import settings
    monkeypatch.setattr(settings, 'debug', True)
    monkeypatch.setattr(settings, 'provider_retry_attempts', 3)
    monkeypatch.setattr(platform, 'get_effective_settings', AsyncMock(return_value={}))
    monkeypatch.setattr(platform, 'resolve_workspace_runtime_settings', AsyncMock(return_value=({}, None)))
    async def attach(db, runtime):
        return runtime
    monkeypatch.setattr('app.services.eval_service.attach_judge_runtime', attach)
    runtime = await platform.runtime_for(object(), SimpleNamespace(workspace_id='test'), object())
    frozen = public_runtime(runtime)
    assert frozen['provider_resilience_enabled'] is True
    assert frozen['evaluation_enforce_model_identity'] is True
    assert frozen['provider_retry_attempts'] == 3
    assert frozen['provider_retry_after_max_seconds'] == 120
    assert frozen['agent_planner_timeout_seconds'] >= 600


@pytest.mark.asyncio
async def test_frozen_question_set_and_knowledge_change_comparison(monkeypatch):
    import uuid
    from app.models.eval import EvalQuestion
    from app.services.eval_service import run_eval
    from app.evaluation.provenance import dataset_identity
    from test_eval_service_runtime import EvalSession, _candidate

    kb_id, chunk_id = uuid.uuid4(), uuid.uuid4()
    frozen = EvalQuestion(
        id=uuid.uuid4(),
        knowledge_base_id=kb_id,
        question="frozen question",
        expected_chunk_ids=[str(chunk_id)],
    )
    draft = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=kb_id, question="changed draft")
    monkeypatch.setattr(
        "app.services.eval_service.retrieve", AsyncMock(return_value=[_candidate(chunk_id)])
    )
    runtime = {
        "vector_top_k": 10,
        "keyword_top_k": 10,
        "rrf_k": 60,
        "rerank_top_k": 5,
        "llm_provider": "dev",
        "llm_model": "dev-llm",
    }
    run = await run_eval(
        EvalSession([draft]),
        kb_id,
        question_set=[frozen],
        runtime_settings_override=runtime,
        baseline_selection="explicit",
        baseline_metrics={"recall_at_k": 0.0},
        knowledge_changed_override=True,
    )
    assert (
        run.dataset_hash
        == dataset_identity([frozen], suite_name="kb-live", dataset_version="kb-live-v1")[
            "dataset_hash"
        ]
    )
    assert run.comparison["knowledge_changed"] is True


def test_dispatch_errors_do_not_expose_provider_details():
    from app.worker.evaluation import dispatch_error_code
    from fastapi import HTTPException

    assert (
        dispatch_error_code(RuntimeError("event_configuration_superseded"))
        == "event_configuration_superseded"
    )
    assert (
        dispatch_error_code(
            RuntimeError("Authorization: Bearer private-key at https://provider.invalid")
        )
        == "dispatch_failed"
    )
    assert (
        dispatch_error_code(HTTPException(403, {"code": "ai_consume_permission_required"}))
        == "ai_consume_permission_required"
    )


def test_markdown_report_explains_metrics_cases_and_cost():
    from app.api.v1.evaluation_platform import markdown_report

    task = SimpleNamespace(
        id="task",
        status="failed",
        kind="rag",
        dataset_version_id="version",
        snapshot_id="snapshot",
        max_cost_usd=2,
        spent_cost_usd=0.1,
        reserved_cost_usd=0.2,
        error="input_unavailable",
        summary={
            "metrics": {"answer_correctness": None},
            "scoring_coverage": {"questions": 2, "scored": 1},
        },
        results=[{"case_id": "case1", "answer": "answer"}],
    )
    report = markdown_report(task)
    assert "| answer_correctness | 未知 |" in report
    assert "评分覆盖与分母" in report and '"questions": 2' in report
    assert '"case_id": "case1"' in report and "已结算" in report and "未决预留" in report


@pytest.mark.asyncio
async def test_event_feed_owner_only_and_redacted(monkeypatch):
    from app.api.v1 import evaluation_platform as api

    row = SimpleNamespace(
        id="event",
        event_type="configuration",
        identity="revision",
        created_at=None,
        processed_at="time",
        payload={
            "runtimes": {"private": "secret"},
            "dispatch_errors": {"policy": "https://provider.invalid?key=private"},
        },
    )
    check = AsyncMock()
    monkeypatch.setattr(api, "check", check)
    db = SimpleNamespace(scalars=AsyncMock(return_value=[row]))
    rows = await api.events("kb", limit=10, offset=0, user="user", db=db)
    check.assert_awaited_once_with(db, "user", "kb", True)
    assert rows[0]["status"] == "failed"
    assert rows[0]["dispatch_errors"] == {"policy": "dispatch_failed"}
    assert "payload" not in rows[0] and "private" not in str(rows)


@pytest.mark.parametrize("case", [
    {"case_id": {}}, {"evidence_anchors": 42}, {"evidence_anchors": "quote"},
    {"question": []}, {"expected_answer": {}}, {"rubric": {"required": 1}},
    {"expected_doc_id": "invalid"}, {"expected_chunk_ids": [1]},
])
def test_draft_rejects_malformed_fields(case):
    import uuid
    from app.schemas.evaluation_platform import DatasetInput
    with pytest.raises(ValidationError, match=r"draft_cases\[0\]"):
        DatasetInput(knowledge_base_id=uuid.uuid4(), name="draft", draft_cases=[case])


def test_draft_keeps_incomplete_annotations_and_normalizes_anchors():
    import uuid
    from app.schemas.evaluation_platform import DatasetInput
    document_id = str(uuid.uuid4())
    data = DatasetInput(knowledge_base_id=uuid.uuid4(), name="draft", draft_cases=[
        {}, {"evidence_anchors": [{"document_id": document_id, "quote": "evidence"}]}])
    assert data.draft_cases[0] == {}
    assert data.draft_cases[1]["evidence_anchors"][0]["quote_sha256"]


def test_embedding_identity_includes_endpoint_without_exposing_it():
    from app.services.data_platform_service import embedding_identity
    base = {"embedding_provider": "openai_compatible", "embedding_model": "same", "embedding_dim": 8}
    a = embedding_identity({**base, "embedding_base_url": "https://secret:password@first.invalid"})
    b = embedding_identity({**base, "embedding_base_url": "https://second.invalid"})
    assert a != b
    assert "secret" not in str(a)


@pytest.mark.asyncio
async def test_malformed_draft_api_returns_located_422():
    import uuid
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from app.api.v1 import evaluation_platform as api
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.get_current_user] = lambda: SimpleNamespace(is_demo=False)
    app.dependency_overrides[api.get_db] = lambda: SimpleNamespace()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for case in ({"case_id": {}}, {"evidence_anchors": 42}):
            response = await client.post("/eval/datasets", json={
                "knowledge_base_id": str(uuid.uuid4()), "name": "draft", "draft_cases": [case]})
            assert response.status_code == 422
            assert response.json()["detail"][0]["loc"] == ["body", "draft_cases"]
            assert "draft_cases[0]" in response.json()["detail"][0]["msg"]

@pytest.mark.asyncio
async def test_platform_quality_cannot_pass_a_known_wrong_answer(monkeypatch):
    import uuid
    from app.models.eval import EvalQuestion
    from app.services.eval_service import run_eval
    from app.evaluation.quality import case_quality
    from test_eval_service_runtime import EvalSession, FakeEvalRagEngine, _candidate
    question = EvalQuestion(id=uuid.uuid4(), case_id='wrong', knowledge_base_id=uuid.uuid4(),
                            question='错误答案测试', expected_answer='必须正确', scoring_rubric={})
    candidate = _candidate(uuid.uuid4())
    monkeypatch.setattr('app.services.eval_service._judge_runtime', lambda *a, **k: {'llm_model': 'judge'})
    for name in ('faithfulness', 'answer_relevancy', 'context_precision', 'citation_accuracy', 'citation_support_accuracy'):
        monkeypatch.setattr('app.services.eval_service.' + name, AsyncMock(return_value=1.0))
    monkeypatch.setattr('app.services.eval_service.answer_assessment', AsyncMock(return_value={'correctness': 0, 'semantic_refusal': False}))
    async def quality_judge(**kwargs):
        return case_quality({'dimensions': {'process': 100, 'result': 100, 'expression': 100},
                             'core_pass': True, 'risk_pass': True})
    monkeypatch.setattr('app.evaluation.quality.assess_quality', quality_judge)
    runtime = {'llm_provider': 'dev', 'llm_model': 'candidate', 'rerank_top_k': 5,
               'vector_top_k': 10, 'keyword_top_k': 10, 'rrf_k': 60, 'eval_judge_runtime': {}}
    run = await run_eval(EvalSession([question]), question.knowledge_base_id, question_set=[question],
        runtime_settings_override=runtime, rag_engine=FakeEvalRagEngine([[candidate]]),
        run_generation=True, quality_config={}, baseline_selection='none')
    assert run.detail['quality']['status'] != 'passed'
    assert run.detail['questions'][0]['quality']['status'] == 'failed'
    assert run.detail['quality']['pass_rate'] == 0

@pytest.mark.asyncio
async def test_legacy_run_listing_cannot_bypass_source_authorization(monkeypatch):
    from app.api.v1.eval import list_eval_runs
    from fastapi import HTTPException
    import uuid
    task_id = uuid.uuid4()
    row = SimpleNamespace(config={'evaluation_task_id': str(task_id)})
    task = SimpleNamespace(config={'cases': [{'source_sample_id': str(uuid.uuid4())}]})
    db = SimpleNamespace(scalars=AsyncMock(return_value=[row]), get=AsyncMock(return_value=task))
    monkeypatch.setattr('app.api.v1.eval.require_kb_permission', AsyncMock())
    monkeypatch.setattr('app.services.evaluation_operations_service.validate_source_cases',
                        AsyncMock(side_effect=HTTPException(403, 'source revoked')))
    assert await list_eval_runs(uuid.uuid4(), SimpleNamespace(is_demo=False), db) == []

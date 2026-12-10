"""验收真实入口和真实账本接线；模型响应为本地确定性测试替身。"""
import json
import os
import uuid
import asyncio
import httpx
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.services.evaluation_platform_service import public_runtime


def test_nested_judge_and_fallback_credentials_never_freeze():
    runtime = {"llm_model": "candidate", "eval_judge_runtime": {"llm_model": "judge", "llm_api_key": "secret"},
               "llm_fallback": {"api_key": "secret", "routes": [{"authorization": "secret", "id": "visible"}]}}
    frozen = public_runtime(runtime)
    assert "secret" not in json.dumps(frozen)
    assert frozen["eval_judge_runtime"]["llm_model"] == "judge"
    assert frozen["llm_fallback"]["routes"] == [{"id": "visible"}]


@pytest.mark.asyncio
async def test_runner_default_and_failed_preflight_never_execute(monkeypatch):
    from scripts import acceptance_runner as runner
    execute = AsyncMock(side_effect=AssertionError("must not execute"))
    monkeypatch.setattr(runner, "ingest_synthetic", execute)
    monkeypatch.setattr(runner, "preflight", AsyncMock(return_value={"status": "ready", "provider_calls": 0}))
    result = await runner.run(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    assert result == {"status": "ready", "provider_calls": 0}
    monkeypatch.setattr(runner, "preflight", AsyncMock(return_value={"status": "blocked", "provider_calls": 0}))
    assert (await runner.run(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), True))["status"] == "blocked"
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_database_judge_resolves_approved_identity_and_preserves_legacy(monkeypatch):
    from types import SimpleNamespace
    from app.services import eval_service as service, provider_connection_service as connections, model_price_service as prices
    route = {"llm_connection_id": str(uuid.uuid4()), "provider_connection_id": str(uuid.uuid4()),
             "llm_provider": "openai", "llm_base_url": "https://test.invalid", "llm_api_key": "synthetic"}
    monkeypatch.setattr(service.settings, "eval_judge_connection_id", route["llm_connection_id"])
    monkeypatch.setattr(service.settings, "eval_judge_model", "judge-model")
    monkeypatch.setattr(connections, "require_ready_provider_connection", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(connections, "resolve_connection_runtime", lambda *args: route)
    monkeypatch.setattr(prices, "get_approved_quote", AsyncMock(return_value=object()))
    async def attach(db, runtime, **kw): runtime["approved_price_quotes"] = {"quote": {"id": "price"}}
    monkeypatch.setattr(prices, "attach_approved_quote", attach)
    resolved = await service.attach_judge_runtime(object(), {"workspace_id": "workspace", "llm_model": "candidate"})
    judge = service.independent_judge_runtime(resolved)
    assert judge["llm_connection_id"] == route["llm_connection_id"]
    assert judge["workspace_id"] == "workspace"
    assert judge["llm_model"] == "judge-model"
    assert judge["provider_resilience_enabled"] is True
    assert judge["provider_retry_attempts"] == service.settings.eval_judge_retry_attempts
    assert judge["provider_retry_after_max_seconds"] == 120
    with pytest.raises(RuntimeError, match="connection_unresolved"):
        service.independent_judge_runtime({})
    monkeypatch.setattr(service.settings, "eval_judge_connection_id", "")
    unchanged = {"llm_model": "candidate"}
    assert await service.attach_judge_runtime(object(), unchanged) is unchanged


def test_frozen_execution_identity_rejects_route_price_prompt_and_tool_drift(monkeypatch):
    from copy import deepcopy
    from types import SimpleNamespace
    from app.services.evaluation_platform_service import execution_identity, validate_execution_identity
    from app.evaluation import provenance
    route = {"llm_provider": "openai", "llm_model": "gpt-judge", "llm_connection_id": "judge",
             "approved_price_quotes": {"judge:llm:gpt-judge": {"id": "approved-price", "input_price": 1}}}
    runtime = {"llm_model": "glm-candidate", "llm_connection_id": "candidate",
               "approved_price_quotes": {"candidate:llm:glm-candidate": {"id": "candidate-price", "input_price": 1}},
               "eval_judge_runtime": route}
    task = SimpleNamespace(config={**execution_identity(runtime), "run_generation": True})
    for target, key, value in (("candidate", "llm_connection_id", "another-candidate"),
                               ("judge", "llm_connection_id", "another-judge"),
                               ("candidate", "price", "another-candidate-price"),
                               ("judge", "price", "another-judge-price")):
        changed = deepcopy(runtime)
        selected = changed if target == "candidate" else changed["eval_judge_runtime"]
        if key == "price":
            next(iter(selected["approved_price_quotes"].values()))["id"] = value
        else:
            selected[key] = value
        with pytest.raises(RuntimeError, match="configuration_changed"):
            validate_execution_identity(task, changed)
    for symbol in ("prompt_manifest", "tool_schema_identity"):
        with monkeypatch.context() as patch:
            patch.setattr(provenance, symbol, lambda: {"changed": True})
            with pytest.raises(RuntimeError, match="execution_revision_changed"):
                validate_execution_identity(task, runtime)


@pytest.mark.asyncio
async def test_real_pg_runner_workers_ledger_and_sandbox_share_scope(monkeypatch, tmp_path):
    url = os.getenv("TEST_ACCEPTANCE_DATABASE_URL", "")
    if not url or "test" not in url.rsplit("/", 1)[-1]:
        pytest.skip("disposable TEST_ACCEPTANCE_DATABASE_URL required")
    redis_url = os.getenv('TEST_ACCEPTANCE_REDIS_URL', '')
    if not redis_url:
        pytest.skip('disposable TEST_ACCEPTANCE_REDIS_URL required for API/queue integration')
    from app import db as dbmodule
    from app.config import settings
    from app.models.user import User
    from app.models.workspace import Workspace, WorkspaceMember, WorkspaceAiPolicy
    from app.models.knowledge_base import KnowledgeBase
    from app.models.permission import Permission
    from app.models.provider_connection import ProviderConnection
    from app.models.model_price import ModelPriceQuote
    from app.models.model_cost import ModelCostEntry
    from app.models.setting import AppSetting
    from app.models.acceptance_budget import WorkspaceAcceptanceBudget
    from app.models.evaluation_platform import EvaluationTask
    from app.services.settings_service import default_settings
    from app.providers import registry
    from app.providers.base import report_call_usage, report_stream_usage
    from app.providers.dev import DevEmbedding, DevLLM
    from app.worker import evaluation, tasks
    from app.worker import queue, settings as ingest_settings
    from app.main import app
    from app.db import get_db
    from app.security import hash_password
    from arq.connections import create_pool, RedisSettings
    from arq.worker import create_worker
    from scripts import acceptance_runner as runner, acceptance_preflight

    class LocalLLM(DevLLM):
        async def generate(self, messages, **kwargs):
            result = await super().generate(messages, **kwargs)
            result.token_in, result.token_out = 12, 8
            return result
        async def stream(self, messages, **kwargs):
            async for piece in super().stream(messages, **kwargs):
                yield piece
            report_stream_usage(token_in=12, token_out=8)

    class LocalEmbedding(DevEmbedding):
        async def embed(self, texts):
            result = await super().embed(texts)
            report_call_usage(token_in=12)
            return result

    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    for module in (dbmodule, runner, acceptance_preflight, evaluation, tasks, ingest_settings):
        monkeypatch.setattr(module, "SessionLocal", sessions)
    monkeypatch.setattr(settings, "debug", True)
    monkeypatch.setattr(settings, "upload_dir", str(tmp_path / "uploads"))
    monkeypatch.setattr(settings, "eval_max_cost_usd", 5.0)
    monkeypatch.setattr(settings, "eval_judge_model", "gpt-judge")
    monkeypatch.setattr(settings, 'release_image_digest', 'sha256:' + 'a' * 64)
    monkeypatch.setattr(settings, 'release_source_tree_sha256', 'b' * 64)
    monkeypatch.setattr(settings, 'redis_url', redis_url)
    monkeypatch.setattr(settings, 'clamav_enabled', False)
    monkeypatch.setattr(settings, 'metrics_enabled', False)
    monkeypatch.setattr(settings, 'demo_bootstrap_enabled', False)
    monkeypatch.setattr(settings, 'jwt_secret', 'acceptance-test-secret-at-least-32-bytes')
    monkeypatch.setattr(registry, "_raw_llm", lambda *args, **kw: LocalLLM())
    monkeypatch.setattr(registry, "_build_embedding_provider", lambda **kw: LocalEmbedding(dim=kw["embedding_dim"]))
    workers, consumer_tasks, client, pool = [], [], None, None
    old_overrides = dict(app.dependency_overrides)
    async def database():
        async with sessions() as db:
            yield db
    app.dependency_overrides[get_db] = database
    try:
        async with sessions() as db:
            user = User(email=f"acceptance-{uuid.uuid4()}@example.com", hashed_password=hash_password('acceptance-test-password'), role="admin", daily_budget_override=5)
            db.add(user)
            await db.flush()
            ws = Workspace(name="acceptance runner test", owner_id=user.id, workspace_type="evaluation")
            db.add(ws)
            await db.flush()
            kb = KnowledgeBase(name="acceptance synthetic", workspace_id=ws.id)
            db.add(kb)
            await db.flush()
            db.add_all([WorkspaceMember(workspace_id=ws.id, user_id=user.id, role="owner"),
                        WorkspaceAiPolicy(workspace_id=ws.id),
                        Permission(knowledge_base_id=kb.id, user_id=user.id, level="owner", can_consume_ai=True),
                        WorkspaceAcceptanceBudget(workspace_id=ws.id, cap_usd=Decimal("5"))])
            routes = []
            for model, capability in (("glm-candidate", "llm"), ("synthetic-embedding", "embedding"), ("gpt-judge", "llm")):
                conn = ProviderConnection(name=str(uuid.uuid4()), kind="openai_compatible", base_url="https://synthetic.invalid", capabilities=[capability], status="ready", credential_source="none")
                db.add(conn)
                await db.flush()
                quote = ModelPriceQuote(provider_connection_id=conn.id, model=model, capability=capability,
                                        billing_mode="per_token", source_type="manual", fingerprint=uuid.uuid4().hex,
                                        status="approved", input_price_usd=Decimal("1"), output_price_usd=Decimal("1"), cost_basis="provider_price")
                db.add(quote)
                routes.append(conn.id)
            global_settings = {**default_settings(), "llm_connection_id": str(routes[0]), "llm_model": "glm-candidate",
                               "embedding_connection_id": str(routes[1]), "embedding_model": "synthetic-embedding",
                               "parser_profile": "fast", "enable_vision_fallback": False, "enable_agentic": False,
                               "enable_query_rewrite": False, "enable_verifier": False, "rerank_provider": "none"}
            for key in ("llm_api_key", "embedding_api_key", "rerank_api_key"):
                global_settings.pop(key, None)
            existing = await db.scalar(select(AppSetting).where(AppSetting.key == "global"))
            if existing:
                existing.value = global_settings
            else:
                db.add(AppSetting(key="global", value=global_settings))
            await db.commit()
            ids = ws.id, user.id, kb.id
            monkeypatch.setattr(settings, "eval_judge_connection_id", str(routes[2]))
            email = user.email
        pool = await create_pool(RedisSettings.from_dsn(redis_url))
        monkeypatch.setattr(queue, '_pool', pool)
        for worker_settings in (ingest_settings.WorkerSettings, evaluation.WorkerSettings):
            worker = create_worker(worker_settings, redis_pool=pool, handle_signals=False)
            workers.append(worker)
            consumer_tasks.append(asyncio.create_task(worker.async_run()))
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test/api/v1/')
        api = runner.AcceptanceAPI(client, timeout_seconds=120)
        await api.login(email, 'acceptance-test-password')
        report = {}
        await runner.run(*ids, execute=True, report=report, api=api)
        assert report["status"] in {"passed", "quality_failed"}, report
        assert [stage["kind"] for stage in report["stages"]] == ["ingest", "pilot", "rag", "agent_contract"]
        assert len(report["stages"][2]["results"]) == 7
        assert len(report["stages"][3]["results"]) == 68
        assert report["ledger"]["calls"] > 4
        assert report["ledger"]["attribution"] == "verified"
        assert Decimal(report["ledger"]["total_usd"]) < 5
        async with sessions() as db:
            costs = list(await db.scalars(select(ModelCostEntry).where(ModelCostEntry.workspace_id == ids[0])))
            assert {c.user_id for c in costs} == {ids[1]}
            assert {c.provider_connection_id for c in costs} == set(routes)
            assert all(c.price_quote_id is not None and c.status == "settled" for c in costs)
            queued = list(await db.scalars(select(EvaluationTask).where(EvaluationTask.workspace_id == ids[0])))
            assert all(t.config["acceptance_mode"] for t in queued)
            assert all("llm_api_key" not in json.dumps(t.config) for t in queued)
        before = report["ledger"]["calls"]
        replay = await runner.run(*ids, execute=True, api=api)
        assert replay["ledger"]["calls"] == before
        with monkeypatch.context() as changed:
            changed.setattr(settings, "git_sha", "changed-release")
            with pytest.raises(RuntimeError, match="execution_revision_changed"):
                await runner.execute_task(ids[1], uuid.UUID(report["stages"][3]["version_id"]),
                                          f"acceptance:{report['suite_hash']}:agent_contract", api=api)
            assert (await runner.ledger_snapshot(*ids[:2]))["calls"] == before
        from app.schemas.evaluation_platform import TaskInput
        from app.services.evaluation_platform_service import submit_task
        async with sessions() as db:
            actual_user = await db.get(User, ids[1])
            revoked = await submit_task(db, actual_user, TaskInput(
                dataset_version_id=uuid.UUID(report["stages"][2]["version_id"]),
                max_cost_usd=5, run_generation=True), "revoked:" + str(uuid.uuid4()))
            revoked_id = revoked.id
            actual_user.is_active = False
            await db.commit()
        await evaluation.run_evaluation({}, str(revoked_id))
        async with sessions() as db:
            stopped = await db.get(EvaluationTask, revoked_id)
            assert stopped.status == "failed" and stopped.error == "evaluation_actor_inactive"
            assert (await runner.ledger_snapshot(*ids[:2]))["calls"] == before
            actual_user = await db.get(User, ids[1])
            actual_user.is_active = True
            await db.commit()
        monkeypatch.setattr(runner, "ACCEPTANCE_WORKSPACE_ID", uuid.uuid4())
        prepared = await runner.prepare_workspace(ids[1])
        assert await runner.prepare_workspace(ids[1]) == prepared
        assert prepared["provider_calls"] == 0
        performance = await runner.prepare_workspace(ids[1], 'performance', 'performance-test-password')
        assert uuid.UUID(performance['workspace_id']) == uuid.uuid5(uuid.UUID(prepared['workspace_id']), 'performance-v1')
        assert performance['purpose'] == 'performance' and performance['max_total_usd'] == 10
        assert performance['workspace_role'] == 'viewer' and performance['knowledge_base_permission'] == 'read'
        assert await runner.prepare_workspace(ids[1], 'performance', 'performance-test-password') == performance
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test/api/v1/') as load_client:
            load_api = runner.AcceptanceAPI(load_client)
            await load_api.login(performance['email'], 'performance-test-password')
            await load_api.require_user(uuid.UUID(performance['user_id']))
            denied = await load_client.post(f"knowledge-bases/{performance['knowledge_base_id']}/documents",
                                           files={'file': ('denied.md', b'# denied upload', 'text/markdown')})
            assert denied.status_code == 403
        from app.services.acceptance_runtime_service import validate_acceptance_runtime
        async with sessions() as db:
            load_id, load_kb = uuid.UUID(performance['user_id']), uuid.UUID(performance['knowledge_base_id'])
            perf_runtime = await acceptance_preflight.scoped_runtime(db, uuid.UUID(performance['workspace_id']), load_id, load_kb, 'performance')
            assert 'eval_judge_runtime' not in perf_runtime
            perf_budget = await validate_acceptance_runtime(db, await db.get(KnowledgeBase, load_kb),
                                                          await db.get(User, load_id), perf_runtime, 'performance')
            assert perf_budget['purpose'] == 'performance' and perf_budget['calls'] == 0
        (tmp_path / "engineering-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2))
        # Existing asynchronous callers start with the legacy candidate runtime,
        # resolve the configured DB Judge themselves, and preserve its identity.
        from types import SimpleNamespace
        from app.models.evaluation_platform import EvalDatasetVersion
        from app.observability.cost_context import CostAttribution, set_cost_attribution, reset_cost_attribution
        from app.services.settings_service import get_effective_settings
        from app.services.eval_service import run_eval
        from app.services.quality_sample_service import sample_answer_quality
        async with sessions() as db:
            candidate_runtime = await get_effective_settings(db)
            assert "eval_judge_runtime" not in candidate_runtime
            sample = await sample_answer_quality(db, force=True)
            assert sample["status"] == "completed" and sample["sampled"] == 0
            version = await db.get(EvalDatasetVersion, uuid.UUID(report["stages"][2]["version_id"]))
            case = version.cases[0]
            question = SimpleNamespace(id=uuid.uuid4(), knowledge_base_id=ids[2],
                                       expected_doc_id=None, expected_chunk_ids=None, scoring_rubric=None,
                                       **{key: case[key] for key in ("case_id", "question", "question_type", "expected_answer", "evidence_anchors")})
            token = set_cost_attribution(CostAttribution(workspace_id=ids[0], user_id=ids[1],
                                                       request_id="legacy-caller-test", logical_request_key="legacy:" + str(uuid.uuid4())))
            try:
                legacy = await run_eval(db, ids[2], question_set=[question], run_generation=True,
                                        strict_judge=True, baseline_selection="none", runtime_settings_override=candidate_runtime)
            finally:
                reset_cost_attribution(token)
            assert legacy.judge_model == "gpt-judge"
            assert legacy.judge_provider == "openai"
    finally:
        for task in consumer_tasks:
            task.cancel()
        await asyncio.gather(*consumer_tasks, return_exceptions=True)
        for worker in workers:
            await worker.close()
        if client is not None:
            await client.aclose()
        if pool is not None:
            await pool.aclose()
        app.dependency_overrides = old_overrides
        await engine.dispose()


def test_knowledge_timeout_is_environment_owned_and_changes_frozen_identity(monkeypatch):
    from app.config import settings
    from app.services.settings_service import _with_runtime_secrets
    from app.services.evaluation_platform_service import execution_identity, validate_execution_identity
    from types import SimpleNamespace

    stored = {"llm_model": "fixture", "agent_knowledge_timeout_seconds": 9999}
    monkeypatch.setattr(settings, "agent_knowledge_timeout_seconds", 180)
    runtime = _with_runtime_secrets(stored)
    assert runtime["agent_knowledge_timeout_seconds"] == 180
    task = SimpleNamespace(config={**execution_identity(runtime, run_generation=False),
                                   "run_generation": False})
    monkeypatch.setattr(settings, "agent_knowledge_timeout_seconds", 15)
    changed = _with_runtime_secrets(stored)
    assert changed["agent_knowledge_timeout_seconds"] == 15
    with pytest.raises(RuntimeError, match="configuration_changed"):
        validate_execution_identity(task, changed)

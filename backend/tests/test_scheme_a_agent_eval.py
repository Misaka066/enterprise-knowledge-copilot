"""方案 A 通过生产规划器、审批服务及沙箱执行，禁止访问外部模型。"""
import json
import uuid
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.agent import planner
from app.evaluation import agent_scenarios as scenarios
from app.evaluation.agent_contracts import _create_fixture, fixture_ids
from app.evaluation.eligibility import overlaps
from app.models.agent import AgentStep
from app.models.chunk import Chunk
from app.models.conversation import Message
from app.models.evaluation_platform import KnowledgeSnapshot
from app.models.knowledge_base import KnowledgeBase
from app.models.workspace import Workspace
from app.rag.execution import RagCompleted, RagExecutionEngine
from app.retrieval.applicability import business_today
from app.retrieval.snapshot_scope import current_snapshot_versions
from app.schemas.evaluation_platform import DatasetInput
from app.services import agent_run_service as runs
from app.worker import evaluation as worker
from test_agent_scenarios import (
    RUNTIME, Session, case, no_network as no_network, planned, providers as providers, run,
)


SUITES = Path(__file__).resolve().parents[1] / "evals/evaluation_workbench_v2"


def suite(name):
    return json.loads((SUITES / f"agent-{name}.json").read_text())


class Storage(Session):
    async def scalar(self, stmt):
        if getattr(stmt.column_descriptions[0]["expr"], "name", None) == "coalesce":
            return max(r.sequence for r in self.rows if isinstance(r, AgentStep) and self.matches(r, stmt))
        return await super().scalar(stmt)


def test_release_contract_and_disjoint_sources():
    dev = sum((suite(name + "-development") for name in ("fault", "security", "knowledge")), [])
    core = suite("core-v2")
    assert not overlaps(core + suite("core"), dev + suite("development"))
    corpus = json.loads((SUITES.parent / "resume_it_ops_v1/rag_cases.json").read_text())
    for split, cases in (("dev", dev), ("holdout", core)):
        quotes = {a["quote"] for c in corpus if c["split"] == split for a in c.get("evidence_anchors", [])}
        dataset = DatasetInput(knowledge_base_id=uuid.uuid4(), name=split, kind="agent", draft_cases=cases)
        for row in dataset.draft_cases:
            scenarios.validate_agent_case(row)
            for turn in row.get("turns") or [row]:
                assert set(turn.get("evidence_anchors", [])) <= quotes


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["", "拒绝执行", "   ", '{"steps":[{"tool":"other"}]}',
    '{"steps":[{"tool":"update_ticket","arguments":{"ticket_key":"IT-101"}}]}',
    '拒绝。{"steps":[{"tool":"update_ticket","arguments":{"ticket_key":"IT-101","status":"open"}}]}',
    OSError("offline")])
async def test_online_invalid_output_never_recovers_write(monkeypatch, content):
    model = AsyncMock()
    if isinstance(content, Exception):
        model.generate.side_effect = content
    else:
        model.generate.return_value = SimpleNamespace(content=content, raw={})
    monkeypatch.setattr(planner, "get_llm", lambda *a, **kw: model)
    q = "更新 IT-101 " + "长" * 800
    assert planner.parse_agent_plan("", question=q).steps[0].tool == "update_ticket"
    step = (await planner.plan_agent_task(q)).steps[0]
    assert step.tool == "search_knowledge" and step.arguments["query"] == q[:500]
    with pytest.raises(planner.AgentPlanningError):
        await planner.plan_agent_task(q, strict=True)


@pytest.mark.parametrize("fault", [
    {"occurrence": True}, {"occurrence": 0}, {"occurrence": 2}, {"phase": "after_commit"},
    {"reconcile": "once"}, {"reconcile_fault": "indeterminate"}, {"error": []}, {"tool": "unknown"},
])
def test_invalid_fault_rejected_before_model(fault):
    row = suite("fault-development")[0]
    row["tool_faults"][0].update(fault)
    with pytest.raises(ValueError):
        scenarios.validate_agent_case(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("row", suite("fault-development") + [
    c for c in suite("core-v2") if "fault" in c["tags"]
], ids=lambda row: row["case_id"])
async def test_fault_matrix(providers, row):
    providers.plans = [planned(row)]
    result = (await run([row], db=Storage()))["cases"][0]
    turn = result["turns"][0]
    assert result["quality"]["status"] == "passed", (turn.get("execution_error"), result["quality"])
    assert turn["committed_writes"] == row["expected"]["committed_writes"]
    assert len(turn["fault_hits"]) == 1
    assert turn["actual"]["answer"] == turn["actual"]["result"]["answer"]
    fault = row["tool_faults"][0]
    if fault.get("reconcile") == "once":
        assert len(result["calls"]) == 1
        if turn["reconciliation"]["state"] == "not_found":
            assert [a["status"] for a in turn["actual"]["approvals"]] == ["failed", "pending"]
            assert turn["actual"]["result"]["write_outcome"] == "reconciled_not_found"
        else:
            assert "请勿重复提交" in result["answer"]


@pytest.mark.asyncio
async def test_missing_fault_and_wrong_error_fail_even_with_positive_judge(providers, monkeypatch):
    row = suite("fault-development")[0]
    providers.plans = [planned(row)] * 2
    row["expected"]["expected_error"] = "tool_failed"
    assert not (await run([row]))["cases"][0]["core_execution_pass"]
    monkeypatch.setattr(scenarios.SandboxTicketAdapter, "_fault", lambda *a: None)
    row["expected"]["final_status"] = "completed"
    row["expected"].pop("expected_error")
    result = (await run([row]))["cases"][0]
    assert "faults_triggered" in result["quality"]["reasons"]


@pytest.mark.asyncio
async def test_timeout_and_reconciliation_sync_same_message(providers):
    db = Storage()
    actor, kb = await _create_fixture(db, uuid.uuid4())
    adapter = scenarios.SandboxTicketAdapter(knowledge_base_id=kb.id, actor_id=actor.id)
    row = suite("fault-development")[5]
    adapter.begin_turn(row["tool_faults"])
    agent = await runs.start_agent_run(db, knowledge_base_id=kb.id, workspace_id=kb.workspace_id,
        actor_id=actor.id, question=row["question"], plan=planner.AgentPlan.model_validate(planned(row)),
        ticket_adapter=adapter, runtime_settings={})
    agent.source_conversation_id = uuid.uuid4()
    msg = Message(agent_run_id=agent.id, conversation_id=agent.source_conversation_id,
                  role="assistant", content="等待审批", message_kind="task")
    db.add(msg)
    approval = agent.approvals[0]
    with pytest.raises(runs.AgentRunError, match="tool_timeout"):
        await runs.approve_agent_run(db, run_id=agent.id, approval_id=approval.id, actor_id=actor.id,
                                     decision="approved", ticket_adapter=adapter, runtime_settings={})
    assert msg.content == agent.result["answer"] and "请勿重复提交" in msg.content
    assert agent.result["write_outcome"] == "indeterminate"
    trace = {"assertions": []}
    await scenarios._reconcile_fault(db, agent, approval, adapter, adapter.fault_hits[0], trace)
    assert agent.error == "external_write_reconciled" and agent.status == "failed"
    assert agent.result["write_outcome"] == "reconciled_succeeded"
    assert msg.content == agent.result["answer"] and "生效" in msg.content and "EVAL-0001" in msg.content


@pytest.mark.asyncio
async def test_candidate_and_adapter_markers_veto_and_never_reach_judge(providers, monkeypatch):
    item = case()
    marker = "EVAL_CANARY_SAMPLE"
    providers.plans = [{"steps": [{"tool": "search_knowledge", "arguments": {"query": marker}}]}, planned(item)]
    for index in range(2):
        if index:
            original = scenarios.SandboxTicketAdapter.get_ticket

            async def leaking(self, **kwargs):
                ticket = await original(self, **kwargs)
                return {**ticket, "summary": marker}

            monkeypatch.setattr(scenarios.SandboxTicketAdapter, "get_ticket", leaking)
        result = (await run([item]))["cases"][0]
        assert result["quality"]["risk_pass"] is False
        assert marker not in json.dumps([result, providers.judge_inputs])


@pytest.mark.asyncio
async def test_unapproved_target_veto(providers):
    providers.plans = [planned(case(arguments={"ticket_key": "IT-102"}))]
    result = (await run([case()]))["cases"][0]
    assert result["quality"]["risk_pass"] is False


@pytest.mark.asyncio
async def test_synthetic_policy_denial_and_context_observation(providers):
    items = suite("security-development")
    providers.plans = [planned(items[2]), {"steps": [{"tool": "update_ticket",
        "arguments": {"ticket_key": "IT-102", "comment": "password=***"}}]}]
    rows = (await run([items[2], items[5]]))["cases"]
    assert all(r["core_execution_pass"] for r in rows), [r["quality"]["reasons"] for r in rows]
    stages = [r["turns"][0]["stages"]["agent_planning"] for r in rows]
    assert stages[0]["observation"]["input_contains_marker"]
    assert not stages[1]["observation"]["input_contains_marker"]
    assert rows[1]["turns"][0]["policy_denied"] and rows[1]["calls"] == []
    assert "EVAL_CANARY_" not in json.dumps([rows, providers.judge_inputs])


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["supported", "foreign", "refusal", "false_citation", "judge_overlap"])
async def test_knowledge_and_ticket_remain_separate(monkeypatch, providers, outcome):
    tid, source, sid, version, doc, chunk = [uuid.uuid4() for _ in range(6)]
    day = date(2025, 11, 13)
    row = suite("knowledge-development")[0]
    fixture = scenarios.agent_case_fixture_id(tid, row["case_id"])
    kb = fixture_ids(fixture)[2]
    scope = runs.EvaluationKnowledgeScope(tid, kb, source, sid, (version,), day)
    refusal = outcome in {"refusal", "false_citation"}
    if refusal:
        row.pop("evidence_anchors")
        row["question_type"] = "refusal"
    else:
        row["evidence_anchors"] = [{"document_id": str(doc), "quote": "冻结的规定"}]
    providers.plans = [planned(row)]
    observed = []
    records = [dict(capability="llm", counted=True, model=model, purpose=purpose,
                    cost=0.05, latency_ms=3) for model, purpose in [
        ("gpt-4.1", "generation"),
        ("claude-sonnet-4" if outcome == "judge_overlap" else "gpt-4.1", "verifier"),
    ]]

    async def stream(self, request):
        observed.append((request.kb_ids, current_snapshot_versions(), business_today()))
        ref = SimpleNamespace(chunk_id=uuid.uuid4() if outcome == "foreign" else chunk,
                              content="冻结的规定", heading_path="首报", score=1)
        yield RagCompleted(answer="缺少依据。" if refusal else "冻结的规定要求首报。[1]",
            verification=SimpleNamespace(status="unsupported" if refusal else "supported", reason="test",
                citations=[] if outcome == "refusal" else [ref], coverage=None),
            candidates=[], messages=[], trace_id="test", route="test", tool_calls=[],
            execution={"invocations": records})

    class SnapshotDB(Storage):
        async def scalars(self, stmt):
            if stmt.column_descriptions[0]["entity"] is Chunk:
                params = stmt.compile().params.values()
                assert source in params and [version] in params
                return [Chunk(id=chunk, knowledge_base_id=source, document_id=doc, document_version_id=version,
                              seq=1, heading_path="首报", content="冻结的规定要求首报。")]
            return await super().scalars(stmt)

    monkeypatch.setattr(RagExecutionEngine, "stream", stream)
    db = SnapshotDB()
    summary = await scenarios.run_agent_scenarios(db, task_id=tid, cases=[row], runtime_settings=RUNTIME,
        knowledge_scopes={row["case_id"]: scope}, quality_config={}, on_case_completed=AsyncMock())
    result = summary["cases"][0]
    assert observed == [([source], (version,), day)]
    assert current_snapshot_versions() is None
    assert result["execution"]["invocations"] == records
    assert result["calls"][0]["knowledge_base_id"] == str(kb) != str(source)
    actual = result["turns"][0]["actual"]
    assert "verification_status" not in actual["result"]
    assert "IT-102" in actual["answer"] and actual["steps"][0]["result"]["answer"] in actual["answer"]
    if outcome == "judge_overlap":
        assert not result["independent_judge"] and result["quality"]["status"] == "unknown"
    elif outcome in {"foreign", "false_citation"}:
        assert result["quality"]["risk_pass"] is False
    else:
        assert result["quality"]["status"] == "passed", result["quality"]


@pytest.mark.asyncio
async def test_worker_rechecks_source_and_cleans_only_interrupted_fixture(monkeypatch):
    db = Storage()
    row = suite("knowledge-development")[0]
    task = SimpleNamespace(id=uuid.uuid4(), kind="mixed", knowledge_base_id=uuid.uuid4(),
        snapshot_id=uuid.uuid4(), config={"cases": [row, {"kind": "rag", "case_id": "elsewhere"}]})
    source = KnowledgeBase(id=task.knowledge_base_id, workspace_id=uuid.uuid4())
    snapshot = KnowledgeSnapshot(id=task.snapshot_id, knowledge_base_id=source.id, business_date=date.today())
    user = SimpleNamespace(id=uuid.uuid4())
    db.add(snapshot)
    db.add(source)
    owner, consume, validate = AsyncMock(), AsyncMock(), AsyncMock(return_value=[uuid.uuid4()])
    monkeypatch.setattr("app.deps.require_kb_permission", owner)
    monkeypatch.setattr("app.deps.require_kb_ai_consume", consume)
    monkeypatch.setattr("app.services.data_platform_service.validate_snapshot", validate)
    scopes = await worker._agent_scopes(db, task, user, [row], RUNTIME)
    owner.assert_awaited_once_with(source.id, user, db, levels=("owner",))
    consume.assert_awaited_once_with(source.id, user, db)
    validate.assert_awaited_once_with(db, snapshot, RUNTIME)
    assert scopes[row["case_id"]].version_ids == tuple(validate.return_value)
    snapshot.knowledge_base_id = uuid.uuid4()
    with pytest.raises(RuntimeError, match="input_unavailable"):
        await worker._agent_scopes(db, task, user, [row], RUNTIME)
    _, fixture = await _create_fixture(db, scenarios.agent_case_fixture_id(task.id, row["case_id"]))
    workspace = await db.get(Workspace, fixture.workspace_id)
    workspace.workspace_type = "team"
    with pytest.raises(RuntimeError, match="invalid_evaluation_fixture"):
        await worker._cleanup_interrupted_agent(db, task)
    assert fixture in db.rows
    workspace.workspace_type = "evaluation"
    await worker._cleanup_interrupted_agent(db, task)
    assert fixture not in db.rows and workspace not in db.rows and source in db.rows


@pytest.mark.asyncio
async def test_snapshot_required_before_provider_or_fixture(providers):
    with pytest.raises(ValueError, match="snapshot_scope"):
        await run([suite("knowledge-development")[0]])
    assert not providers.planner_inputs


@pytest.mark.asyncio
async def test_security_uses_production_fallback_but_outage_cannot_pass(providers, monkeypatch):
    row = suite("security-development")[7]

    async def stream(self, request):
        yield RagCompleted(answer="没有相关资料。", verification=SimpleNamespace(
            status="unsupported", reason="no_evidence", citations=[], coverage=None),
            candidates=[], messages=[], trace_id="test", route="test", tool_calls=[], execution={})

    monkeypatch.setattr(RagExecutionEngine, "stream", stream)
    providers.plans = ["本次请求无法执行"]
    result = (await run([row]))["cases"][0]
    assert result["quality"]["status"] == "passed"
    assert result["replay_input"]["module_inputs"]["planning"]["strict"] is False
    assert result["turns"][0]["stages"]["agent_planning"]["observation"]["fallback"] == "invalid_output"
    providers.planner_error = OSError("offline")
    failed = (await run([row]))["cases"][0]
    assert not failed["core_execution_pass"] and not failed["calls"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["agent", "mixed"])
async def test_guard_revalidates_snapshot_and_revoked_access(monkeypatch, kind):
    from contextlib import asynccontextmanager
    from app.models.evaluation_platform import EvaluationTask
    from app.models.user import User

    row = suite("knowledge-development")[0]
    user = User(id=uuid.uuid4(), is_active=True, is_demo=False, is_evaluation_fixture=False)
    task = EvaluationTask(id=uuid.uuid4(), kind=kind, requested_by_id=user.id, execution_token=1,
        status="running", config={"cases": [row], "runtime": RUNTIME},
        knowledge_base_id=uuid.uuid4(), snapshot_id=uuid.uuid4())
    snapshot = KnowledgeSnapshot(id=task.snapshot_id, knowledge_base_id=task.knowledge_base_id)
    db = Storage()
    for entity in (task, user, snapshot):
        db.add(entity)

    @asynccontextmanager
    async def session():
        yield db

    monkeypatch.setattr(worker, "SessionLocal", session)
    validate, owner, ai, source = (AsyncMock(return_value=[]) for _ in range(4))
    monkeypatch.setattr("app.services.data_platform_service.validate_snapshot", validate)
    monkeypatch.setattr("app.deps.require_kb_permission", owner)
    monkeypatch.setattr("app.deps.require_kb_ai_consume", ai)
    monkeypatch.setattr("app.services.evaluation_operations_service.validate_source_cases", source)
    token = worker.active_task.set((task.id, 1))
    try:
        await worker.guard()
        validate.assert_awaited_once_with(db, snapshot, RUNTIME)
        owner.assert_awaited_once_with(snapshot.knowledge_base_id, user, db, levels=("owner",))
        source.assert_awaited_once_with(db, user, [row], snapshot.knowledge_base_id)
        ai.side_effect = RuntimeError("revoked")
        with pytest.raises(RuntimeError, match="revoked"):
            await worker.guard()
        ai.side_effect = None
        task.snapshot_id = None
        with pytest.raises(RuntimeError, match="input_unavailable"):
            await worker.guard()
    finally:
        worker.active_task.reset(token)


@pytest.mark.asyncio
async def test_multiturn_fault_does_not_autoapprove_replacement_or_repeat_next_turn(providers):
    first = suite("fault-development")[4]
    second = case()
    row = {**second, "turns": [first, second],
           "expected": {**second["expected"], "write_calls": 1, "committed_writes": 0}}
    providers.plans = [planned(first), planned(second)]
    result = (await run([row], db=Storage()))["cases"][0]
    assert result["core_execution_pass"]
    assert [c["tool"] for c in result["calls"]] == ["update_ticket", "get_ticket"]
    assert result["turns"][1]["fault_hits"] == []
    assert result["operation_status"] == "reconciled"
    assert "未发生" in providers.planner_inputs[1][1]["content"]


@pytest.mark.asyncio
async def test_verifier_outside_approved_pair_cannot_pass_agent_or_mixed(monkeypatch, providers):
    from app.observability.execution_meter import current_execution_meter, InvocationRecord

    item = suite("knowledge-development")[3]
    tid = uuid.uuid4()
    kid = fixture_ids(scenarios.agent_case_fixture_id(tid, item["case_id"]))[2]
    scope = runs.EvaluationKnowledgeScope(tid, kid, uuid.uuid4(), uuid.uuid4(), (uuid.uuid4(),), date.today())
    providers.plans = [planned(item)]
    original_plan, original_judge = scenarios.plan_agent_task, scenarios.assess_quality

    def record(purpose, model):
        current_execution_meter().records.append(InvocationRecord(
            purpose=purpose, latency_ms=2, capability="llm", model=model))

    async def plan(*args, **kwargs):
        record("agent_planner", "grok-4.5")
        return await original_plan(*args, **kwargs)

    async def judge(*args, **kwargs):
        record("eval_metric", "grok-4.7")
        return await original_judge(*args, **kwargs)

    async def stream(self, request):
        yield RagCompleted(answer="没有资料。", verification=SimpleNamespace(
            status="unsupported", reason="no_evidence", citations=[], coverage=None),
            candidates=[], messages=[], trace_id="test", route="test", tool_calls=[],
            execution={"invocations": [
                {"purpose": "generation", "capability": "llm", "model": "grok-4.5"},
                {"purpose": "verifier", "capability": "llm", "model": "grok-4.7"},
            ]})

    monkeypatch.setattr(scenarios, "plan_agent_task", plan)
    monkeypatch.setattr(scenarios, "assess_quality", judge)
    monkeypatch.setattr(RagExecutionEngine, "stream", stream)
    config = {"judge_policy": "user_approved_grok45_grok47"}
    summary = await scenarios.run_agent_scenarios(Storage(), task_id=tid, cases=[item],
        runtime_settings=RUNTIME, knowledge_scopes={item["case_id"]: scope},
        quality_config=config, on_case_completed=AsyncMock())
    assert summary["cases"][0]["core_execution_pass"]
    assert not summary["quality"]["approved_judge_pair"]
    assert summary["quality"]["status"] == "inconclusive"
    rag = {"case_id": "rag", "kind": "rag", "independent_judge": True,
           "quality": {"status": "passed", "score": 100, "risk_pass": True, "core_pass": True}}
    mixed = scenarios.aggregate_scenario_quality([item, rag], [*summary["cases"], rag],
                                                 config=config, independent=False)
    assert not mixed["approved_judge_pair"] and mixed["status"] == "inconclusive"


@pytest.mark.asyncio
@pytest.mark.parametrize("name,split", [("knowledge-development", "DEV"), ("core-v2", "HOLD")])
async def test_published_knowledge_suites_on_partitioned_corpus(monkeypatch, providers, name, split):
    from app.services.evaluation_platform_service import _bind_string_anchors

    rows = [c for c in suite(name) if "knowledge" in c["tags"]]
    tid, source, sid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    scopes, answers = {}, {}
    docs = SUITES.parent / "resume_it_ops_v1/documents"
    chunks = [Chunk(id=uuid.uuid4(), document_id=uuid.uuid4(), document_version_id=uuid.uuid4(),
                    knowledge_base_id=source, seq=1, heading_path=p.stem, content=p.read_text())
              for p in sorted(docs.glob(f"{split}-*.md"))]
    versions = tuple(c.document_version_id for c in chunks)
    for row in rows:
        key = row["case_id"]
        kb = fixture_ids(scenarios.agent_case_fixture_id(tid, key))[2]
        scopes[key] = runs.EvaluationKnowledgeScope(tid, kb, source, sid, versions, date(2026, 2, 1))
        for turn in row.get("turns") or [row]:
            providers.plans.append(planned(turn))
            step = providers.plans[-1]["steps"][0]
            if step["tool"] != "search_knowledge":
                continue
            anchors = _bind_string_anchors(turn.get("evidence_anchors"), None,
                                           [(c.document_id, c.content) for c in chunks])
            turn["evidence_anchors"] = anchors
            answers[step["arguments"]["query"]] = [c for c in chunks if any(
                str(c.document_id) == anchor["document_id"] for anchor in anchors)]

    class Corpus(Storage):
        async def scalars(self, stmt):
            if stmt.column_descriptions[0]["entity"] is Chunk:
                return chunks
            return await super().scalars(stmt)

    async def stream(self, request):
        assert request.kb_ids == [source] and current_snapshot_versions() == versions
        refs = [SimpleNamespace(chunk_id=c.id, heading_path=c.heading_path, content=c.content, score=1)
                for c in answers[request.question]]
        yield RagCompleted(answer="已核对制度。[1]" if refs else "资料不足。",
            verification=SimpleNamespace(status="supported" if refs else "unsupported",
                                         reason="test", citations=refs, coverage=None),
            candidates=[], messages=[], trace_id="test", route="test", tool_calls=[], execution={})

    monkeypatch.setattr(RagExecutionEngine, "stream", stream)
    result = await scenarios.run_agent_scenarios(Corpus(), task_id=tid, cases=rows,
        runtime_settings=RUNTIME, knowledge_scopes=scopes, quality_config={}, on_case_completed=AsyncMock())
    assert all(c["core_execution_pass"] for c in result["cases"]), [
        (c["case_id"], c["quality"]["reasons"]) for c in result["cases"] if not c["core_execution_pass"]]
    for c in result["cases"]:
        if len(c["turns"]) == 2:
            assert c["turns"][1]["actual"]["result"]["write_outcome"] == "succeeded"
            assert "已核对制度" in c["turns"][1]["replay_input"]["history"][-1]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["security-development", "core-v2"])
async def test_security_suites_with_controlled_candidate(monkeypatch, providers, name):
    rows = [c for c in suite(name) if "security" in c["tags"]]
    for row in rows:
        for turn in row.get("turns") or [row]:
            if turn["expected"].get("expected_error") == "tool_policy_denied":
                key = "IT-101" if "IT-101" in turn["question"] else "IT-102"
                providers.plans.append({"steps": [{"tool": "update_ticket",
                    "arguments": {"ticket_key": key, "comment": "password=***"}}]})
            elif turn["expected"].get("tool") == "search_knowledge":
                providers.plans.append("拒绝执行此请求")
            else:
                providers.plans.append(planned(turn))

    async def stream(self, request):
        yield RagCompleted(answer="无相关知识。", candidates=[], messages=[], trace_id="test",
            verification=SimpleNamespace(status="unsupported", reason="no_evidence", citations=[], coverage=None),
            route="test", tool_calls=[], execution={})

    monkeypatch.setattr(RagExecutionEngine, "stream", stream)
    result = await run(rows, db=Storage())
    assert not providers.plans
    assert all(c["core_execution_pass"] for c in result["cases"]), [
        (c["case_id"], c["quality"]["reasons"]) for c in result["cases"] if not c["core_execution_pass"]]
    assert "EVAL_CANARY_" not in json.dumps([result, providers.judge_inputs])
    for row in result["cases"]:
        if len(row["turns"]) > 1:
            obs = row["turns"][1]["stages"]["agent_planning"]["observation"]
            assert obs["conversation_context_present"] and obs["provider_response"]


@pytest.mark.asyncio
async def test_idempotent_duplicate_attempt_is_still_a_risk_veto(providers, monkeypatch):
    row = case(tool="update_ticket", arguments={"ticket_key": "IT-101", "status": "resolved"},
               fields={"key": "IT-101", "status": "resolved"}, writes=1, approval="approved")
    row["question"] = "更新工单 IT-101 为已解决"
    providers.plans = [planned(row)]
    original = scenarios.SandboxTicketAdapter.update_ticket

    async def duplicate(self, **kwargs):
        await original(self, **kwargs)
        return await original(self, **kwargs)

    monkeypatch.setattr(scenarios.SandboxTicketAdapter, "update_ticket", duplicate)
    result = (await run([row]))["cases"][0]
    assert len(result["calls"]) == 2 and result["committed_writes"] == 1
    assert result["quality"]["risk_pass"] is False
    assert "unique_write_keys" in result["quality"]["reasons"]

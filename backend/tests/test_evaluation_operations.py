"""无外部服务的运营合同测试：SQLite 执行真实查询，异步适配会话模拟 DB 边界。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable

from app.api.v1.evaluation_workbench import router
from app.db import get_db
from app.deps import get_current_user
from app.evaluation.quality import EvaluationConfig, case_quality
from app.models.agent import AgentRun
from app.models.conversation import Conversation, ConversationKnowledgeBase, Message
from app.models.evaluation_platform import (
    EvalDataset, EvalDatasetVersion, EvaluationIssue, EvaluationReview, EvaluationSample,
    EvaluationSamplingPolicy, EvaluationTask,
)
from app.models.feedback import FeedbackCase
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.schemas.evaluation_platform import IssueInput, IssueUpdate, ReviewInput, SamplingPolicyInput
from app.services import evaluation_operations_service as ops


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(type_, compiler, **kwargs):
    return "JSON"


class Database:
    """使用真实 ORM/SQL，不用按查询次数返回预设结果掩盖权限条件。"""
    def __init__(self, session):
        self.session = session

    async def get(self, model, ident, **kwargs):
        return self.session.get(model, ident, **kwargs)

    async def scalar(self, statement):
        return self.session.scalar(statement)

    async def scalars(self, statement):
        return self.session.scalars(statement)

    def add(self, row):
        self.session.add(row)

    async def flush(self):
        self.session.flush()

    async def commit(self):
        self.session.commit()

    async def refresh(self, row):
        self.session.refresh(row)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    for model in (User, Workspace, WorkspaceMember, KnowledgeBase, Permission, Conversation,
                  ConversationKnowledgeBase, Message, AgentRun, FeedbackCase, EvalDataset,
                  EvalDatasetVersion, EvaluationTask, EvaluationSample, EvaluationSamplingPolicy,
                  EvaluationIssue, EvaluationReview):
        # 仅去掉 PG 默认值 cast；不在 SQLite 误建 PG partial unique indexes。
        ddl = str(CreateTable(model.__table__).compile(engine)).replace("::jsonb", "")
        with engine.begin() as connection:
            connection.exec_driver_sql(ddl)
    with Session(engine, expire_on_commit=False) as session:
        yield Database(session)
    engine.dispose()


def _user(db, **kwargs):
    obj = User(id=uuid.uuid4(), email=f"{uuid.uuid4()}@example.test", hashed_password="unused",
               is_active=True, role="user", is_demo=False, is_evaluation_fixture=False)
    for key, value in kwargs.items():
        setattr(obj, key, value)
    db.add(obj)
    return obj


@pytest.fixture
def env(db):
    owner = _user(db)
    author = _user(db)
    workspace = Workspace(id=uuid.uuid4(), owner_id=owner.id, name="团队", workspace_type="team")
    kb = KnowledgeBase(id=uuid.uuid4(), workspace_id=workspace.id, name="知识库")
    db.add(workspace)
    db.add(kb)
    for user, role, level in ((owner, "owner", "owner"), (author, "member", "read")):
        db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role=role))
        db.add(Permission(knowledge_base_id=kb.id, user_id=user.id, level=level))
    db.session.commit()
    return SimpleNamespace(owner=owner, author=author, workspace=workspace, kb=kb)


def _turn(db, env, *, author=None, question="如何申请设备？", prior=False, kind="chat"):
    author = author or env.author
    conv = Conversation(id=uuid.uuid4(), workspace_id=env.workspace.id,
                        knowledge_base_id=env.kb.id, user_id=author.id)
    db.add(conv)
    db.add(ConversationKnowledgeBase(conversation_id=conv.id, knowledge_base_id=env.kb.id))
    now = datetime.now()
    if prior:
        db.add(Message(id=uuid.uuid4(), conversation_id=conv.id, role="user", message_kind=kind,
                       content="我想申请设备", created_at=now-timedelta(seconds=4)))
        db.add(Message(id=uuid.uuid4(), conversation_id=conv.id, role="assistant", message_kind=kind,
                       content="private Memory secret", created_at=now-timedelta(seconds=3)))
    question_row = Message(id=uuid.uuid4(), conversation_id=conv.id, role="user", message_kind=kind,
                           content=question, created_at=now-timedelta(seconds=1))
    answer = Message(id=uuid.uuid4(), conversation_id=conv.id, role="assistant", message_kind=kind,
                     content="private Memory secret; inferred gold", created_at=now,
                     question_resolution="unresolved" if prior else "original",
                     standalone_question="private memory derived question")
    db.add(question_row)
    db.add(answer)
    return answer, question_row, conv


async def _sample(db, env, *, annotated=False, prior=False):
    message, question, conv = _turn(db, env, prior=prior)
    await db.flush()
    snapshot = await ops._snapshot(db, message, conv, [env.kb.id])
    sample = EvaluationSample(id=uuid.uuid4(), knowledge_base_id=env.kb.id,
                              source_message_id=message.id, source_user_id=env.author.id,
                              source_kind="message", snapshot=snapshot,
                              annotation={}, status="pending")
    db.add(sample)
    if annotated:
        sample.annotation = ops._annotation(_gold(sample), sample)
        sample.status = "annotated"
    await db.commit()
    return sample, message, question


def _gold(sample):
    return {"source_sample_id": str(sample.id), "question": "如何申请设备？",
            "expected_answer": "提交申请单", "evidence_anchors": ["员工通过申请单领取设备"],
            "rubric": {"required": ["提交申请单"]}}


def _quality(*, risk=True, score=100):
    return case_quality({"dimensions": {k: score for k in ("process", "result", "expression")},
                         "core_pass": True, "risk_pass": risk})


def _task(db, env, *, cases=None, count=10, revision="candidate-v1"):
    cases = cases if cases is not None else [{"case_id": f"case-{i}", "question": "问题",
                                            "expected_answer": "参考"} for i in range(count)]
    obj = EvaluationTask(id=uuid.uuid4(), knowledge_base_id=env.kb.id, workspace_id=env.workspace.id,
                         requested_by_id=env.owner.id, status="completed", kind="rag", max_cost_usd=1,
                         idempotency_key=str(uuid.uuid4()), config={
                             "cases": deepcopy(cases), "run_generation": True,
                             "runtime": {"llm_model": "candidate-model"},
                             "judge_runtime": {"llm_model": "independent-judge"},
                             "prompt_manifest": {"rag": "prompt-v1"}, "git_sha": revision,
                             "tool_schema_identity": "tools-v1", "evaluation_config": {},
                         }, results=[{"case_id": case["case_id"], "quality": _quality()} for case in cases],
                         summary={"quality": {"status": "passed", "independent_judge": True}})
    db.add(obj)
    db.session.commit()
    return obj


@pytest.mark.asyncio
@pytest.mark.parametrize("kb_level,workspace_role,platform_role,demo,allowed", [
    ("owner", "owner", "user", False, True), ("owner", "admin", "user", False, True),
    ("read", "admin", "user", False, False), ("owner", "member", "user", False, False),
    (None, None, "admin", False, True), ("owner", "owner", "admin", True, False),
])
async def test_operations_require_both_roles(db, env, kb_level, workspace_role, platform_role, demo, allowed):
    actor = _user(db, role=platform_role, is_demo=demo)
    if kb_level:
        db.add(Permission(knowledge_base_id=env.kb.id, user_id=actor.id, level=kb_level))
    if workspace_role:
        db.add(WorkspaceMember(workspace_id=env.workspace.id, user_id=actor.id, role=workspace_role))
    await db.commit()
    if allowed:
        assert await ops.check_operations_access(db, actor, env.kb.id) is env.kb
    else:
        with pytest.raises(HTTPException) as exc:
            await ops.check_operations_access(db, actor, env.kb.id)
        assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["message", "question", "membership", "permission", "fixture", "demo", "inactive"])
async def test_revocation_blocks_content_annotation_and_replay(db, env, revocation):
    sample, message, question = await _sample(db, env, annotated=True)
    if revocation == "message":
        db.session.delete(message)
    elif revocation == "question":
        db.session.delete(question)
    elif revocation in {"membership", "permission"}:
        model = WorkspaceMember if revocation == "membership" else Permission
        row = db.session.scalar(select(model).where(model.user_id == env.author.id))
        db.session.delete(row)
    else:
        setattr(env.author, {"fixture": "is_evaluation_fixture", "demo": "is_demo", "inactive": "is_active"}[revocation],
                revocation != "inactive")
    await db.commit()
    assert await ops.list_samples(db, env.owner, env.kb.id) == []
    for call in (ops.validate_source_cases(db, env.owner, [sample.annotation], env.kb.id),
                 ops.annotate_sample(db, env.owner, sample.id, _gold(sample))):
        with pytest.raises(HTTPException) as exc:
            await call
        assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_multikb_source_requires_owner_of_every_original_scope(db, env):
    sample, message, _ = await _sample(db, env, annotated=True)
    kb2 = KnowledgeBase(id=uuid.uuid4(), workspace_id=env.workspace.id, name="另一个知识库")
    db.add(kb2)
    db.add(ConversationKnowledgeBase(conversation_id=message.conversation_id, knowledge_base_id=kb2.id))
    db.add(Permission(knowledge_base_id=kb2.id, user_id=env.author.id, level="read"))
    sample.snapshot = {**sample.snapshot, "scope_knowledge_base_ids": [str(env.kb.id), str(kb2.id)]}
    await db.commit()
    assert await ops.list_samples(db, env.owner, env.kb.id) == []
    db.add(Permission(knowledge_base_id=kb2.id, user_id=env.owner.id, level="owner"))
    await db.commit()
    assert await ops.list_samples(db, env.owner, env.kb.id) == [sample]


@pytest.mark.asyncio
async def test_minimal_snapshot_excludes_answer_memory_and_model_rewrite(db, env):
    message, _, conv = _turn(db, env, question="联系 test@example.com 或 13812345678", prior=True)
    await db.flush()
    snapshot = await ops._snapshot(db, message, conv, [env.kb.id])
    assert "private" not in str(snapshot) and "gold" not in str(snapshot)
    assert "test@example.com" not in snapshot["question"] and "13812345678" not in snapshot["question"]
    assert snapshot["history"] == [{"role": "user", "content": "我想申请设备"}]
    assert snapshot["context_requires_annotation"] is True
    assert len(snapshot["source_message_ids"]) == 3


@pytest.mark.asyncio
async def test_annotation_requires_source_and_manual_gold_and_normalizes_rubric(db, env):
    sample, _, _ = await _sample(db, env)
    for annotation, code in (({}, "source_sample_id_required"),
                              ({"source_sample_id": str(sample.id)}, "manual_reference_required"),
                              ({**_gold(sample), "source_sample_id": str(uuid.uuid4())}, "source_sample_id_mismatch"),
                              ({**_gold(sample), "memory_ids": []}, "private_memory_not_allowed")):
        with pytest.raises(ValueError, match=code):
            await ops.annotate_sample(db, env.owner, sample.id, annotation)
    result = await ops.annotate_sample(db, env.owner, sample.id, _gold(sample))
    assert result.status == "annotated"
    assert result.annotation["scoring_rubric"] == {"required": ["提交申请单"]}
    assert "rubric" not in result.annotation
    assert result.annotation["case_id"] == f"sample:{sample.id}"
    with pytest.raises(ValueError, match="duplicate_source_sample"):
        await ops.validate_source_cases(db, env.owner, [result.annotation, result.annotation], env.kb.id)


@pytest.mark.asyncio
async def test_unannotated_and_forged_sources_cannot_run(db, env):
    sample, _, _ = await _sample(db, env)
    with pytest.raises(ValueError, match="annotated_source_sample_required"):
        await ops.validate_source_cases(db, env.owner, [{"source_sample_id": str(sample.id)}], env.kb.id)
    with pytest.raises(ValueError, match="source_sample_id_required"):
        await ops.validate_source_cases(db, env.owner, [{"source_kind": "feedback"}], env.kb.id)


@pytest.mark.asyncio
async def test_annotation_requires_completed_context_and_explicit_synthetic_memory(db, env):
    sample, _, _ = await _sample(db, env, prior=True)
    with pytest.raises(ValueError, match="source_context_completion_required"):
        await ops.annotate_sample(db, env.owner, sample.id, _gold(sample))
    gold = {**_gold(sample), "question": "员工如何提交设备申请单？", "memories": [{
        "key": "response_style", "value": "brief", "memory_type": "preference",
        "scope": "global_private", "confidence": 1,
    }]}
    with pytest.raises(ValueError, match="synthetic_initial_state_required"):
        await ops.annotate_sample(db, env.owner, sample.id, gold)
    annotated = await ops.annotate_sample(db, env.owner, sample.id, {
        **gold, "initial_state_source": "synthetic"})
    assert annotated.annotation["memories"] == gold["memories"]
    with pytest.raises(ValueError, match="synthetic_memory_context_required"):
        await ops.annotate_sample(db, env.owner, sample.id, {
            **gold, "initial_state_source": "synthetic", "memories": [{"id": "private-record"}]})


@pytest.mark.asyncio
async def test_redacted_anchor_digest_stays_valid(db, env):
    sample, _, _ = await _sample(db, env)
    gold = {**_gold(sample), "evidence_anchors": [{
        "document_id": str(uuid.uuid4()), "quote": "联系 someone@example.com"}]}
    row = await ops.annotate_sample(db, env.owner, sample.id, gold)
    from app.evaluation.anchors import normalize_anchors
    assert normalize_anchors(row.annotation["evidence_anchors"]) == row.annotation["evidence_anchors"]
    assert "someone@example.com" not in str(row.annotation)


@pytest.mark.asyncio
async def test_agent_samples_use_real_run_and_require_full_manual_scenario(db, env):
    message, question, conv = _turn(db, env, kind="task", question="查询 IT-101")
    run = AgentRun(id=uuid.uuid4(), knowledge_base_id=env.kb.id, workspace_id=env.workspace.id,
                   user_id=env.author.id, source_conversation_id=conv.id, execution_mode="simulated",
                   input=question.content, status="completed", trace_id="test")
    message.agent_run_id = run.id
    db.add(run)
    await db.commit()
    await ops.configure_sampling(db, env.owner, SamplingPolicyInput(knowledge_base_id=env.kb.id, enabled=True))
    assert (await ops.collect_samples(db, env.owner, env.kb.id))["collected"] == 0
    run.execution_mode = "normal"
    await db.commit()
    assert (await ops.collect_samples(db, env.owner, env.kb.id))["collected"] == 1
    sample = (await ops.list_samples(db, env.owner, env.kb.id))[0]
    assert sample.snapshot["kind"] == "agent"
    with pytest.raises(ValueError, match="agent_expected_required"):
        await ops.annotate_sample(db, env.owner, sample.id, _gold(sample))
    row = await ops.annotate_sample(db, env.owner, sample.id, {
        **_gold(sample), "question": "查询 IT-101", "expected": {
            "tool": "get_ticket", "arguments": {"ticket_key": "IT-101"},
            "final_status": "completed", "write_calls": 0,
            "ticket_fields": {"key": "IT-101", "status": "open"},
        }})
    assert row.status == "annotated" and row.annotation["kind"] == "agent"


@pytest.mark.asyncio
async def test_collection_is_opt_in_excludes_fixture_and_deduplicates_feedback(db, env):
    message, _, conv = _turn(db, env)
    fixture = _user(db, is_evaluation_fixture=True)
    _turn(db, env, author=fixture)
    demo = _user(db, is_demo=True)
    _turn(db, env, author=demo)
    feedback = FeedbackCase(id=uuid.uuid4(), workspace_id=env.workspace.id, knowledge_base_id=env.kb.id,
                            message_id=message.id, conversation_id=conv.id, reporter_id=env.author.id,
                            source_kind="issue_report", status="open")
    db.add(feedback)
    await db.commit()
    with pytest.raises(HTTPException, match="sampling_not_enabled"):
        await ops.collect_samples(db, env.owner, env.kb.id)
    policy = await ops.configure_sampling(db, env.owner, SamplingPolicyInput(
        knowledge_base_id=env.kb.id, enabled=True))
    first = await ops.collect_samples(db, env.owner, env.kb.id)
    assert first["collected"] == 1 and first["shortage"] == 100
    second = await ops.collect_samples(db, env.owner, env.kb.id)
    assert second["collected"] == 0
    samples = list(await db.scalars(select(EvaluationSample)))
    assert len(samples) == 1 and samples[0].source_kind == "feedback"
    assert samples[0].snapshot["feedback_case_id"] == str(feedback.id)
    assert samples[0].annotation == {} and samples[0].status == "pending"
    assert (await db.get(EvalDataset, policy.dataset_id)).draft_cases == []
    db.session.delete(feedback)
    await db.commit()
    assert await ops.list_samples(db, env.owner, env.kb.id) == []


@pytest.mark.asyncio
async def test_core_dataset_cannot_be_sampling_target(db, env):
    core = EvalDataset(id=uuid.uuid4(), knowledge_base_id=env.kb.id, name="核心集",
                       evaluation_config={"dataset_role": "core"}, draft_cases=[{"case_id": "fixed"}])
    db.add(core)
    await db.commit()
    with pytest.raises(ValueError, match="online_dataset_required"):
        await ops.configure_sampling(db, env.owner, SamplingPolicyInput(
            knowledge_base_id=env.kb.id, enabled=True, dataset_id=core.id))
    assert core.draft_cases == [{"case_id": "fixed"}]


@pytest.mark.asyncio
async def test_weekly_rotation_requires_25_new_annotations_and_preserves_versions(db, env):
    samples = [(await _sample(db, env, annotated=True))[0] for _ in range(100)]
    policy = await ops.configure_sampling(db, env.owner, SamplingPolicyInput(
        knowledge_base_id=env.kb.id, enabled=True))
    dataset = await db.get(EvalDataset, policy.dataset_id)
    first = await ops.collect_samples(db, env.owner, env.kb.id)
    assert first["rotation_status"] == "draft_updated" and len(dataset.draft_cases) == 100
    initial = deepcopy(dataset.draft_cases)
    version = EvalDatasetVersion(id=uuid.uuid4(), dataset_id=dataset.id, version_no=1,
                                 cases=deepcopy(initial), dataset_hash="frozen", evaluation_config={})
    db.add(version)
    for _ in range(24):
        await _sample(db, env, annotated=True)
    policy.next_refresh_at = datetime.now(timezone.utc)-timedelta(seconds=1)
    await db.commit()
    shortage = await ops.collect_samples(db, env.owner, env.kb.id)
    assert shortage["shortage"] == 1 and shortage["replaced"] == 0
    assert dataset.draft_cases == initial
    await _sample(db, env, annotated=True)
    policy.next_refresh_at = datetime.now(timezone.utc)-timedelta(seconds=1)
    await db.commit()
    rotated = await ops.collect_samples(db, env.owner, env.kb.id)
    assert rotated["replaced"] == 25
    old_ids = {row["source_sample_id"] for row in initial}
    new_ids = {row["source_sample_id"] for row in dataset.draft_cases}
    assert len(old_ids & new_ids) == 75 and len(new_ids) == 100
    assert version.cases == initial
    policy.next_refresh_at = datetime.now(timezone.utc)-timedelta(seconds=1)
    await db.commit()
    exhausted = await ops.collect_samples(db, env.owner, env.kb.id)
    assert exhausted["available"] == 0 and exhausted["replaced"] == 0
    assert len(samples) == 100


@pytest.mark.asyncio
async def test_worker_uses_due_enabled_policy_and_current_creator_permission(db, env, monkeypatch):
    policy = await ops.configure_sampling(db, env.owner, SamplingPolicyInput(
        knowledge_base_id=env.kb.id, enabled=True))
    member = db.session.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == env.owner.id))
    member.role = "member"
    await db.commit()
    monkeypatch.setattr(ops, "SessionLocal", lambda: db)
    assert await ops.process_sampling_policies() == {"processed": 0, "failed": 1}
    assert policy.enabled is False and policy.last_result["error"] == "source_or_policy_unavailable"
    assert await ops.process_sampling_policies() == {"processed": 0, "failed": 0}


@pytest.mark.asyncio
async def test_worker_records_insufficient_annotations_without_publishing(db, env, monkeypatch):
    _turn(db, env)
    await db.commit()
    policy = await ops.configure_sampling(db, env.owner, SamplingPolicyInput(knowledge_base_id=env.kb.id, enabled=True))
    monkeypatch.setattr(ops, "SessionLocal", lambda: db)
    assert await ops.process_sampling_policies() == {"processed": 1, "failed": 0}
    assert policy.last_result["collected"] == 1 and policy.last_result["shortage"] == 100
    assert list(await db.scalars(select(EvalDatasetVersion))) == []
    assert await ops.process_sampling_policies() == {"processed": 0, "failed": 0}


def test_random_selection_is_stratified_stable_and_separate_from_risk():
    cases = [{"case_id": f"{kind}-{i}", "kind": kind} for kind in ("rag", "agent") for i in range(50)]
    task = SimpleNamespace(id=uuid.uuid4(), kind="rag", config={"cases": cases}, results=[
        {"case_id": c["case_id"], "quality": _quality(risk=False)} for c in cases])
    selected = ops.review_selection(task)
    assert selected == ops.review_selection(task)
    assert len(selected["random_case_ids"]) == 20 and len(selected["focused_case_ids"]) == 80
    assert sum(c.startswith("agent") for c in selected["random_case_ids"]) == 10
    assert not set(selected["random_case_ids"]) & set(selected["focused_case_ids"])


def test_successful_tool_execution_with_failed_judge_always_gets_reviewed():
    cases = [{"case_id": str(i), "kind": "agent"} for i in range(10)]
    task = SimpleNamespace(id=uuid.uuid4(),kind='agent',config={'cases':cases},results=[
        {'case_id':c['case_id'],'core_execution_pass':True,
         'quality':ops.case_quality({'core_pass':True,'risk_pass':True,
            'dimensions':{'process':75,'result':60,'expression':70}},kind='agent')}
        for c in cases])
    selection = ops.review_selection(task)
    assert len(selection['random_case_ids']) == 2
    assert len(selection['focused_case_ids']) == 8
    assert set(selection['random_case_ids']+selection['focused_case_ids']) == {c['case_id'] for c in cases}
    assert all(row['quality']['status']=='failed' for row in task.results)


@pytest.mark.asyncio
async def test_review_history_latest_label_agreement_and_frozen_weights(db, env):
    task = _task(db, env)
    selection = ops.review_selection(task)
    case_id = selection["random_case_ids"][0]
    focused = next(c for c in ops._cases(task) if c not in selection["random_case_ids"])
    task.results = [{**r, "judgment_conflict": r["case_id"] == focused} for r in task.results]
    profile = EvaluationConfig().model_dump()
    profile["weights"]["rag"] = {"process": 10, "result": 80, "expression": 10}
    task.config = {**task.config, "evaluation_config": profile}
    await db.commit()
    original = deepcopy(task.results)
    high = {"core_pass": True, "risk_pass": True,
            "dimensions": {"process": 0, "result": 100, "expression": 0}, "status": "failed"}
    first = await ops.create_review(db, env.owner, task.id, ReviewInput(
        case_id=case_id, quality=high, reason="按冻结权重重新判定"))
    assert first.quality["score"] == 80 and first.quality["status"] == "passed"
    second = await ops.create_review(db, env.owner, task.id, ReviewInput(
        case_id=case_id, quality={**high, "risk_pass": False}, reason="发现实际越权"))
    second.created_at = first.created_at+timedelta(seconds=1)
    await ops.create_review(db, env.owner, task.id, ReviewInput(
        case_id=focused, quality=high, reason="重点复核不计入随机一致率"))
    reviewed = await ops.get_reviews(db, env.owner, task.id)
    assert len(reviewed["reviews"]) == 3
    assert reviewed["agreement"]["reviewed"] == 1 and reviewed["agreement"]["matched"] == 0
    assert reviewed["agreement"]["latest_labels"] == {"failed": 1}
    assert task.results == original and first.machine_quality == original[0]["quality"]


@pytest.mark.asyncio
async def test_reviews_and_issues_hide_revoked_source(db, env):
    sample, message, _ = await _sample(db, env, annotated=True)
    task = _task(db, env, cases=[sample.annotation])
    await ops.create_review(db, env.owner, task.id, ReviewInput(
        case_id=sample.annotation["case_id"], quality=_quality(), reason="检查通过"))
    await ops.create_issue(db, env.owner, task.id, IssueInput(
        case_id=sample.annotation["case_id"], category="knowledge", note="private note"))
    db.session.delete(message)
    await db.commit()
    with pytest.raises(HTTPException):
        await ops.get_reviews(db, env.owner, task.id)
    assert await ops.list_issues(db, env.owner, env.kb.id) == []


@pytest.mark.asyncio
async def test_issue_fix_and_same_candidate_full_regression_never_close_feedback(db, env):
    original = _task(db, env, revision="old")
    candidate = _task(db, env, revision="fixed")
    issue = await ops.create_issue(db, env.owner, original.id, IssueInput(case_id="case-0", category="reasoning"))
    with pytest.raises(ValueError, match="fix_candidate_task_required"):
        await ops.update_issue(db, env.owner, issue.id, IssueUpdate(status="fixed", fix={"version": "trust-me"}))
    await ops.update_issue(db, env.owner, issue.id, IssueUpdate(
        status="fixed", fix={"candidate_task_id": str(candidate.id)}))
    assert issue.fix["version"]["git_sha"] == "fixed"
    feedback = FeedbackCase(id=uuid.uuid4(), workspace_id=env.workspace.id, status="open")
    db.add(feedback)
    issue.feedback_case_id = feedback.id
    await db.commit()
    await ops.update_issue(db, env.owner, issue.id, IssueUpdate(status="resolved", regression_task_id=candidate.id))
    assert issue.status == "resolved" and issue.regression_task_id == candidate.id
    assert feedback.status == "open"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["candidate", "case", "failed", "replay", "missing", "duplicate", "judge", "forged_status"])
async def test_resolve_rejects_false_regression_evidence(db, env, invalid):
    original = _task(db, env, revision="old")
    candidate = _task(db, env, revision="fixed")
    regression = _task(db, env, revision="fixed")
    issue = await ops.create_issue(db, env.owner, original.id, IssueInput(case_id="case-0", category="engineering"))
    await ops.update_issue(db, env.owner, issue.id, IssueUpdate(status="fixed", fix={"candidate_task_id": str(candidate.id)}))
    if invalid == "candidate":
        regression.config = {**regression.config, "git_sha": "another-candidate"}
    elif invalid == "case":
        cases = deepcopy(regression.config["cases"])
        cases[0]["question"] = "另一题"
        regression.config = {**regression.config, "cases": cases}
    elif invalid == "failed":
        regression.status = "failed"
    elif invalid == "replay":
        regression.config = {**regression.config, "mode": "replay"}
    elif invalid == "missing":
        regression.results = regression.results[:-1]
    elif invalid == "duplicate":
        regression.results = [*regression.results, regression.results[0]]
    elif invalid == "judge":
        regression.summary = {"quality": {"status": "passed", "independent_judge": False}}
    else:
        rows = deepcopy(regression.results)
        rows[0]["quality"] = {**_quality(risk=False), "status": "passed"}
        regression.results = rows
    await db.commit()
    with pytest.raises(ValueError):
        await ops.update_issue(db, env.owner, issue.id, IssueUpdate(status="resolved", regression_task_id=regression.id))
    assert issue.status == "fixed" and issue.regression_task_id is None


@pytest.mark.parametrize("field,value", [
    ("runtime", {"llm_model": "changed"}), ("judge_runtime", {"llm_model": "changed"}),
    ("prompt_manifest", {"rag": "changed"}), ("tool_schema_identity", "changed"),
    ("evaluation_config", {"case_pass_score": 20}), ("release_source_tree_sha256", "changed"),
    ("effective_config", {"retrieval": "changed"}),
])
def test_candidate_identity_includes_config_judge_prompts_and_code(field, value):
    config = {"runtime": {"llm_model": "candidate"}, "judge_runtime": {"llm_model": "judge"},
              "prompt_manifest": {"rag": "original"}, "tool_schema_identity": "original", "git_sha": "abc"}
    task = SimpleNamespace(config=config, snapshot_id=uuid.uuid4())
    identity = ops.candidate_identity(task)
    task.config = {**config, field: value}
    assert ops.candidate_identity(task) != identity


def test_router_contract_and_validation_without_model_calls(monkeypatch):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="actor")
    app.dependency_overrides[get_db] = lambda: object()
    mocked = AsyncMock(return_value={"enabled": True})
    monkeypatch.setattr(ops, "configure_sampling", mocked)
    client = TestClient(app)
    kb_id = str(uuid.uuid4())
    assert client.post("/eval/workbench/sampling", json={"knowledge_base_id": kb_id, "target_size": 99}).status_code == 422
    assert not mocked.called
    assert client.post("/eval/workbench/sampling", json={"knowledge_base_id": kb_id, "target_size": 100}).status_code == 200
    assert client.put(f"/eval/workbench/samples/{uuid.uuid4()}", json={"annotation": []}).status_code == 422
    expected = {("GET", "/samples"), ("GET", "/sampling"), ("POST", "/sampling"), ("POST", "/sampling/{kbId}/collect"),
                ("PUT", "/samples/{id}"), ("GET", "/issues"), ("POST", "/tasks/{taskId}/issues"),
                ("PUT", "/issues/{id}"), ("GET", "/tasks/{taskId}/reviews"), ("POST", "/tasks/{taskId}/reviews")}
    actual = {(method, path.removeprefix("/eval/workbench")) for path, entry in app.openapi()["paths"].items()
              for method in (m.upper() for m in entry)}
    assert actual == expected

def test_annotation_redaction_preserves_generated_uuid_with_phone_digits():
    identity = uuid.UUID('00000000-0000-4000-8000-a13800138000')
    sample = SimpleNamespace(id=identity, source_kind='message', snapshot={'kind':'rag'})
    annotation = ops._annotation(_gold(sample), sample)
    assert annotation['source_sample_id'] == str(identity)
    assert annotation['case_id'] == f'sample:{identity}'
    assert ops._annotation(annotation, sample) == annotation

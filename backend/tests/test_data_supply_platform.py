"""数据中台双下游供给、导出复验与快照联动契约回归测试。"""
from copy import deepcopy
from datetime import date, datetime, timedelta
from types import SimpleNamespace
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from pgvector.sqlalchemy import Vector
from sqlalchemy import create_engine, delete
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateTable

from app.api.v1.data_platform import router as data_router
from app.api.v1.evaluation_platform import router as eval_router
from app.db import get_db
from app.deps import get_current_user
from app.evaluation.provenance import sha256
from app.evaluation.quality import EvaluationConfig
from app.models.agent import AgentRun
from app.models.chunk import Chunk
from app.models.conversation import Conversation, ConversationKnowledgeBase, Message
from app.models.document import Document, DocumentVersion
from app.models.evaluation_platform import (
    EvalDataset,
    EvalDatasetVersion,
    EvaluationIssue,
    EvaluationReview,
    EvaluationSample,
    EvaluationSamplingPolicy,
    EvaluationTask,
    KnowledgeSnapshot,
)
from app.models.feedback import Feedback, FeedbackCase
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services import evaluation_operations_service as ops
from app.services.evaluation_platform_service import dataset_requires_snapshot, publish_dataset


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(type_, compiler, **kwargs):
    return "JSON"


@compiles(Vector, "sqlite")
@compiles(TSVECTOR, "sqlite")
def _pg_text_sqlite(type_, compiler, **kwargs):
    return "TEXT"


class Database:
    def __init__(self, session: Session):
        self.session = session

    async def get(self, model, ident, **kwargs):
        return self.session.get(model, ident, **kwargs)

    async def scalar(self, statement):
        return self.session.scalar(statement)

    async def scalars(self, statement):
        return self.session.scalars(statement)

    async def execute(self, statement):
        return self.session.execute(statement)

    def add(self, row):
        self.session.add(row)

    async def flush(self):
        self.session.flush()

    async def commit(self):
        self.session.commit()

    async def rollback(self):
        self.session.rollback()

    async def refresh(self, row):
        self.session.refresh(row)


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    models = (
        User,
        Workspace,
        WorkspaceMember,
        KnowledgeBase,
        Permission,
        Document,
        DocumentVersion,
        Chunk,
        Conversation,
        ConversationKnowledgeBase,
        Message,
        AgentRun,
        Feedback,
        FeedbackCase,
        KnowledgeSnapshot,
        EvalDataset,
        EvalDatasetVersion,
        EvaluationTask,
        EvaluationSample,
        EvaluationSamplingPolicy,
        EvaluationIssue,
        EvaluationReview,
    )
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE app_settings (id VARCHAR(36) PRIMARY KEY, key VARCHAR(255) UNIQUE, value JSON, created_at DATETIME, updated_at DATETIME)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE document_assets (id VARCHAR(36) PRIMARY KEY)"
        )
    for model in models:
        ddl = str(CreateTable(model.__table__).compile(engine)).replace("::jsonb", "")
        with engine.begin() as connection:
            connection.exec_driver_sql(ddl)
    with Session(engine, expire_on_commit=False) as session:
        yield Database(session)
    engine.dispose()


def _user(db, **kwargs):
    obj = User(
        id=uuid.uuid4(),
        email=f"{uuid.uuid4()}@example.test",
        hashed_password="unused",
        is_active=True,
        role="user",
        is_demo=False,
        is_evaluation_fixture=False,
    )
    for k, v in kwargs.items():
        setattr(obj, k, v)
    db.add(obj)
    return obj


@pytest.fixture
def env(db):
    owner = _user(db)
    author = _user(db)
    kb_owner_member = _user(db)
    reader = _user(db)
    workspace = Workspace(id=uuid.uuid4(), owner_id=owner.id, name="研发工作区", workspace_type="team")
    kb = KnowledgeBase(id=uuid.uuid4(), workspace_id=workspace.id, name="企业IT知识库")
    db.add(workspace)
    db.add(kb)
    for user, ws_role, kb_level in (
        (owner, "owner", "owner"),
        (author, "member", "read"),
        (kb_owner_member, "member", "owner"),
        (reader, "admin", "read"),
    ):
        db.add(WorkspaceMember(workspace_id=workspace.id, user_id=user.id, role=ws_role))
        db.add(Permission(knowledge_base_id=kb.id, user_id=user.id, level=kb_level, can_consume_ai=True))
    db.session.commit()
    return SimpleNamespace(
        owner=owner,
        author=author,
        kb_owner_member=kb_owner_member,
        reader=reader,
        workspace=workspace,
        kb=kb,
    )


def _client(db, actor):
    app = FastAPI()
    app.include_router(data_router, prefix="/api/v1")
    app.include_router(eval_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: actor
    return TestClient(app)


async def _make_annotated_sample(db, env, *, question="如何申请笔记本报修？", kind="rag"):
    conv = Conversation(
        id=uuid.uuid4(),
        workspace_id=env.workspace.id,
        knowledge_base_id=env.kb.id,
        user_id=env.author.id,
    )
    db.add(conv)
    db.add(ConversationKnowledgeBase(conversation_id=conv.id, knowledge_base_id=env.kb.id))
    now = datetime.now()
    q_msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        role="user",
        message_kind="task" if kind == "agent" else "chat",
        content=question,
        created_at=now - timedelta(seconds=1),
    )
    run_id = None
    if kind == "agent":
        run = AgentRun(
            id=uuid.uuid4(),
            user_id=env.author.id,
            workspace_id=env.workspace.id,
            knowledge_base_id=env.kb.id,
            source_conversation_id=conv.id,
            input=question,
            status="completed",
            execution_mode="normal",
            trace_id="trace-test",
            result={},
        )
        db.add(run)
        run_id = run.id
    a_msg = Message(
        id=uuid.uuid4(),
        conversation_id=conv.id,
        role="assistant",
        message_kind="task" if kind == "agent" else "chat",
        agent_run_id=run_id,
        content="回答",
        created_at=now,
        question_resolution="original",
    )
    db.add(q_msg)
    db.add(a_msg)
    await db.flush()
    snap = await ops._snapshot(db, a_msg, conv, [env.kb.id])
    sample = EvaluationSample(
        id=uuid.uuid4(),
        knowledge_base_id=env.kb.id,
        source_message_id=a_msg.id,
        source_user_id=env.author.id,
        source_kind="message",
        snapshot=snap,
        status="pending",
        annotation={},
    )
    db.add(sample)
    if kind == "rag":
        raw = {
            "source_sample_id": str(sample.id),
            "question": question,
            "expected_answer": "通过IT服务台提交报修单",
            "evidence_anchors": ["员工通过IT服务台提交笔记本报修单"],
        }
    else:
        raw = {
            "source_sample_id": str(sample.id),
            "question": question,
            "expected_answer": "查询工单 IT-101 状态",
            "expected": {
                "tool": "get_ticket",
                "arguments": {"ticket_key": "IT-101"},
                "ticket_fields": {"IT-101": {"status": "open"}},
                "final_status": "completed",
                "write_calls": 0,
            },
        }
    sample.annotation = ops._annotation(raw, sample)
    sample.status = "annotated"
    await db.commit()
    return sample, a_msg, conv


@pytest.mark.asyncio
async def test_dataset_exports_enforce_source_revalidation_and_workspace_role(db, env):
    sample, answer_msg, _ = await _make_annotated_sample(db, env)
    case = deepcopy(sample.annotation)
    dataset = EvalDataset(
        id=uuid.uuid4(),
        knowledge_base_id=env.kb.id,
        name="线上回流集",
        kind="rag",
        draft_cases=[case],
        evaluation_config=EvaluationConfig(dataset_role="online").model_dump(),
    )
    db.add(dataset)
    version = EvalDatasetVersion(
        id=uuid.uuid4(),
        dataset_id=dataset.id,
        version_no=1,
        cases=[case],
        dataset_hash=sha256([case]),
        kind="rag",
        evaluation_config=dataset.evaluation_config,
    )
    db.add(version)
    await db.commit()

    # Authorized workspace+KB owner succeeds before revocation.
    owner_client = _client(db, env.owner)
    assert owner_client.get(f"/api/v1/eval/datasets/{dataset.id}/export").status_code == 200
    assert owner_client.get(f"/api/v1/eval/datasets/{dataset.id}/versions/{version.id}/export").status_code == 200

    # KB owner who is only a workspace member (not workspace owner/admin) MUST be denied on derived samples!
    member_owner_client = _client(db, env.kb_owner_member)
    assert member_owner_client.get(f"/api/v1/eval/datasets/{dataset.id}/export").status_code == 403
    assert member_owner_client.get(f"/api/v1/eval/datasets/{dataset.id}/versions/{version.id}/export").status_code == 403

    # Revoke original author's KB permission -> BOTH draft and frozen version exports MUST reject with 403!
    db.session.execute(
        delete(Permission).where(
            Permission.knowledge_base_id == env.kb.id,
            Permission.user_id == env.author.id,
        )
    )
    await db.commit()
    assert owner_client.get(f"/api/v1/eval/datasets/{dataset.id}/export").status_code == 403
    assert owner_client.get(f"/api/v1/eval/datasets/{dataset.id}/versions/{version.id}/export").status_code == 403


@pytest.mark.asyncio
async def test_data_supply_summary_and_revoked_draft_repair(db, env):
    s1, _, _ = await _make_annotated_sample(db, env, question="VPN 首次登录怎么绑定 MFA？", kind="rag")
    s2, msg2, _ = await _make_annotated_sample(db, env, question="帮我查一下工单 IT-101 状态", kind="agent")
    dataset = EvalDataset(
        id=uuid.uuid4(),
        knowledge_base_id=env.kb.id,
        name="线上回流",
        kind="mixed",
        draft_cases=[deepcopy(s1.annotation), deepcopy(s2.annotation)],
        evaluation_config=EvaluationConfig(dataset_role="online").model_dump(),
    )
    db.add(dataset)
    policy = EvaluationSamplingPolicy(
        id=uuid.uuid4(),
        knowledge_base_id=env.kb.id,
        created_by_id=env.owner.id,
        enabled=True,
        target_size=100,
        dataset_id=dataset.id,
        last_result={"rotation_status": "blocked", "error": "source_or_policy_unavailable", "used_sample_ids": [str(s1.id), str(s2.id)]},
    )
    db.add(policy)
    await db.commit()

    # Non-operations roles (KB reader, or KB owner without workspace manager role) cannot access /data/supply.
    assert _client(db, env.reader).get(f"/api/v1/data/supply?knowledge_base_id={env.kb.id}").status_code == 403
    assert _client(db, env.kb_owner_member).get(f"/api/v1/data/supply?knowledge_base_id={env.kb.id}").status_code == 403

    # Delete source message of s2 to simulate user deletion / source invalidation.
    db.session.delete(msg2)
    await db.commit()

    owner_client = _client(db, env.owner)
    resp = owner_client.get(f"/api/v1/data/supply?knowledge_base_id={env.kb.id}")
    assert resp.status_code == 200
    body = resp.json()
    # Internal used_sample_ids must never leak.
    assert "used_sample_ids" not in body["evaluation_supply"]["sampling"]
    assert body["evaluation_supply"]["sample_pool"]["visible_annotated"] == 1
    assert body["evaluation_supply"]["sample_pool"]["revoked_or_unavailable"] == 1
    preflight = body["evaluation_supply"]["online_draft_preflight"]
    assert preflight["revoked_or_invalid_cases"] == 1
    assert "revoked_sources_in_draft" in preflight["blocking_reasons"]
    assert preflight["acceptance_ready"] is False

    # Repair online draft -> evicts revoked case without exposing content and clears blocked error.
    repair_resp = owner_client.post(f"/api/v1/data/supply/{env.kb.id}/repair-draft")
    assert repair_resp.status_code == 200
    repaired = repair_resp.json()
    assert repaired["evicted_cases"] == 1
    assert repaired["retained_cases"] == 1

    resp_after = owner_client.get(f"/api/v1/data/supply?knowledge_base_id={env.kb.id}").json()
    assert resp_after["evaluation_supply"]["online_draft_preflight"]["revoked_or_invalid_cases"] == 0
    assert resp_after["evaluation_supply"]["sampling"]["blocked_error"] is None


@pytest.mark.asyncio
async def test_collect_upgrades_existing_message_sample_when_feedback_arrives(db, env):
    sample, answer_msg, conv = await _make_annotated_sample(db, env, question="企业邮箱密码过期怎么重置？")
    assert sample.source_kind == "message"
    policy = EvaluationSamplingPolicy(
        id=uuid.uuid4(),
        knowledge_base_id=env.kb.id,
        created_by_id=env.owner.id,
        enabled=True,
        target_size=100,
        next_refresh_at=datetime.now() + timedelta(days=3),
        last_result={},
    )
    db.add(policy)
    fb = FeedbackCase(
        id=uuid.uuid4(),
        workspace_id=env.workspace.id,
        knowledge_base_id=env.kb.id,
        conversation_id=conv.id,
        message_id=answer_msg.id,
        reporter_id=env.author.id,
        source_kind="issue_report",
        status="open",
        question_text="企业邮箱密码过期怎么重置？",
        answer_text="回答",
    )
    db.add(fb)
    await db.commit()

    res = await ops.collect_samples(db, env.owner, env.kb.id)
    assert res["upgraded_feedback"] == 1
    assert res["collected"] == 0  # Same message is NOT double-counted!
    await db.refresh(sample)
    assert sample.source_kind == "feedback"
    assert sample.snapshot["feedback_case_id"] == str(fb.id)
    assert sample.annotation["source_kind"] == "feedback"


@pytest.mark.asyncio
async def test_snapshot_requirement_and_anchor_binding_for_knowledge_mode_agent(db, env):
    assert dataset_requires_snapshot("agent", [{"case_id": "a1", "knowledge_mode": "empty_fixture"}]) is False
    assert dataset_requires_snapshot("agent", [{"case_id": "a2", "knowledge_mode": "snapshot"}]) is True
    assert dataset_requires_snapshot("mixed", [{"case_id": "a3", "kind": "agent", "knowledge_mode": "snapshot"}]) is True

    doc = Document(
        id=uuid.uuid4(),
        knowledge_base_id=env.kb.id,
        filename="vpn-policy.md",
        mime_type="text/markdown",
        status="indexed",
    )
    ver = DocumentVersion(
        id=uuid.uuid4(),
        document_id=doc.id,
        version_no=1,
        file_path="vpn-policy.md",
        file_hash="h1",
        normalized_text_hash="t1",
        size_bytes=120,
        index_status="indexed",
        quality_status="passed",
        publish_status="published",
        is_current=True,
        parse_metadata={"embedding_identity": {"embedding_provider": "dev", "embedding_model": "dev", "embedding_dim": 1536, "embedding_connection_id": None, "endpoint_hash": "e1"}},
    )
    doc.current_version_id = ver.id
    db.add(doc)
    db.add(ver)
    db.add(Chunk(
        id=uuid.uuid4(),
        document_id=doc.id,
        document_version_id=ver.id,
        knowledge_base_id=env.kb.id,
        seq=1,
        content="高优先级 VPN 故障按 P1 处理，首次响应时间为 15 分钟。",
    ))
    manifest = {
        "versions": [
            {
                "document_id": str(doc.id),
                "version_id": str(ver.id),
                "version_no": 1,
                "text_sha256": "t1",
                "file_hash": "h1",
                "embedding_identity": ver.parse_metadata["embedding_identity"],
            }
        ],
        "business_date": date.today().isoformat(),
        "embedding_identity": ver.parse_metadata["embedding_identity"],
    }
    snap = KnowledgeSnapshot(
        id=uuid.uuid4(),
        knowledge_base_id=env.kb.id,
        created_by_id=env.owner.id,
        name="VPN快照",
        business_date=date.today(),
        manifest=manifest,
        content_hash=sha256(manifest),
        status="available",
    )
    db.add(snap)

    ds = EvalDataset(
        id=uuid.uuid4(),
        knowledge_base_id=env.kb.id,
        name="Agent知识联动集",
        kind="agent",
        draft_cases=[
            {
                "case_id": "agent-know-1",
                "question": "查询高优 VPN 故障响应时间，并查看 IT-101 状态",
                "knowledge_mode": "snapshot",
                "evidence_anchors": ["高优先级 VPN 故障按 P1 处理，首次响应时间为 15 分钟"],
                "expected_answer": "说明 P1 首次响应 15 分钟，且 IT-101 状态为 open",
                "expected": {
                    "steps": [
                        {"tool": "search_knowledge", "arguments": {"query": "高优 VPN 故障响应时间", "top_k": 5}},
                        {"tool": "get_ticket", "arguments": {"ticket_key": "IT-101"}},
                    ],
                    "ticket_fields": {"IT-101": {"status": "open"}},
                    "final_status": "completed",
                    "write_calls": 0,
                },
            }
        ],
        evaluation_config=EvaluationConfig(dataset_role="development").model_dump(),
    )
    db.add(ds)
    await db.commit()

    # Publishing without snapshot_id MUST fail with snapshot_required!
    with pytest.raises(ValueError, match="snapshot_required"):
        await publish_dataset(db, ds, None, user=env.owner)

    # Publishing with snapshot_id binds plain-string evidence_anchors to the unique document in snapshot!
    published = await publish_dataset(db, ds, snap.id, user=env.owner)
    assert published.snapshot_id == snap.id
    bound_anchor = published.cases[0]["evidence_anchors"][0]
    assert bound_anchor["document_id"] == str(doc.id)
    assert "15 分钟" in bound_anchor["quote"]

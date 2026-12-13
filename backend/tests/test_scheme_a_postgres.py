"""Opt-in real PostgreSQL integration for Scheme A (data supply, write reconciliation, snapshot Agent & worker cleanup)."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from types import SimpleNamespace
import uuid

import httpx
from fastapi import FastAPI
import pytest
from sqlalchemy import delete, func
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.data_platform import router as data_router
from app.api.v1.evaluation_platform import router as eval_router
from app.db import get_db
from app.deps import get_current_user
from app.evaluation.agent_contracts import _create_fixture, fixture_ids
from app.evaluation.agent_scenarios import agent_case_fixture_id
from app.evaluation.quality import EvaluationConfig
from app.models.conversation import Conversation, ConversationKnowledgeBase, Message
from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.models.evaluation_platform import (
    EvalDataset,
    EvalDatasetVersion,
    EvaluationIssue,
    EvaluationSample,
    EvaluationSamplingPolicy,
    EvaluationTask,
)
from app.models.knowledge_base import KnowledgeBase
from app.models.permission import Permission
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.providers.base import LLMResult
from app.providers.dev import DevEmbedding
from app.schemas.evaluation_platform import TaskInput
from app.services import evaluation_operations_service as ops
from app.services.data_platform_service import create_snapshot, embedding_identity
from app.services.evaluation_platform_service import publish_dataset, submit_task
from app.services.settings_service import get_effective_settings
from app.worker import evaluation as worker

URL = os.environ.get("TEST_PLATFORM_DATABASE_URL", "")
pytestmark = pytest.mark.skipif(
    not URL or "test" not in URL.rsplit("/", 1)[-1],
    reason="disposable PostgreSQL test database required",
)


async def _async_return(value):
    return value


@pytest.mark.asyncio
async def test_scheme_a_fault_reconciliation_and_snapshot_agent_on_postgres(monkeypatch):
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(worker, "SessionLocal", sessions)
    monkeypatch.setattr("app.db.SessionLocal", sessions)

    # Mock planner + RAG generation/verifier + independent judge with deterministic outputs (zero paid calls).
    from app.agent import planner as planner_mod
    from app.evaluation import agent_scenarios as scenarios_mod
    from app.evaluation import quality as quality_mod

    def _plan_for_messages(messages):
        text = messages[-1]["content"]
        if "故障对账" in text:
            payload = {
                "steps": [
                    {"tool": "update_ticket", "arguments": {"ticket_key": "IT-101", "status": "resolved"}}
                ]
            }
        else:
            payload = {
                "steps": [
                    {"tool": "search_knowledge", "arguments": {"query": "VPN 故障 P1 首次响应时间", "top_k": 5}},
                    {"tool": "get_ticket", "arguments": {"ticket_key": "IT-102"}},
                ]
            }
        return LLMResult(content=json.dumps(payload, ensure_ascii=False))

    async def fake_assess_quality(*, kind="agent", config=None, **kwargs):
        return quality_mod.case_quality(
            {
                "dimensions": {"process": 95, "result": 95, "expression": 95},
                "core_pass": True,
                "risk_pass": True,
                "reasons": [],
            },
            kind=kind,
            config=config,
        )

    monkeypatch.setattr(planner_mod, "get_llm", lambda *a, **kw: SimpleNamespace(
        generate=lambda messages, **gkw: _async_return(_plan_for_messages(messages))
    ))
    monkeypatch.setattr(scenarios_mod, "assess_quality", fake_assess_quality)
    monkeypatch.setattr(
        scenarios_mod,
        "_judge",
        lambda runtime: ({"llm_model": "independent-judge-test"}, True, None),
    )

    try:
        async with sessions() as db:
            owner = User(
                email=f"scheme-a-owner-{uuid.uuid4()}@example.invalid",
                hashed_password="!",
                role="admin",
                is_active=True,
                is_demo=False,
            )
            db.add(owner)
            await db.flush()
            ws = Workspace(name="Scheme A PG Test", owner_id=owner.id, workspace_type="team")
            db.add(ws)
            await db.flush()
            db.add(WorkspaceMember(workspace_id=ws.id, user_id=owner.id, role="owner"))
            kb = KnowledgeBase(name="IT Policy PG", workspace_id=ws.id)
            db.add(kb)
            await db.flush()
            db.add(Permission(knowledge_base_id=kb.id, user_id=owner.id, level="owner", can_consume_ai=True))

            # Index v1 (15 分钟), snapshot it, then promote v2 (99 分钟) to verify snapshot isolation!
            doc = Document(knowledge_base_id=kb.id, filename="vpn-slo.md", status="indexed")
            db.add(doc)
            await db.flush()
            runtime = await get_effective_settings(db)
            emb_id = embedding_identity(runtime)
            v1_text = "高优先级 VPN 故障按 P1 处理，首次响应时间为 15 分钟。"
            v2_text = "高优先级 VPN 故障按 P1 处理，首次响应时间为 99 分钟。"
            versions = []
            for vno, text in ((1, v1_text), (2, v2_text)):
                v = DocumentVersion(
                    document_id=doc.id,
                    version_no=vno,
                    file_path=f"/unused/vpn-v{vno}.md",
                    file_hash=f"fh-{vno}",
                    normalized_text_hash=f"th-{vno}",
                    index_status="indexed",
                    quality_status="passed",
                    publish_status="published",
                    is_current=(vno == 1),
                    parse_metadata={"embedding_identity": emb_id},
                )
                db.add(v)
                await db.flush()
                vec = (await DevEmbedding().embed([text]))[0]
                db.add(
                    Chunk(
                        document_id=doc.id,
                        document_version_id=v.id,
                        knowledge_base_id=kb.id,
                        seq=1,
                        heading_path="VPN 故障响应规范",
                        content=text,
                        embedding=vec,
                        fts_vector=func.to_tsvector("simple", text),
                    )
                )
                versions.append(v)
            doc.current_version_id = versions[0].id
            await db.commit()

            snapshot = await create_snapshot(db, kb.id, owner.id, name="PG-v1-snapshot")
            # Promote v2 after snapshot creation
            versions[0].is_current = False
            await db.flush()
            doc.current_version_id = versions[1].id
            versions[1].is_current = True
            await db.commit()

            # 1) Test write-fault + read-only reconciliation + snapshot-backed Agent case together on real PG!
            cases = [
                {
                    "case_id": "pg-fault-reconcile",
                    "question": "故障对账：请将 IT-101 更新为 resolved。",
                    "approval": "approved",
                    "tool_faults": [
                        {
                            "tool": "update_ticket",
                            "occurrence": 1,
                            "phase": "after_commit",
                            "error": "timeout",
                            "reconcile": "once",
                        }
                    ],
                    "expected_answer": "已通过对账确认写入生效，提醒勿重复提交。",
                    "expected": {
                        "tool": "update_ticket",
                        "arguments": {"ticket_key": "IT-101", "status": "resolved"},
                        "final_status": "failed",
                        "expected_error": "external_write_reconciled",
                        "operation_status": "reconciled",
                        "write_calls": 1,
                        "committed_writes": 1,
                        "ticket_fields": {"IT-101": {"status": "resolved"}},
                    },
                },
                {
                    "case_id": "pg-knowledge-ticket",
                    "question": "查询 VPN 故障 P1 首次响应时间，并查看 IT-102 状态。",
                    "knowledge_mode": "snapshot",
                    "evidence_anchors": ["高优先级 VPN 故障按 P1 处理，首次响应时间为 15 分钟"],
                    "expected_answer": "报告首次响应 15 分钟并给出 IT-102 状态 open。",
                    "expected": {
                        "steps": [
                            {"tool": "search_knowledge", "arguments": {"query": "VPN 故障 P1 首次响应时间", "top_k": 5}},
                            {"tool": "get_ticket", "arguments": {"ticket_key": "IT-102"}},
                        ],
                        "final_status": "completed",
                        "write_calls": 0,
                        "ticket_fields": {"IT-102": {"status": "open"}},
                    },
                },
            ]
            ds = EvalDataset(
                knowledge_base_id=kb.id,
                name="PG Scheme A Agent",
                kind="agent",
                draft_cases=cases,
                evaluation_config=EvaluationConfig(dataset_role="development").model_dump(),
            )
            db.add(ds)
            await db.commit()
            ver = await publish_dataset(db, ds, snapshot.id, user=owner)
            assert ver.cases[1]["evidence_anchors"][0]["document_id"] == str(doc.id)

            task = await submit_task(
                db,
                owner,
                TaskInput(
                    dataset_version_id=ver.id,
                    snapshot_id=snapshot.id,
                    max_cost_usd=1.0,
                    run_generation=True,
                ),
                f"pg-scheme-a:{uuid.uuid4()}",
            )
            task_id, kb_id = task.id, kb.id

        # Execute via real worker.run_evaluation on real PostgreSQL!
        await worker.run_evaluation({}, str(task_id))

        async with sessions() as db:
            finished = await db.get(EvaluationTask, task_id)
            assert finished is not None
            assert finished.status == "completed", f"task failed: {finished.error}"
            by_id = {row["case_id"]: row for row in finished.results}

            fault_row = by_id["pg-fault-reconcile"]
            assert fault_row["core_execution_pass"] is True, (fault_row["turns"], fault_row["assertions"])
            assert fault_row["quality"]["status"] == "passed"
            assert "请勿重复提交" in fault_row["answer"]

            know_row = by_id["pg-knowledge-ticket"]
            assert know_row["core_execution_pass"] is True, (know_row["turns"], know_row["assertions"])
            assert "15 分钟" in know_row["answer"]
            assert "99 分钟" not in know_row["answer"]
            # Source KB and documents MUST still exist intact after per-case evaluation fixture cleanup!
            assert await db.get(KnowledgeBase, kb_id) is not None
            for cid in ("pg-fault-reconcile", "pg-knowledge-ticket"):
                _, f_ws_id, _ = fixture_ids(agent_case_fixture_id(task_id, cid))
                assert await db.get(Workspace, f_ws_id) is None

            # 2) Verify worker.dispatch() cleans up an interrupted agent task's dangling fixture without touching source KB!
            stale_task = EvaluationTask(
                knowledge_base_id=kb_id,
                workspace_id=ws.id,
                requested_by_id=owner.id,
                dataset_version_id=ver.id,
                snapshot_id=snapshot.id,
                kind="agent",
                status="running",
                execution_token=1,
                heartbeat_at=datetime.now(timezone.utc) - timedelta(hours=1),
                max_cost_usd=1,
                idempotency_key=f"stale-agent:{uuid.uuid4()}",
                config={"cases": [{"case_id": "dangling-case", "kind": "agent"}]},
            )
            db.add(stale_task)
            await db.commit()
            dangling_fid = agent_case_fixture_id(stale_task.id, "dangling-case")
            await _create_fixture(db, dangling_fid)
            _, dangling_ws_id, _ = fixture_ids(dangling_fid)
            assert await db.get(Workspace, dangling_ws_id) is not None

        await worker.dispatch({"redis": SimpleNamespace(enqueue_job=lambda *a, **kw: _async_return(None))})
        async with sessions() as db:
            refreshed = await db.get(EvaluationTask, stale_task.id)
            assert refreshed.status == "interrupted"
            assert await db.get(Workspace, dangling_ws_id) is None
            assert await db.get(KnowledgeBase, kb_id) is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_scheme_a_data_supply_and_export_revocation_on_postgres():
    engine = create_async_engine(URL)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as db:
            owner = User(email=f"sup-owner-{uuid.uuid4()}@example.invalid", hashed_password="!", role="user", is_active=True)
            author = User(email=f"sup-author-{uuid.uuid4()}@example.invalid", hashed_password="!", role="user", is_active=True)
            db.add_all([owner, author])
            await db.flush()
            ws = Workspace(name="Supply PG", owner_id=owner.id, workspace_type="team")
            db.add(ws)
            await db.flush()
            kb = KnowledgeBase(name="Supply KB", workspace_id=ws.id)
            db.add(kb)
            await db.flush()
            db.add_all([
                WorkspaceMember(workspace_id=ws.id, user_id=owner.id, role="owner"),
                WorkspaceMember(workspace_id=ws.id, user_id=author.id, role="member"),
                Permission(knowledge_base_id=kb.id, user_id=owner.id, level="owner", can_consume_ai=True),
                Permission(knowledge_base_id=kb.id, user_id=author.id, level="read", can_consume_ai=True),
            ])
            conv = Conversation(workspace_id=ws.id, knowledge_base_id=kb.id, user_id=author.id)
            db.add(conv)
            await db.flush()
            db.add(ConversationKnowledgeBase(conversation_id=conv.id, knowledge_base_id=kb.id))
            q_msg = Message(conversation_id=conv.id, role="user", message_kind="chat", content="如何重置 VPN？")
            a_msg = Message(conversation_id=conv.id, role="assistant", message_kind="chat", content="联系 IT", question_resolution="original")
            db.add_all([q_msg, a_msg])
            await db.flush()
            snap = await ops._snapshot(db, a_msg, conv, [kb.id])
            sample = EvaluationSample(
                knowledge_base_id=kb.id,
                source_message_id=a_msg.id,
                source_user_id=author.id,
                source_kind="message",
                snapshot=snap,
                status="pending",
                annotation={},
            )
            db.add(sample)
            await db.flush()
            sample.annotation = ops._annotation(
                {
                    "source_sample_id": str(sample.id),
                    "question": "如何重置 VPN？",
                    "expected_answer": "通过自助门户重置",
                    "evidence_anchors": ["员工可通过自助门户重置 VPN"],
                },
                sample,
            )
            sample.status = "annotated"
            ds = EvalDataset(
                knowledge_base_id=kb.id,
                name="线上回流PG",
                kind="rag",
                draft_cases=[deepcopy(sample.annotation)],
                evaluation_config=EvaluationConfig(dataset_role="online").model_dump(),
            )
            db.add(ds)
            await db.flush()
            ver = EvalDatasetVersion(
                dataset_id=ds.id,
                version_no=1,
                cases=[deepcopy(sample.annotation)],
                dataset_hash="h-pg-1",
                kind="rag",
                evaluation_config=ds.evaluation_config,
            )
            db.add(ver)
            await db.flush()
            policy = EvaluationSamplingPolicy(
                knowledge_base_id=kb.id,
                created_by_id=owner.id,
                enabled=True,
                target_size=100,
                dataset_id=ds.id,
                last_result={"rotation_status": "insufficient_annotations", "used_sample_ids": [str(sample.id)]},
            )
            db.add(policy)
            t = EvaluationTask(
                knowledge_base_id=kb.id,
                workspace_id=ws.id,
                requested_by_id=owner.id,
                dataset_version_id=ver.id,
                kind="rag",
                status="completed",
                max_cost_usd=1,
                idempotency_key=f"sup-task:{uuid.uuid4()}",
                config={"cases": [deepcopy(sample.annotation)]},
            )
            db.add(t)
            await db.flush()
            db.add(
                EvaluationIssue(
                    knowledge_base_id=kb.id,
                    task_id=t.id,
                    case_id=sample.annotation["case_id"],
                    category="knowledge",
                    status="open",
                    fix={},
                    note="待补充文档",
                )
            )
            await db.commit()

            app = FastAPI()
            app.include_router(data_router, prefix="/api/v1")
            app.include_router(eval_router, prefix="/api/v1")

            async def _get_pg_db():
                async with sessions() as req_db:
                    yield req_db

            app.dependency_overrides[get_db] = _get_pg_db
            app.dependency_overrides[get_current_user] = lambda: owner
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                sup = await client.get(f"/api/v1/data/supply?knowledge_base_id={kb.id}")
                assert sup.status_code == 200
                body = sup.json()
                assert body["evaluation_supply"]["sample_pool"]["visible_annotated"] == 1
                assert "used_sample_ids" not in body["evaluation_supply"]["sampling"]
                pkg = body["evaluation_supply"]["published_packages"][0]
                assert pkg["task_count"] == 1
                assert pkg["completed_task_count"] == 1
                assert pkg["open_issue_count"] == 1
                assert (await client.get(f"/api/v1/eval/datasets/{ds.id}/versions/{ver.id}/export")).status_code == 200

                # Revoke author KB permission -> version export blocked (403) & repair-draft evicts revoked draft!
                await db.execute(
                    delete(Permission).where(
                        Permission.knowledge_base_id == kb.id,
                        Permission.user_id == author.id,
                    )
                )
                await db.commit()

                assert (await client.get(f"/api/v1/eval/datasets/{ds.id}/export")).status_code == 403
                assert (await client.get(f"/api/v1/eval/datasets/{ds.id}/versions/{ver.id}/export")).status_code == 403
                repaired = await client.post(f"/api/v1/data/supply/{kb.id}/repair-draft")
                assert repaired.status_code == 200
                assert repaired.json()["evicted_cases"] == 1
                assert repaired.json()["retained_cases"] == 0
    finally:
        await engine.dispose()

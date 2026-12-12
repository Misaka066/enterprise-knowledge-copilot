"""Regression boundaries for answer history, remediation and evaluation."""

import asyncio
import os
import uuid
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.v1.chat import _conversation_detail
from app.api.v1.feedback_cases import _case_error
from app.api.v1.ingest_jobs import retry_job
from app.evaluation.eligibility import (
    AcceptanceConflict,
    development_conflicts,
    overlaps,
    validate_execution,
    validate_frozen_task,
)
from app.models.chunk import Chunk
from app.models.conversation import Conversation, ConversationKnowledgeBase
from app.models.document import Document, DocumentVersion
from app.models.evaluation_platform import EvaluationTask
from app.models.feedback import FeedbackCase
from app.models.ingest_job import IngestJob
from app.models.knowledge_base import KnowledgeBase
from app.models.user import User
from app.models.workspace import Workspace
from app.providers.registry import _route_id
from app.services import chat_service, document_service
from app.services import feedback_case_service as feedback
from app.services.evaluation_experiment_service import experiment_status, reserve_domain
from app.services.public_diagnostics import public_payload
from tests.test_feedback_cases import _candidate, _completed, _verification


def test_generation_and_acceptance_eligibility():
    cases = [{"case_id": "case"}]
    validate_execution("rag", cases, False)
    with pytest.raises(ValueError, match="experiment_requires_fixed_route"):
        validate_frozen_task(
            SimpleNamespace(config={"purpose": "acceptance", "runtime": {"rerank_fallbacks": [{}]}})
        )
    for kind in ("agent", "mixed", "rag"):
        with pytest.raises(ValueError, match="scenario_generation_required"):
            validate_execution(
                kind, [{"turns": [{"question": "q"}]}] if kind == "rag" else cases, False
            )
    for params, error in [
        ({"selected": ["case"]}, "complete_dataset"),
        ({"mode": "replay"}, "full_labeled_dataset"),
        ({"role": "development"}, "full_labeled_dataset"),
        ({"domain": None}, "shared_budget_domain"),
    ]:
        with pytest.raises(ValueError, match=error):
            validate_execution(
                "rag",
                cases,
                True,
                purpose="acceptance",
                **({"role": "online", "domain": "id"} | params),
            )


def test_conflicts_show_only_ids_and_reasons():
    rows = [
        {"case_id": "a", "source_sample_id": "sample"},
        {"case_id": "b", "source_message_id": "m"},
        {"case_id": "c", "question": "如何提交报销申请"},
        {"case_id": "d", "question": "0123456789abcdefghijk"},
    ]
    previous = [
        {
            "source_sample_id": "sample",
            "source_message_id": "m",
            "turns": [{"question": "如何提交报销申请"}],
            "question": "0123456789abcdefghijX",
        }
    ]
    assert overlaps(rows, previous) == [
        {"case_id": key, "reason": reason}
        for key, reason in zip(
            "abcd", ["source_sample", "source_message", "question", "near_duplicate"]
        )
    ]


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        (["completed", "completed"], "completed"),
        (["completed", "interrupted"], "incomplete"),
        (["failed", "completed"], "incomplete"),
        (["cancelled", "cancelled"], "cancelled"),
        (["failed", "running"], "running"),
        (["cancel_requested", "completed"], "running"),
        (["completed"], "missing_tasks"),
    ],
)
def test_experiment_terminal_status_uses_both_variants(states, expected):
    experiment = SimpleNamespace(definition={"repeats": 1}, status="running")
    tasks = [
        SimpleNamespace(variant=variant, repeat=0, status=state)
        for variant, state in zip("AB", states)
    ]
    assert experiment_status(experiment, tasks) == expected


def test_route_and_diagnostics_isolation():
    runtime = {"llm_connection_id": "one"}
    assert _route_id(runtime, "provider", "A", "llm") != _route_id(runtime, "provider", "B", "llm")
    event = {
        "result": {"ticket_key": "T-1", "steps": [{"_timing": {}, "token_in": 12}]},
        "execution": {"path": "rag", "private_new_field": 1},
        "model_cost": 12,
    }
    assert public_payload(event) == {
        "result": {"ticket_key": "T-1", "steps": [{}]},
        "execution": {"path": "rag"},
    }
    assert event["model_cost"] == 12
    trace = chat_service._failure_trace(
        "报销",
        "generation_failed",
        {
            "invocations": [{"purpose": "answer", "status": "failed", "prompt": "secret"}],
            "failover_events": [{"reason": "timeout"}],
        },
    )
    assert trace["failover_count"] == 1
    assert trace["stages"][-1]["status"] == "failed"
    assert "secret" not in str(trace)


@pytest_asyncio.fixture
async def scope(tmp_path):
    url = os.environ.get("TEST_PLATFORM_DATABASE_URL", "")
    if "test" not in url.rsplit("/", 1)[-1]:
        pytest.skip("disposable PostgreSQL required")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as db:
            user = User(email=f"{uuid.uuid4()}@example.invalid", hashed_password="!", role="admin")
            db.add(user)
            await db.flush()
            workspace = Workspace(name="recovery", owner_id=user.id)
            db.add(workspace)
            await db.flush()
            kb = KnowledgeBase(name="policies", workspace_id=workspace.id)
            db.add(kb)
            await db.flush()
            doc = Document(knowledge_base_id=kb.id, filename="policy.md", status="indexed")
            db.add(doc)
            await db.flush()
            versions = []
            for number in (1, 2):
                path = tmp_path / str(number)
                path.write_text(f"policy {number}")
                version = DocumentVersion(
                    document_id=doc.id,
                    version_no=number,
                    file_path=str(path),
                    file_hash=str(number),
                    normalized_text_hash=str(number),
                    is_current=number == 1,
                    scan_status="clean",
                    index_status="indexed",
                    quality_status="passed",
                )
                db.add(version)
                versions.append(version)
            await db.flush()
            doc.current_version_id = versions[0].id
            await db.commit()
            yield SimpleNamespace(
                db=db,
                sessions=sessions,
                user=user,
                kb=kb,
                doc=doc,
                current=versions[0],
                candidate=versions[1],
            )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_missing_first_citation_does_not_renumber_second(scope):
    db = scope.db
    conv = Conversation(
        workspace_id=scope.kb.workspace_id, user_id=scope.user.id, knowledge_base_id=scope.kb.id
    )
    db.add(conv)
    await db.flush()
    db.add(ConversationKnowledgeBase(conversation_id=conv.id, knowledge_base_id=scope.kb.id))
    first, second = [
        replace(
            _candidate(scope.current.id), knowledge_base_id=scope.kb.id, document_id=scope.doc.id
        )
        for _ in range(2)
    ]
    db.add(
        Chunk(
            id=second.chunk_id,
            content=second.content,
            knowledge_base_id=scope.kb.id,
            document_id=scope.doc.id,
            document_version_id=scope.current.id,
        )
    )
    await db.commit()
    _, live = await chat_service.save_assistant_message(
        conv.id,
        "规则 [1]，例外 [2]",
        [],
        [first, second],
        10,
        aligned_candidates=[first, second],
        verification_status="supported",
        db=db,
        cost=0,
    )
    assert [c["citation_index"] for c in live] == [1, 2]
    assert live[0]["chunk_id"] is None
    message = (await _conversation_detail(conv, db)).messages[0]
    assert message.verification_reason == "citation_source_changed"
    assert [(c.citation_index, c.chunk_id) for c in message.citations] == [
        (1, None),
        (2, second.chunk_id),
    ]


@pytest.mark.asyncio
async def test_manual_retry_waits_then_dispatches_original_candidate_once(scope, monkeypatch):
    db = scope.db
    source = IngestJob(
        document_id=scope.doc.id,
        document_version_id=scope.candidate.id,
        status="failed",
        type="ingest",
        failure_kind="auto_retry",
        retryable=True,
    )
    db.add(source)
    await db.commit()
    monkeypatch.setattr("app.db.SessionLocal", scope.sessions)
    enqueue = AsyncMock()
    monkeypatch.setattr(document_service, "enqueue_ingest", enqueue)
    with pytest.raises(HTTPException) as error:
        await retry_job(source.id, scope.user, db)
    assert error.value.status_code == 409
    enqueue.assert_not_called()
    source.retryable = False
    source.failure_kind = "exhausted"
    await db.commit()

    async def retry():
        async with scope.sessions() as session:
            return await retry_job(source.id, scope.user, session)

    a, b = await asyncio.gather(retry(), retry())
    assert a.id == b.id and a.retry_of_id == source.id
    assert a.document_version_id == scope.candidate.id and a.type == "ingest"
    enqueue.assert_awaited_once_with(str(a.id))
    await db.refresh(scope.doc)
    assert scope.doc.current_version_id == scope.current.id


@pytest.mark.asyncio
@pytest.mark.parametrize("publish_during_run", [False, True])
async def test_regression_cannot_pass_after_publish_or_close_after_expiry(
    scope, publish_during_run
):
    db = scope.db
    case = FeedbackCase(
        workspace_id=scope.kb.workspace_id,
        knowledge_base_id=scope.kb.id,
        status="fixed",
        regression_question="首次接入？",
        linked_document_id=scope.doc.id,
        linked_document_version_id=scope.current.id,
        linked_min_version_no=1,
    )
    scope.candidate.publish_status = "pending"
    db.add(case)
    await db.commit()

    async def stream(request):
        if publish_during_run:
            async with scope.sessions() as other:
                version = await other.get(DocumentVersion, scope.candidate.id)
                await document_service.publish_document_version(
                    other,
                    version,
                    decision="publish",
                    reason="更新",
                    idempotency_key=str(uuid.uuid4()),
                    actor_id=scope.user.id,
                )
        hit = replace(
            _candidate(scope.current.id), document_id=scope.doc.id, knowledge_base_id=scope.kb.id
        )
        yield _completed(_verification("supported", [hit]))

    run = feedback.run_case_regression(
        db,
        case,
        mode="answer",
        runtime_settings={},
        engine=SimpleNamespace(stream=stream),
        actor_id=scope.user.id,
    )
    if publish_during_run:
        with pytest.raises(feedback.InvalidFeedbackCaseTransition, match="regression_superseded"):
            await run
    else:
        assert (await run).regression_status == "passed"
        scope.doc.effective_until = feedback.business_today() - timedelta(days=1)
        await db.commit()
        with pytest.raises(
            feedback.InvalidFeedbackCaseTransition, match="regression_evidence_changed"
        ) as error:
            await feedback.transition_case(
                db, case, to_status="resolved", actor_id=scope.user.id, idempotency_key="close"
            )
        response = _case_error(error.value)
        assert response.status_code == 409
        assert response.detail["stale_reason"] == "evidence_expired"
        assert "已过期" in response.detail["message"]
        assert case.regression_detail["stale_reason"] == "evidence_expired"
    await db.refresh(case)
    assert case.status == "fixed" and case.regression_status == "not_run"


@pytest.mark.asyncio
async def test_superseding_policy_takes_effect_only_on_its_first_day(scope):
    db = scope.db
    case = FeedbackCase(
        workspace_id=scope.kb.workspace_id,
        knowledge_base_id=scope.kb.id,
        status="fixed",
        regression_question="补贴何时发放？",
    )
    current_day = feedback.business_today()
    successor = Document(
        knowledge_base_id=scope.kb.id, filename="policy-2027.md",
        supersedes_document_id=scope.doc.id, effective_from=current_day + timedelta(days=1),
    )
    db.add_all([case, successor])
    await db.flush()
    replacement = DocumentVersion(
        document_id=successor.id, version_no=1, file_path="not-read", file_hash="new",
        normalized_text_hash="new", is_current=True, index_status="indexed",
    )
    db.add(replacement)
    await db.flush()
    successor.current_version_id = replacement.id
    detail = {
        "mode": "answer", "version_ids": [str(scope.current.id)],
        "scope_knowledge_base_ids": [str(scope.kb.id)], "linked_version_cited": True,
        "question_hash": feedback._question_identity(case),
    }
    await db.commit()
    assert await feedback.stale_evidence_reason(db, case, detail) is None
    successor.effective_from = current_day
    await db.commit()
    assert await feedback.stale_evidence_reason(db, case, detail) == "evidence_superseded"


@pytest.mark.asyncio
async def test_publication_facet_keeps_non_latest_pending_versions(scope):
    from app.services.data_platform_service import get_data_overview, list_assets

    scope.candidate.publish_status = "pending"
    for number, status in [(3, "pending"), (4, "rejected")]:
        scope.db.add(
            DocumentVersion(
                document_id=scope.doc.id,
                version_no=number,
                file_path="/unused",
                file_hash=str(number),
                normalized_text_hash=str(number),
                publish_status=status,
                is_current=False,
            )
        )
    await scope.db.commit()
    overview = await get_data_overview(scope.db, [scope.kb.id])
    assert overview["assets"]["candidate_pending"] == 2
    assert overview["assets"]["governance_todo"] == 1
    rows = await list_assets(scope.db, [scope.kb.id], facet="publication")
    assert len(rows) == 1 and rows[0]["pending_versions"] == [2, 3]
    assert rows[0]["version_no"] == 1 and rows[0]["candidate_version_no"] == 4


@pytest.mark.asyncio
async def test_started_unbudgeted_development_blocks_acceptance_before_reservation(scope):
    db = scope.db
    rows = [{"question": "如何申请报销？", "case_id": "A"}]
    development = EvaluationTask(
        knowledge_base_id=scope.kb.id,
        workspace_id=scope.kb.workspace_id,
        requested_by_id=scope.user.id,
        idempotency_key="dev",
        max_cost_usd=1,
        started_at=datetime.now(timezone.utc),
        status="interrupted",
        config={"cases": rows},
    )
    db.add(development)
    await db.commit()
    acceptance = SimpleNamespace(
        kind="rag",
        budget_domain_id=uuid.uuid4(),
        knowledge_base_id=scope.kb.id,
        config={
            "purpose": "acceptance",
            "cases": rows,
            "run_generation": True,
            "evaluation_config": {"dataset_role": "online"},
        },
    )
    with pytest.raises(AcceptanceConflict) as error:
        await reserve_domain(db, acceptance, object())
    assert error.value.detail["conflicts"] == [{"case_id": "A", "reason": "question"}]
    assert await development_conflicts(db, scope.kb.id, rows, viewer=scope.user) == [
        {"case_id": "A", "reason": "question", "source_task_id": str(development.id)}
    ]
    # An old task may still block reuse after the underlying sample disappears.
    # Its identity must then be hidden, just as in the task list.
    development.config = {"cases": [*rows, {"source_sample_id": str(uuid.uuid4())}]}
    await db.commit()
    assert await development_conflicts(db, scope.kb.id, rows, viewer=scope.user) == [
        {"case_id": "A", "reason": "question"}
    ]

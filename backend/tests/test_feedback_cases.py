"""O-02 intake queue: case lifecycle, regression gate, privacy boundary."""

import unittest
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

from app.api.v1.feedback_cases import (
    _case_error,
    _load_case,
    create_feedback_case_eval_question,
    list_feedback_cases,
    regression_request_key,
    run_feedback_case_regression,
    transition_feedback_case,
    update_feedback_case,
)
from app.models.model_cost import ModelCostEntry
from app.models.conversation import Citation, Conversation, Message
from app.models.feedback import Feedback, FeedbackCase
from app.models.workspace import WorkspaceMember
from app.rag.execution import RagCompleted
from app.rag.verifier import VerificationResult
from app.retrieval.vector_search import Candidate
from app.schemas.feedback import (
    FeedbackCaseEvalQuestionRequest,
    FeedbackCaseRegressionRequest,
    FeedbackCaseTransition,
    FeedbackCaseUpdate,
)
from app.services import feedback_case_service as service
from app.services.feedback_case_service import (
    REPORTER_WITHDREW,
    InvalidFeedbackCaseTransition,
    case_warranted,
    evaluate_regression,
    run_case_regression,
    sync_case_for_feedback,
    transition_case,
    transition_key_fingerprint,
    update_case,
)


class _Session:
    """Fake AsyncSession: answers are picked by substrings of the SQL text."""

    def __init__(self, *, objects=None, scalar_by_sql=None, scalars_by_sql=None, execute_by_sql=None):
        self.objects = objects or {}
        self.scalar_by_sql = scalar_by_sql or {}
        self.scalars_by_sql = scalars_by_sql or {}
        self.execute_by_sql = execute_by_sql or {}
        self.statements: list[str] = []
        self.added: list = []
        self.commits = 0
        self.rollbacks = 0
        self.refreshed: list = []

    async def get(self, model, object_id):
        return self.objects.get((model, object_id))

    def _pick(self, table, statement):
        sql = str(statement)
        self.statements.append(sql)
        for needle, value in table.items():
            if needle in sql:
                return value() if callable(value) else value
        return None

    async def scalar(self, statement):
        return self._pick(self.scalar_by_sql, statement)

    async def scalars(self, statement):
        value = self._pick(self.scalars_by_sql, statement)
        return value if value is not None else []

    async def execute(self, statement):
        value = self._pick(self.execute_by_sql, statement)

        class _Result:
            def first(self_inner):
                return value

            def all(self_inner):
                return value or []

        return _Result()

    def add(self, item):
        self.added.append(item)

    async def flush(self):
        for item in self.added:
            if getattr(item, "id", None) is None:
                item.id = uuid.uuid4()

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def refresh(self, item):
        self.refreshed.append(item)

    def in_transaction(self):
        return False


def _case(**overrides) -> FeedbackCase:
    values = dict(
        id=uuid.uuid4(),
        feedback_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        knowledge_base_id=uuid.uuid4(),
        scope_knowledge_base_ids=[],
        conversation_id=uuid.uuid4(),
        message_id=uuid.uuid4(),
        reporter_id=uuid.uuid4(),
        source_kind="issue_report",
        reporter_reason="wrong_refusal",
        reporter_comment="",
        question_text="VPN 首次接入需要哪些步骤？",
        answer_text="知识库暂未覆盖该问题。",
        verification_status="unsupported",
        verification_reason="no_context",
        citations=[],
        status="open",
        category="wrong_refusal",
        regression_status="not_run",
        handler_note="",
        user_visible_reply="",
        created_at=datetime(2026, 9, 22, 8, 0, 0),
        updated_at=datetime(2026, 9, 22, 8, 0, 0),
    )
    values.update(overrides)
    values.setdefault("regression_question", values["question_text"])
    values.setdefault("regression_question_source", "original")
    case = FeedbackCase(**values)
    if case.scope_knowledge_base_ids == [] and case.knowledge_base_id is not None:
        case.scope_knowledge_base_ids = [str(case.knowledge_base_id)]
    return case


def _candidate(version_id: uuid.UUID, *, neighbor_of=None) -> Candidate:
    return Candidate(
        chunk_id=uuid.uuid4(),
        document_id=uuid.uuid4(),
        document_version_id=version_id,
        knowledge_base_id=uuid.uuid4(),
        seq=3,
        content="首次接入需完成 MFA 绑定。",
        heading_path="接入 > 首次",
        page_from=2,
        page_to=2,
        score=0.9,
        neighbor_of=neighbor_of,
    )


def _verification(status: str, citations: list[Candidate]) -> VerificationResult:
    return VerificationResult(
        answer="首次接入需完成 MFA 绑定 [1]。",
        supported=status == "supported",
        status=status,
        confidence=0.9 if status == "supported" else 0.2,
        citations=citations,
        reason="valid_citation" if status == "supported" else "no_context",
        coverage="complete" if status == "supported" else "not_answered",
    )


def _passed_evidence(case):
    from app.services.feedback_case_service import _question_identity
    version_id = case.linked_document_version_id or uuid.uuid4()
    case.regression_detail = {**(case.regression_detail or {}), "mode": "answer",
        "version_ids": [str(version_id)], "linked_version_cited": True,
        "scope_knowledge_base_ids": [str(case.knowledge_base_id)],
        "question_hash": _question_identity(case)}
    return _Session(
        scalars_by_sql={"SELECT knowledge_bases.id": [case.knowledge_base_id]},
        execute_by_sql={"SELECT document_versions.id": [(version_id, None, None, False)]},
    )


def _audit_actions(db: _Session) -> list[str]:
    return [getattr(item, "action", None) for item in db.added if getattr(item, "action", None)]


class CaseWarrantedTest(unittest.TestCase):
    def test_reports_and_commented_thumbs_down_open_cases(self) -> None:
        report = Feedback(kind="issue_report", reason="wrong_refusal", comment="")
        commented = Feedback(kind="answer_rating", rating="not_useful", comment="引用不匹配")
        silent = Feedback(kind="answer_rating", rating="not_useful", comment="  ")
        useful = Feedback(kind="answer_rating", rating="useful", comment="很有帮助")
        self.assertTrue(case_warranted(report))
        self.assertTrue(case_warranted(commented))
        # A bare thumbs-down is a metric, not a ticket for someone to work.
        self.assertFalse(case_warranted(silent))
        self.assertFalse(case_warranted(useful))


class TransitionTest(unittest.IsolatedAsyncioTestCase):
    async def test_resolved_requires_a_passed_regression(self) -> None:
        case = _case(status="fixed", regression_status="failed")
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await transition_case(
                _Session(), case, to_status="resolved", actor_id=uuid.uuid4(), idempotency_key="k1"
            )
        self.assertEqual("regression_required", str(raised.exception))
        self.assertEqual("fixed", case.status)

        case.regression_status = "passed"
        db = _passed_evidence(case)
        updated = await transition_case(
            db,
            case,
            to_status="resolved",
            actor_id=uuid.uuid4(),
            idempotency_key="k2",
            user_visible_reply="已补充《VPN 接入手册》第 3 节，重新提问即可。",
        )
        self.assertEqual("resolved", updated.status)
        self.assertIsNotNone(updated.resolved_at)
        self.assertIsNotNone(updated.replied_at)
        self.assertIn("VPN 接入手册", updated.user_visible_reply)
        self.assertEqual(["feedback_case.transition"], _audit_actions(db))
        self.assertEqual(1, db.commits)

    async def test_retrieval_only_pending_does_not_unlock_resolved(self) -> None:
        case = _case(status="fixed", regression_status="pending")
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await transition_case(
                _Session(), case, to_status="resolved", actor_id=uuid.uuid4(), idempotency_key="k"
            )
        self.assertEqual("regression_required", str(raised.exception))

    async def test_illegal_moves_are_rejected(self) -> None:
        for from_status, to_status in (
            ("open", "resolved"),
            ("open", "fixed"),
            ("triaged", "fixed"),
            ("in_progress", "resolved"),
            ("resolved", "in_progress"),
            ("resolved", "dismissed"),
            ("dismissed", "open"),
            ("fixed", "regression_failed"),
        ):
            with self.subTest(from_status=from_status, to_status=to_status):
                case = _case(status=from_status, regression_status="passed")
                with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
                    await transition_case(
                        _Session(), case, to_status=to_status, actor_id=uuid.uuid4(), idempotency_key="k"
                    )
                self.assertEqual("invalid_transition", str(raised.exception))
                self.assertEqual(from_status, case.status)

    async def test_unfixable_case_can_be_dismissed_from_any_open_status(self) -> None:
        # Review P2-1: without this exit a case whose knowledge base was
        # archived mid-work could never leave reported_unresolved.
        for from_status in ("in_progress", "fixed", "regression_failed"):
            with self.subTest(from_status=from_status):
                case = _case(status=from_status, regression_status="failed")
                updated = await transition_case(
                    _Session(),
                    case,
                    to_status="dismissed",
                    actor_id=uuid.uuid4(),
                    idempotency_key="k",
                    reason="报告时的知识库已归档，无法再回归",
                )
                self.assertEqual("dismissed", updated.status)

    async def test_dismiss_requires_reason_and_only_before_work_started(self) -> None:
        case = _case(status="triaged")
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await transition_case(
                _Session(), case, to_status="dismissed", actor_id=uuid.uuid4(), idempotency_key="k"
            )
        self.assertEqual("dismiss_reason_required", str(raised.exception))
        updated = await transition_case(
            _Session(),
            case,
            to_status="dismissed",
            actor_id=uuid.uuid4(),
            idempotency_key="k",
            reason="重复报告，已并入另一受理单",
        )
        self.assertEqual("dismissed", updated.status)
        self.assertEqual("重复报告，已并入另一受理单", updated.handler_note)

    async def test_back_to_in_progress_discards_the_old_regression(self) -> None:
        case = _case(status="fixed", regression_status="passed", regression_detail={"mode": "answer"})
        updated = await transition_case(
            _Session(), case, to_status="in_progress", actor_id=uuid.uuid4(), idempotency_key="k"
        )
        self.assertEqual("in_progress", updated.status)
        self.assertEqual("not_run", updated.regression_status)
        self.assertIsNone(updated.regression_detail)

    async def test_declaring_fixed_discards_a_diagnostic_regression(self) -> None:
        # A regression that passed while still in progress ran before the fix
        # was declared; the resolve gate needs one taken on the fixed state.
        case = _case(status="in_progress", regression_status="passed", regression_detail={"mode": "answer"})
        updated = await transition_case(
            _Session(), case, to_status="fixed", actor_id=uuid.uuid4(), idempotency_key="k"
        )
        self.assertEqual("fixed", updated.status)
        self.assertEqual("not_run", updated.regression_status)

    async def test_replayed_idempotency_key_is_a_no_op(self) -> None:
        case = _case(status="open")
        db = _Session()
        await transition_case(db, case, to_status="triaged", actor_id=uuid.uuid4(), idempotency_key="same")
        self.assertEqual("triaged", case.status)
        self.assertEqual(transition_key_fingerprint("same", "triaged"), case.last_transition_key)
        replay = _Session()
        again = await transition_case(
            replay, case, to_status="triaged", actor_id=uuid.uuid4(), idempotency_key="same"
        )
        # The client retried the already applied request: nothing moves again.
        self.assertEqual("triaged", again.status)
        self.assertEqual([], _audit_actions(replay))
        self.assertEqual(0, replay.commits)

    async def test_same_key_with_another_target_is_rejected(self) -> None:
        case = _case(status="open")
        await transition_case(_Session(), case, to_status="triaged", actor_id=uuid.uuid4(), idempotency_key="same")
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await transition_case(
                _Session(), case, to_status="in_progress", actor_id=uuid.uuid4(), idempotency_key="same"
            )
        self.assertEqual("idempotency_key_reused", str(raised.exception))
        self.assertEqual("triaged", case.status)
        # A 300-char key still fits the column because only its digest is stored.
        long_key = "k" * 200
        await transition_case(_Session(), case, to_status="in_progress", actor_id=uuid.uuid4(), idempotency_key=long_key)
        self.assertLessEqual(len(case.last_transition_key), 200)

    async def test_blank_idempotency_key_is_rejected(self) -> None:
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await transition_case(
                _Session(), _case(), to_status="triaged", actor_id=uuid.uuid4(), idempotency_key="   "
            )
        self.assertEqual("invalid_idempotency_key", str(raised.exception))


class EvaluateRegressionTest(unittest.TestCase):
    def test_answer_passes_only_when_supported_and_fix_version_cited(self) -> None:
        fixed = uuid.uuid4()
        other = uuid.uuid4()
        passed, detail = evaluate_regression(
            mode="answer",
            linked_version_id=fixed,
            verification=_verification("supported", [_candidate(fixed)]),
            candidates=[],
        )
        self.assertEqual("passed", passed)
        self.assertTrue(detail["linked_version_cited"])
        self.assertNotIn("answer", detail)
        self.assertNotIn("content", str(detail["cited"]))

        failed, detail = evaluate_regression(
            mode="answer",
            linked_version_id=fixed,
            verification=_verification("supported", [_candidate(other)]),
            candidates=[],
        )
        self.assertEqual("failed", failed)
        self.assertFalse(detail["linked_version_cited"])

        for status in ("partial", "unsupported"):
            outcome, _ = evaluate_regression(
                mode="answer",
                linked_version_id=fixed,
                verification=_verification(status, [_candidate(fixed)]),
                candidates=[],
            )
            self.assertEqual("failed", outcome, status)

    def test_infrastructure_failures_prove_nothing(self) -> None:
        # A gateway outage or budget stop must not park a fixed case.
        for reason in ("generation_failed", "call_limit_reached", "verifier_unavailable"):
            verification = VerificationResult(
                answer="", supported=False, status="unsupported", confidence=0.0, citations=[],
                reason=reason, coverage="not_answered", verification_mode="not_run", degraded_reason=reason,
            )
            outcome, detail = evaluate_regression(
                mode="answer", linked_version_id=uuid.uuid4(), verification=verification, candidates=[]
            )
            self.assertEqual("not_run", outcome, reason)
            self.assertEqual(reason, detail["infrastructure_failure"])

    def test_answer_without_linked_version_needs_any_citation(self) -> None:
        outcome, _ = evaluate_regression(
            mode="answer",
            linked_version_id=None,
            verification=_verification("supported", [_candidate(uuid.uuid4())]),
            candidates=[],
        )
        self.assertEqual("passed", outcome)
        outcome, _ = evaluate_regression(
            mode="answer",
            linked_version_id=None,
            verification=_verification("supported", []),
            candidates=[],
        )
        self.assertEqual("failed", outcome)

    def test_retrieval_mode_can_only_report_pending_or_failed(self) -> None:
        fixed = uuid.uuid4()
        outcome, detail = evaluate_regression(
            mode="retrieval",
            linked_version_id=fixed,
            verification=None,
            candidates=[_candidate(uuid.uuid4()), _candidate(fixed)],
        )
        self.assertEqual("pending", outcome)
        self.assertTrue(detail["linked_version_hit"])
        self.assertEqual(2, detail["candidate_count"])

        # A same-section neighbour of another hit is not evidence of retrieval.
        outcome, detail = evaluate_regression(
            mode="retrieval",
            linked_version_id=fixed,
            verification=None,
            candidates=[_candidate(uuid.uuid4()), _candidate(fixed, neighbor_of=uuid.uuid4())],
        )
        self.assertEqual("failed", outcome)
        self.assertEqual(1, detail["candidate_count"])


class _Engine:
    def __init__(self, completed: RagCompleted | None) -> None:
        self.completed = completed
        self.requests = []

    async def stream(self, request):
        self.requests.append(request)
        yield SimpleNamespace(stage="retrieving")
        if self.completed is not None:
            yield self.completed


def _completed(verification: VerificationResult) -> RagCompleted:
    return RagCompleted(
        answer=verification.answer,
        candidates=list(verification.citations),
        verification=verification,
        messages=[],
        trace_id="trace",
        route="simple",
        tool_calls=[],
        execution={},
    )


class RunRegressionTest(unittest.IsolatedAsyncioTestCase):
    def _db(self, case: FeedbackCase, locked: FeedbackCase | None = None) -> _Session:
        return _Session(
            scalars_by_sql={"knowledge_bases.id": [case.knowledge_base_id]},
            execute_by_sql={"SELECT document_versions.id": [(case.linked_document_version_id, None, None, False)]},
            scalar_by_sql={"FOR UPDATE": locked if locked is not None else case},
        )

    async def test_failed_regression_parks_a_fixed_case(self) -> None:
        fixed = uuid.uuid4()
        case = _case(status="fixed", linked_document_version_id=fixed)
        engine = _Engine(_completed(_verification("unsupported", [])))
        db = self._db(case)
        updated = await run_case_regression(
            db, case, mode="answer", runtime_settings={}, engine=engine, actor_id=uuid.uuid4()
        )
        self.assertEqual("regression_failed", updated.status)
        self.assertEqual("failed", updated.regression_status)
        self.assertIsNotNone(updated.regression_at)
        request = engine.requests[0]
        self.assertEqual(case.question_text, request.question)
        self.assertEqual([case.knowledge_base_id], request.kb_ids)
        self.assertEqual([], request.history)
        self.assertEqual(["feedback_case.regression"], _audit_actions(db))

    async def test_passed_regression_returns_a_parked_case_to_fixed(self) -> None:
        fixed = uuid.uuid4()
        case = _case(status="regression_failed", regression_status="failed", linked_document_version_id=fixed)
        engine = _Engine(_completed(_verification("supported", [_candidate(fixed)])))
        updated = await run_case_regression(
            self._db(case), case, mode="answer", runtime_settings={}, engine=engine, actor_id=uuid.uuid4()
        )
        self.assertEqual("fixed", updated.status)
        self.assertEqual("passed", updated.regression_status)
        self.assertEqual([str(case.knowledge_base_id)], updated.regression_detail["scope_knowledge_base_ids"])

    async def test_diagnostic_regression_leaves_open_case_status_alone(self) -> None:
        case = _case(status="open")
        engine = _Engine(_completed(_verification("unsupported", [])))
        updated = await run_case_regression(
            self._db(case), case, mode="answer", runtime_settings={}, engine=engine, actor_id=uuid.uuid4()
        )
        self.assertEqual("open", updated.status)
        self.assertEqual("failed", updated.regression_status)

    async def test_retrieval_mode_uses_retrieve_many_without_generation(self) -> None:
        fixed = uuid.uuid4()
        case = _case(status="in_progress", linked_document_version_id=fixed)
        engine = _Engine(None)
        retrieve = AsyncMock(return_value=[_candidate(fixed)])
        with patch("app.services.feedback_case_service.retrieve_many", new=retrieve):
            updated = await run_case_regression(
                self._db(case), case, mode="retrieval", runtime_settings={"top_k": 5}, engine=engine, actor_id=uuid.uuid4()
            )
        self.assertEqual([], engine.requests)
        retrieve.assert_awaited_once()
        self.assertEqual([case.question_text], retrieve.await_args.args[1])
        self.assertEqual("pending", updated.regression_status)
        self.assertEqual("in_progress", updated.status)

    async def test_result_is_discarded_when_the_case_changed_during_the_run(self) -> None:
        # Review P2-3: the row is unlocked during provider I/O; a fix version
        # linked meanwhile must not inherit a pass computed without it.
        fixed = uuid.uuid4()
        case = _case(status="fixed", linked_document_version_id=None)
        engine = _Engine(_completed(_verification("supported", [_candidate(uuid.uuid4())])))

        class _Locked:
            def __init__(self, locked):
                self.locked = locked

            def __call__(self):
                # By the time the row is re-read, another handler linked V2.
                self.locked.linked_document_version_id = fixed
                return self.locked

        db = self._db(case, locked=case)
        db.scalar_by_sql["FOR UPDATE"] = _Locked(case)
        updated = await run_case_regression(
            db, case, mode="answer", runtime_settings={}, engine=engine, actor_id=uuid.uuid4()
        )
        self.assertEqual("not_run", updated.regression_status)
        self.assertTrue(updated.regression_detail["stale"])
        self.assertEqual("fixed", updated.status)
        self.assertIn("FOR UPDATE", next(sql for sql in db.statements if "feedback_cases" in sql and "FOR UPDATE" in sql))

    async def test_closed_cases_and_missing_scope_cannot_regress(self) -> None:
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await run_case_regression(
                _Session(), _case(status="resolved"), mode="answer", runtime_settings={}, engine=_Engine(None), actor_id=uuid.uuid4()
            )
        self.assertEqual("regression_not_allowed", str(raised.exception))
        # The knowledge base was archived after the report: no scope left.
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await run_case_regression(
                _Session(scalars_by_sql={"knowledge_bases.id": []}),
                _case(status="fixed"),
                mode="answer",
                runtime_settings={},
                engine=_Engine(None),
                actor_id=uuid.uuid4(),
            )
        self.assertEqual("regression_scope_unavailable", str(raised.exception))


class SyncCaseTest(unittest.IsolatedAsyncioTestCase):
    def _turn(self, *, demo: bool = False):
        workspace_id = uuid.uuid4()
        kb_id = uuid.uuid4()
        conversation = Conversation(
            id=uuid.uuid4(),
            knowledge_base_id=kb_id,
            workspace_id=workspace_id,
            user_id=uuid.uuid4(),
            title="VPN",
            demo_session_id="sid" if demo else None,
        )
        message = Message(
            id=uuid.uuid4(),
            conversation_id=conversation.id,
            role="assistant",
            content="知识库暂未覆盖该问题。",
            verification_status="unsupported",
            verification_reason="no_context",
            created_at=datetime(2026, 9, 22, 8, 0, 0),
        )
        return conversation, message, kb_id

    async def test_issue_report_opens_a_case_with_a_redacted_turn_snapshot(self) -> None:
        conversation, message, kb_id = self._turn()
        feedback = Feedback(
            id=uuid.uuid4(),
            message_id=message.id,
            user_id=conversation.user_id,
            kind="issue_report",
            reason="wrong_refusal",
            comment="请联系 13812345678 确认，手册里有这一节",
        )
        version_id = uuid.uuid4()
        citation = Citation(
            message_id=message.id,
            chunk_id=uuid.uuid4(),
            snippet="不应出现在受理单里的原文",
            page=3,
            heading_path="接入",
            source_document_id=uuid.uuid4(),
            source_document_version_id=version_id,
            source_filename="vpn.md",
            source_version_no=2,
            source_knowledge_base_id=kb_id,
            source_chunk_seq=4,
        )
        db = _Session(
            scalar_by_sql={
                "feedback_cases": None,
                "messages.content": "VPN 首次接入需要哪些步骤？我的工号是 A1",
            },
            scalars_by_sql={"citations": [citation]},
        )
        with patch(
            "app.services.feedback_case_service.load_conversation_scope",
            new=AsyncMock(return_value=[kb_id]),
        ):
            case = await sync_case_for_feedback(
                db, feedback, message=message, conversation=conversation, actor_id=conversation.user_id
            )
        self.assertIsNotNone(case)
        self.assertEqual("open", case.status)
        self.assertEqual("wrong_refusal", case.category)
        self.assertEqual(conversation.workspace_id, case.workspace_id)
        self.assertEqual([str(kb_id)], case.scope_knowledge_base_ids)
        self.assertEqual("VPN 首次接入需要哪些步骤？我的工号是 A1", case.question_text)
        self.assertEqual("知识库暂未覆盖该问题。", case.answer_text)
        self.assertNotIn("13812345678", case.reporter_comment)
        # Locators only: the cited text itself is not copied into the case.
        self.assertEqual(1, len(case.citations))
        self.assertEqual(str(version_id), case.citations[0]["document_version_id"])
        self.assertNotIn("snippet", case.citations[0])
        self.assertIn("feedback_case.opened", _audit_actions(db))

    async def test_demo_conversations_never_open_cases(self) -> None:
        conversation, message, _ = self._turn(demo=True)
        feedback = Feedback(id=uuid.uuid4(), message_id=message.id, user_id=conversation.user_id, kind="issue_report", reason="wrong_refusal")
        db = _Session(scalar_by_sql={"feedback_cases": None})
        self.assertIsNone(
            await sync_case_for_feedback(db, feedback, message=message, conversation=conversation, actor_id=uuid.uuid4())
        )
        self.assertEqual([], db.added)

    async def test_replacing_the_report_with_a_rating_withdraws_an_open_case(self) -> None:
        conversation, message, _ = self._turn()
        existing = _case(status="open", workspace_id=conversation.workspace_id, handler_note="先看看")
        feedback = Feedback(id=existing.feedback_id, message_id=message.id, user_id=conversation.user_id, kind="answer_rating", rating="useful", comment="")
        db = _Session(scalar_by_sql={"feedback_cases": existing})
        result = await sync_case_for_feedback(db, feedback, message=message, conversation=conversation, actor_id=uuid.uuid4())
        # The reporter keeps seeing their (now dismissed) case; the note is kept.
        self.assertIs(existing, result)
        self.assertEqual("dismissed", existing.status)
        self.assertEqual(f"先看看\n{REPORTER_WITHDREW}", existing.handler_note)

    async def test_withdrawal_after_work_started_is_left_to_the_handler(self) -> None:
        conversation, message, _ = self._turn()
        existing = _case(status="in_progress", workspace_id=conversation.workspace_id)
        feedback = Feedback(id=existing.feedback_id, message_id=message.id, user_id=conversation.user_id, kind="answer_rating", rating="useful", comment="")
        db = _Session(scalar_by_sql={"feedback_cases": existing})
        result = await sync_case_for_feedback(db, feedback, message=message, conversation=conversation, actor_id=uuid.uuid4())
        self.assertIs(existing, result)
        self.assertEqual("in_progress", existing.status)
        self.assertEqual([], _audit_actions(db))

    async def test_reporting_again_reopens_a_resolved_case(self) -> None:
        conversation, message, _ = self._turn()
        existing = _case(status="resolved", regression_status="passed", resolved_at=datetime.now(timezone.utc), workspace_id=conversation.workspace_id, user_visible_reply="已补充", replied_at=datetime.now(timezone.utc))
        feedback = Feedback(id=existing.feedback_id, message_id=message.id, user_id=conversation.user_id, kind="issue_report", reason="missing_knowledge", comment="还是没有")
        db = _Session(scalar_by_sql={"feedback_cases": existing})
        result = await sync_case_for_feedback(db, feedback, message=message, conversation=conversation, actor_id=uuid.uuid4())
        self.assertIs(existing, result)
        self.assertEqual("open", result.status)
        self.assertEqual("not_run", result.regression_status)
        self.assertIsNone(result.resolved_at)
        # The old reply described the old resolution.
        self.assertEqual("", result.user_visible_reply)
        self.assertIsNone(result.replied_at)
        self.assertEqual("missing_knowledge", result.reporter_reason)
        self.assertEqual("还是没有", result.reporter_comment)

    async def test_a_handler_dismissal_is_not_reopened_by_re_reporting(self) -> None:
        conversation, message, _ = self._turn()
        existing = _case(status="dismissed", workspace_id=conversation.workspace_id, handler_note="重复报告")
        feedback = Feedback(id=existing.feedback_id, message_id=message.id, user_id=conversation.user_id, kind="issue_report", reason="wrong_refusal", comment="再报一次")
        db = _Session(scalar_by_sql={"feedback_cases": existing})
        result = await sync_case_for_feedback(db, feedback, message=message, conversation=conversation, actor_id=uuid.uuid4())
        self.assertEqual("dismissed", result.status)
        self.assertEqual("再报一次", result.reporter_comment)
        # ...but the reporter's own withdrawal can be undone by reporting again.
        withdrawn = _case(status="dismissed", workspace_id=conversation.workspace_id, handler_note=REPORTER_WITHDREW)
        feedback = Feedback(id=withdrawn.feedback_id, message_id=message.id, user_id=conversation.user_id, kind="issue_report", reason="wrong_refusal", comment="")
        result = await sync_case_for_feedback(_Session(scalar_by_sql={"feedback_cases": withdrawn}), feedback, message=message, conversation=conversation, actor_id=uuid.uuid4())
        self.assertEqual("open", result.status)


class UpdateCaseTest(unittest.IsolatedAsyncioTestCase):
    async def test_linking_another_version_resets_the_regression(self) -> None:
        case = _case(status="fixed", regression_status="passed", linked_document_version_id=uuid.uuid4())
        new_version = uuid.uuid4()
        document_id = uuid.uuid4()
        db = _Session(execute_by_sql={"document_versions.id": (case.workspace_id, document_id, 3, case.knowledge_base_id, "active", "published")})
        updated = await update_case(
            db, case, actor_id=uuid.uuid4(), fields={"linked_document_version_id": new_version}
        )
        self.assertEqual(new_version, updated.linked_document_version_id)
        self.assertEqual((document_id, 3), (updated.linked_document_id, updated.linked_min_version_no))
        self.assertEqual("not_run", updated.regression_status)

    async def test_closed_cases_keep_their_triage_fields(self) -> None:
        case = _case(status="resolved", regression_status="passed", linked_document_version_id=uuid.uuid4())
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await update_case(_Session(), case, actor_id=uuid.uuid4(), fields={"linked_document_version_id": uuid.uuid4()})
        self.assertEqual("case_closed", str(raised.exception))
        self.assertEqual("passed", case.regression_status)
        # A follow-up reply is still allowed.
        updated = await update_case(_Session(), case, actor_id=uuid.uuid4(), fields={"user_visible_reply": "补充说明"})
        self.assertEqual("补充说明", updated.user_visible_reply)

    async def test_linked_version_must_belong_to_the_workspace(self) -> None:
        case = _case()
        db = _Session(execute_by_sql={"document_versions.id": (uuid.uuid4(), uuid.uuid4(), 1)})
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await update_case(db, case, actor_id=uuid.uuid4(), fields={"linked_document_version_id": uuid.uuid4()})
        self.assertEqual("linked_version_not_in_workspace", str(raised.exception))

    async def test_assignee_must_be_a_handler(self) -> None:
        case = _case()
        member_id = uuid.uuid4()
        member = SimpleNamespace(id=member_id, is_active=True, is_demo=False, role="user")
        db = _Session(
            objects={(service.User, member_id): member},
            scalar_by_sql={"workspace_members": WorkspaceMember(workspace_id=case.workspace_id, user_id=member_id, role="member")},
        )
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await update_case(db, case, actor_id=uuid.uuid4(), fields={"assignee_id": member_id})
        self.assertEqual("assignee_not_eligible", str(raised.exception))

        db = _Session(
            objects={(service.User, member_id): member},
            scalar_by_sql={"workspace_members": WorkspaceMember(workspace_id=case.workspace_id, user_id=member_id, role="admin")},
        )
        updated = await update_case(db, case, actor_id=uuid.uuid4(), fields={"assignee_id": member_id, "category": "retrieval_miss"})
        self.assertEqual(member_id, updated.assignee_id)
        self.assertEqual("retrieval_miss", updated.category)

    async def test_reply_is_redacted_and_timestamped(self) -> None:
        case = _case()
        updated = await update_case(
            _Session(), case, actor_id=uuid.uuid4(), fields={"user_visible_reply": "已处理，如有疑问联系 13812345678"}
        )
        self.assertNotIn("13812345678", updated.user_visible_reply)
        self.assertIsNotNone(updated.replied_at)


class CaseAccessTest(unittest.IsolatedAsyncioTestCase):
    async def test_members_of_other_workspaces_cannot_find_the_case(self) -> None:
        case = _case()
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
        db = _Session(objects={(FeedbackCase, case.id): case}, scalar_by_sql={"workspace_members": None})
        with self.assertRaises(HTTPException) as raised:
            await _load_case(db, case.id, user)
        self.assertEqual(404, raised.exception.status_code)

    async def test_plain_members_are_denied_and_kb_owners_read_only(self) -> None:
        case = _case()
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
        member = WorkspaceMember(workspace_id=case.workspace_id, user_id=user.id, role="member")
        db = _Session(objects={(FeedbackCase, case.id): case}, scalar_by_sql={"workspace_members": member}, scalars_by_sql={"permissions": []})
        with self.assertRaises(HTTPException) as raised:
            await _load_case(db, case.id, user)
        self.assertEqual(403, raised.exception.status_code)
        self.assertEqual("feedback_case_access_denied", raised.exception.detail["code"])

        db = _Session(objects={(FeedbackCase, case.id): case}, scalar_by_sql={"workspace_members": member}, scalars_by_sql={"permissions": [case.knowledge_base_id]})
        loaded, role = await _load_case(db, case.id, user)
        self.assertIs(case, loaded)
        self.assertEqual("kb_owner", role)
        with self.assertRaises(HTTPException) as raised:
            await update_feedback_case(case.id, FeedbackCaseUpdate(category="other"), user=user, db=db)
        self.assertEqual("feedback_case_handler_required", raised.exception.detail["code"])

    async def test_workspace_admin_and_platform_admin_are_handlers(self) -> None:
        case = _case()
        admin = SimpleNamespace(id=uuid.uuid4(), role="admin", is_demo=False)
        db = _Session(objects={(FeedbackCase, case.id): case})
        _, role = await _load_case(db, case.id, admin)
        self.assertEqual("handler", role)
        owner = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
        db = _Session(
            objects={(FeedbackCase, case.id): case},
            scalar_by_sql={"workspace_members": WorkspaceMember(workspace_id=case.workspace_id, user_id=owner.id, role="owner")},
        )
        _, role = await _load_case(db, case.id, owner)
        self.assertEqual("handler", role)

    async def test_demo_sessions_are_rejected(self) -> None:
        with self.assertRaises(HTTPException) as raised:
            await _load_case(_Session(), uuid.uuid4(), SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=True))
        self.assertEqual("demo_capability_denied", raised.exception.detail["code"])

    async def test_filtered_pages_break_creation_time_ties_by_case_id(self) -> None:
        db = AsyncMock()
        db.scalars.return_value = []
        user = SimpleNamespace(id=uuid.uuid4(), role="admin", is_demo=False)
        await list_feedback_cases(uuid.uuid4(), case_status="fixed", limit=51, offset=50, user=user, db=db)
        stmt = db.scalars.await_args.args[0]
        sql = str(stmt.compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("feedback_cases.status = 'fixed'", sql)
        self.assertIn("ORDER BY feedback_cases.created_at DESC, feedback_cases.id DESC", sql)
        self.assertIn("LIMIT 51 OFFSET 50", sql)

    async def test_kb_owner_listing_is_limited_to_owned_scope(self) -> None:
        workspace_id = uuid.uuid4()
        owned = uuid.uuid4()
        user = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
        db = _Session(
            scalar_by_sql={"workspace_members": WorkspaceMember(workspace_id=workspace_id, user_id=user.id, role="viewer")},
            scalars_by_sql={"permissions": [owned], "feedback_cases": []},
        )
        await list_feedback_cases(workspace_id, case_status=None, limit=50, offset=0, user=user, db=db)
        listing = next(sql for sql in db.statements if "FROM feedback_cases" in sql)
        self.assertIn("feedback_cases.knowledge_base_id IN", listing)
        self.assertIn("?|", listing)


class RegressionRequestKeyTest(unittest.TestCase):
    def test_key_fits_the_cost_ledger_column(self) -> None:
        # Found on the real stack: a key with the actor id overflowed the
        # 128-char request_id column and turned the regression into a 500.
        key = regression_request_key(uuid.uuid4())
        self.assertTrue(key.startswith("feedback-regression:"))
        self.assertLessEqual(len(key), ModelCostEntry.__table__.c.request_id.type.length)


class RegressionEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_workspace_role_is_not_a_cost_grant(self) -> None:
        # Review P2-2: a workspace admin without KB read + AI-consume on the
        # scoped knowledge base cannot spend against it via regression.
        case = _case(status="fixed")
        handler = SimpleNamespace(id=uuid.uuid4(), role="user", is_demo=False)
        db = _Session(
            objects={(FeedbackCase, case.id): case},
            scalar_by_sql={"workspace_members": WorkspaceMember(workspace_id=case.workspace_id, user_id=handler.id, role="admin")},
            scalars_by_sql={"knowledge_bases.id": [case.knowledge_base_id]},
        )
        denied = AsyncMock(side_effect=HTTPException(status_code=403, detail={"code": "ai_consume_permission_required"}))
        with patch("app.api.v1.feedback_cases.require_kb_ai_consume", new=denied):
            with self.assertRaises(HTTPException) as raised:
                await run_feedback_case_regression(case.id, FeedbackCaseRegressionRequest(), user=handler, db=db)
        self.assertEqual(403, raised.exception.status_code)
        denied.assert_awaited_once()
        self.assertEqual(case.knowledge_base_id, denied.await_args.args[0])
        self.assertEqual("not_run", case.regression_status)


class TransitionEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_gate_violations_map_to_409(self) -> None:
        case = _case(status="fixed", regression_status="failed")
        admin = SimpleNamespace(id=uuid.uuid4(), role="admin", is_demo=False)
        db = _Session(objects={(FeedbackCase, case.id): case})
        with self.assertRaises(HTTPException) as raised:
            await transition_feedback_case(
                case.id, FeedbackCaseTransition(status="resolved"), idempotency_key="key-1", user=admin, db=db
            )
        self.assertEqual(409, raised.exception.status_code)
        self.assertEqual("regression_required", raised.exception.detail["code"])

    async def test_multi_kb_case_needs_an_explicit_knowledge_base_for_eval(self) -> None:
        kb_a, kb_b = uuid.uuid4(), uuid.uuid4()
        case = _case(knowledge_base_id=None, scope_knowledge_base_ids=[str(kb_a), str(kb_b)])
        admin = SimpleNamespace(id=uuid.uuid4(), role="admin", is_demo=False)
        db = _Session(objects={(FeedbackCase, case.id): case})
        with self.assertRaises(HTTPException) as raised:
            await create_feedback_case_eval_question(case.id, FeedbackCaseEvalQuestionRequest(), user=admin, db=db)
        self.assertEqual("knowledge_base_required", raised.exception.detail["code"])
        with self.assertRaises(HTTPException) as raised:
            await create_feedback_case_eval_question(
                case.id, FeedbackCaseEvalQuestionRequest(knowledge_base_id=uuid.uuid4()), user=admin, db=db
            )
        self.assertEqual("knowledge_base_not_in_scope", raised.exception.detail["code"])

    async def test_write_endpoints_include_link_target_kbs(self) -> None:
        doc_id, doc_kb_id = uuid.uuid4(), uuid.uuid4()
        eval_id, eval_kb_id = uuid.uuid4(), uuid.uuid4()
        case = _case(
            status="in_progress",
            linked_document_id=doc_id,
            linked_eval_question_id=eval_id,
            scope_knowledge_base_ids=[str(doc_kb_id), str(eval_kb_id)],
            knowledge_base_id=None,
        )
        admin = SimpleNamespace(id=uuid.uuid4(), role="admin", is_demo=False)
        db = _Session(
            objects={(FeedbackCase, case.id): case},
            scalars_by_sql={"knowledge_bases.id": [doc_kb_id, eval_kb_id]},
            execute_by_sql={
                "FROM documents": [(doc_id, doc_kb_id)],
                "FROM eval_questions": [(eval_id, eval_kb_id)],
            },
        )
        with patch("app.api.v1.feedback_cases.feedback_case_service.update_case", new=AsyncMock(return_value=case)):
            patched = await update_feedback_case(case.id, FeedbackCaseUpdate(handler_note="note"), user=admin, db=db)
        self.assertEqual(doc_kb_id, patched.linked_document_knowledge_base_id)
        self.assertEqual(eval_kb_id, patched.linked_eval_knowledge_base_id)

        with patch("app.api.v1.feedback_cases.feedback_case_service.transition_case", new=AsyncMock(return_value=case)):
            moved = await transition_feedback_case(
                case.id, FeedbackCaseTransition(status="fixed"), idempotency_key="k-links", user=admin, db=db
            )
        self.assertEqual(doc_kb_id, moved.linked_document_knowledge_base_id)
        self.assertEqual(eval_kb_id, moved.linked_eval_knowledge_base_id)

        with (
            patch("app.api.v1.feedback_cases.require_kb_ai_consume", new=AsyncMock()),
            patch("app.api.v1.feedback_cases.preflight_user_budget", new=AsyncMock()),
            patch("app.api.v1.feedback_cases.get_effective_settings", new=AsyncMock(return_value={})),
            patch(
                "app.api.v1.feedback_cases.resolve_workspace_runtime_settings",
                new=AsyncMock(return_value=({}, {"state": "normal"})),
            ),
            patch("app.api.v1.feedback_cases.feedback_case_service.run_case_regression", new=AsyncMock(return_value=case)),
        ):
            regressed = await run_feedback_case_regression(
                case.id, FeedbackCaseRegressionRequest(mode="answer"), user=admin, db=db
            )
        self.assertEqual(doc_kb_id, regressed.linked_document_knowledge_base_id)
        self.assertEqual(eval_kb_id, regressed.linked_eval_knowledge_base_id)

    def test_unknown_stale_reason_falls_back_without_key_error(self) -> None:
        exc = _case_error(
            InvalidFeedbackCaseTransition(
                "regression_evidence_changed",
                stale_reason="future_unmapped_reason",
            )
        )
        self.assertEqual(409, exc.status_code)
        self.assertEqual("regression_evidence_changed", exc.detail["code"])
        self.assertEqual("future_unmapped_reason", exc.detail["stale_reason"])
        self.assertTrue(exc.detail["message"])

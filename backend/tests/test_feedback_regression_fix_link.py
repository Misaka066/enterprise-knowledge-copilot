"""W-03 regressions re-ask the standalone question; W-04 fixes link a document from a version on."""

import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.models.conversation import Conversation, Message
from app.models.feedback import Feedback, FeedbackCase
from app.rag.execution import RagPlanningState, _question_resolution
from app.services.feedback_case_service import (
    InvalidFeedbackCaseTransition,
    create_eval_question_for_case,
    evaluate_regression,
    run_case_regression,
    sync_case_for_feedback,
    transition_case,
    update_case,
)
from app.services.feedback_fix_link import on_fix_content_changed
from tests.test_feedback_cases import (
    _audit_actions,
    _candidate,
    _case,
    _completed,
    _Engine,
    _Session,
    _verification,
)

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"


class QuestionResolutionTest(unittest.TestCase):
    def test_three_resolutions(self) -> None:
        original = "那海外呢？"
        cases = [
            (RagPlanningState(original, [original], "simple", "direct"), "original", original),
            (
                RagPlanningState("海外出差的报销标准是什么？", ["海外出差报销标准"], "simple", "history_planned"),
                "planned",
                "海外出差的报销标准是什么？",
            ),
            (
                RagPlanningState(original, [original], "simple", "direct", history_required=True),
                "unresolved",
                original,
            ),
            # A first-turn split into sub-queries keeps the user's own words.
            (RagPlanningState(original, ["a", "b"], "multi_hop", "complex_planned"), "original", original),
        ]
        for planning, resolution, question in cases:
            with self.subTest(path=planning.path, history_required=planning.history_required):
                self.assertEqual(
                    {"standalone_question": question, "question_resolution": resolution},
                    _question_resolution(original, planning),
                )


class SyncRegressionQuestionTest(unittest.IsolatedAsyncioTestCase):
    async def _open(self, message: Message, *, prior_user_turns: int = 1) -> FeedbackCase:
        conversation = Conversation(
            id=message.conversation_id,
            knowledge_base_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            title="报销",
        )
        feedback = Feedback(
            id=uuid.uuid4(), message_id=message.id, user_id=conversation.user_id,
            kind="issue_report", reason="wrong_answer", comment="",
        )
        db = _Session(
            scalar_by_sql={
                "feedback_cases": None,
                "messages.content": "那海外呢？",
                "count(": prior_user_turns,
            }
        )
        with patch(
            "app.services.feedback_case_service.load_conversation_scope",
            new=AsyncMock(return_value=[conversation.knowledge_base_id]),
        ):
            return await sync_case_for_feedback(
                db, feedback, message=message, conversation=conversation, actor_id=conversation.user_id
            )

    def _message(self, **fields) -> Message:
        return Message(
            id=uuid.uuid4(), conversation_id=uuid.uuid4(), role="assistant", content="海外按 [1]。",
            created_at=datetime(2026, 9, 23, 8, 0, 0), **fields,
        )

    async def test_planned_follow_up_uses_the_redacted_standalone_question(self) -> None:
        case = await self._open(
            self._message(
                standalone_question="海外出差的报销标准是什么？联系 13812345678",
                question_resolution="planned",
            ),
            prior_user_turns=2,
        )
        self.assertEqual("那海外呢？", case.question_text)
        self.assertEqual("standalone", case.regression_question_source)
        self.assertIn("海外出差的报销标准", case.regression_question)
        self.assertNotIn("13812345678", case.regression_question)

    async def test_unresolved_follow_up_needs_completion(self) -> None:
        case = await self._open(
            self._message(standalone_question="那海外呢？", question_resolution="unresolved"),
            prior_user_turns=2,
        )
        self.assertEqual(("", "needs_completion"), (case.regression_question, case.regression_question_source))

    async def test_legacy_answer_after_several_turns_needs_completion(self) -> None:
        case = await self._open(self._message(), prior_user_turns=2)
        self.assertEqual("needs_completion", case.regression_question_source)

    async def test_legacy_first_turn_keeps_the_original_words(self) -> None:
        case = await self._open(self._message(), prior_user_turns=1)
        self.assertEqual(("那海外呢？", "original"), (case.regression_question, case.regression_question_source))


class RegressionQuestionUseTest(unittest.IsolatedAsyncioTestCase):
    def _db(self, case: FeedbackCase) -> _Session:
        return _Session(
            scalars_by_sql={"knowledge_bases.id": [case.knowledge_base_id]},
            scalar_by_sql={"FOR UPDATE": case},
        )

    async def test_regression_re_asks_the_standalone_question_alone(self) -> None:
        case = _case(
            status="fixed",
            question_text="那海外呢？",
            regression_question="海外出差的报销标准是什么？",
            regression_question_source="standalone",
        )
        engine = _Engine(_completed(_verification("supported", [_candidate(uuid.uuid4())])))
        updated = await run_case_regression(
            self._db(case), case, mode="answer", runtime_settings={}, engine=engine, actor_id=uuid.uuid4()
        )
        request = engine.requests[0]
        self.assertEqual("海外出差的报销标准是什么？", request.question)
        self.assertEqual([], request.history)
        self.assertEqual("standalone", updated.regression_detail["question_source"])

    async def test_needs_completion_blocks_regression_and_eval_cases(self) -> None:
        case = _case(status="fixed", regression_question="", regression_question_source="needs_completion")
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await run_case_regression(
                self._db(case), case, mode="answer", runtime_settings={}, engine=_Engine(None), actor_id=uuid.uuid4()
            )
        self.assertEqual("regression_question_needs_completion", str(raised.exception))
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await create_eval_question_for_case(
                _Session(), case, knowledge_base_id=uuid.uuid4(), actor_id=uuid.uuid4()
            )
        self.assertEqual("regression_question_needs_completion", str(raised.exception))

    async def test_handler_completes_the_question_and_the_old_result_is_dropped(self) -> None:
        case = _case(
            status="fixed", regression_status="passed", regression_detail={"mode": "answer"},
            regression_question="", regression_question_source="needs_completion",
        )
        db = _Session()
        updated = await update_case(
            db, case, actor_id=uuid.uuid4(),
            fields={"regression_question": "  海外出差住宿标准？电话 13812345678 "},
        )
        self.assertEqual("manual", updated.regression_question_source)
        self.assertTrue(updated.regression_question.startswith("海外出差住宿标准？"))
        self.assertNotIn("13812345678", updated.regression_question)
        self.assertEqual("not_run", updated.regression_status)
        self.assertEqual(["feedback_case.updated"], _audit_actions(db))
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await update_case(_Session(), case, actor_id=uuid.uuid4(), fields={"regression_question": "  "})
        self.assertEqual("invalid_regression_question", str(raised.exception))


class DocumentFixLinkTest(unittest.TestCase):
    def _run(self, cited_version: uuid.UUID, numbers: dict, *, floor: int = 2):
        document = uuid.uuid4()
        numbers = {str(key): (str(value[0] or document), value[1]) for key, value in numbers.items()}
        return evaluate_regression(
            mode="answer",
            linked_version_id=uuid.uuid4(),
            linked_document_id=document,
            linked_min_version_no=floor,
            version_numbers=numbers,
            verification=_verification("supported", [_candidate(cited_version)]),
            candidates=[],
        )

    def test_a_newer_version_of_the_fix_document_still_passes(self) -> None:
        newer = uuid.uuid4()
        outcome, detail = self._run(newer, {newer: (None, 3)})
        self.assertEqual("passed", outcome)
        self.assertEqual(2, detail["linked_min_version_no"])

    def test_older_versions_and_other_documents_fail(self) -> None:
        older = uuid.uuid4()
        self.assertEqual("failed", self._run(older, {older: (None, 1)})[0])
        other = uuid.uuid4()
        self.assertEqual("failed", self._run(other, {other: (uuid.uuid4(), 5)})[0])
        unknown = uuid.uuid4()
        self.assertEqual("failed", self._run(unknown, {})[0])


class CloseGuardTest(unittest.IsolatedAsyncioTestCase):
    async def _resolve(self, case: FeedbackCase) -> None:
        from tests.test_feedback_cases import _passed_evidence
        await transition_case(
            _passed_evidence(case), case, to_status="resolved", actor_id=uuid.uuid4(), idempotency_key=str(uuid.uuid4())
        )

    def _passed(self, document: uuid.UUID | None, *, run_against: uuid.UUID) -> FeedbackCase:
        return _case(
            status="fixed",
            regression_status="passed",
            linked_document_version_id=uuid.uuid4(),
            linked_document_id=document,
            linked_min_version_no=2,
            regression_detail={"mode": "answer", "linked_document_id": str(run_against), "linked_min_version_no": 2},
        )

    async def test_pass_for_the_current_fix_closes(self) -> None:
        document = uuid.uuid4()
        case = self._passed(document, run_against=document)
        await self._resolve(case)
        self.assertEqual("resolved", case.status)

    async def test_deleted_or_relinked_fix_cannot_close_on_an_old_pass(self) -> None:
        document = uuid.uuid4()
        for current in (None, uuid.uuid4()):
            with self.subTest(current=current):
                case = self._passed(current, run_against=document)
                with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
                    await self._resolve(case)
                self.assertEqual("regression_required", str(raised.exception))

    async def test_regression_refuses_once_the_fix_document_is_deleted(self) -> None:
        case = _case(status="fixed", linked_document_id=None, fix_changed_reason="deleted")
        with self.assertRaises(InvalidFeedbackCaseTransition) as raised:
            await run_case_regression(
                _Session(), case, mode="answer", runtime_settings={}, engine=_Engine(None), actor_id=uuid.uuid4()
            )
        self.assertEqual("fix_link_required", str(raised.exception))


class FixContentChangedTest(unittest.IsolatedAsyncioTestCase):
    async def test_open_cases_lose_results_and_resolved_cases_are_marked(self) -> None:
        document = uuid.uuid4()
        open_case = _case(status="fixed", regression_status="passed", regression_detail={"x": 1},
                          regression_at=datetime.now(timezone.utc), linked_document_id=document)
        resolved = _case(status="resolved", regression_status="passed", linked_document_id=document)
        dismissed = _case(status="dismissed", regression_status="passed", linked_document_id=document)
        db = _Session(scalars_by_sql={"feedback_cases": [open_case, resolved, dismissed]})

        affected = await on_fix_content_changed(db, document, reason="superseded", actor_id=uuid.uuid4())

        self.assertEqual([open_case.id, resolved.id], affected)
        self.assertEqual(("not_run", None, None), (open_case.regression_status, open_case.regression_detail, open_case.regression_at))
        self.assertEqual("fixed", open_case.status)
        self.assertEqual(("resolved", "passed", "superseded"), (resolved.status, resolved.regression_status, resolved.fix_changed_reason))
        self.assertIsNotNone(resolved.fix_changed_at)
        self.assertIsNone(dismissed.fix_changed_reason)
        self.assertEqual(["feedback_case.fix_content_changed"] * 2, _audit_actions(db))
        self.assertIn("FOR UPDATE", next(sql for sql in db.statements if "feedback_cases" in sql))
        self.assertEqual(0, db.commits)

    async def test_worker_promotion_without_an_actor_skips_the_audit_row(self) -> None:
        document = uuid.uuid4()
        case = _case(status="in_progress", regression_status="pending", linked_document_id=document)
        db = _Session(scalars_by_sql={"feedback_cases": [case]})
        await on_fix_content_changed(db, [document], reason="superseded", actor_id=None)
        self.assertEqual("not_run", case.regression_status)
        self.assertEqual([], _audit_actions(db))

    async def test_unknown_reason_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            await on_fix_content_changed(_Session(), uuid.uuid4(), reason="edited", actor_id=None)

    async def test_linking_a_new_fix_clears_the_change_mark(self) -> None:
        case = _case(status="fixed", fix_changed_reason="superseded", fix_changed_at=datetime.now(timezone.utc))
        db = _Session(execute_by_sql={"document_versions.id": (case.workspace_id, uuid.uuid4(), 4, case.knowledge_base_id, "active", "published")})
        updated = await update_case(db, case, actor_id=uuid.uuid4(), fields={"linked_document_version_id": uuid.uuid4()})
        self.assertIsNone(updated.fix_changed_reason)
        self.assertEqual(4, updated.linked_min_version_no)


class LifecycleCallSitesTest(unittest.IsolatedAsyncioTestCase):
    async def test_delete_runs_the_hook_before_removing_the_document(self) -> None:
        from app.models.document import Document
        from app.services import document_service

        document = Document(id=uuid.uuid4(), knowledge_base_id=uuid.uuid4(), filename="a.md")
        order: list[str] = []

        class _Db:
            async def scalars(self, _statement):
                order.append("scalars")
                return []

            async def execute(self, statement):
                table = getattr(getattr(statement, "table", None), "name", "")
                order.append(f"execute:{table}" if table else "execute")

            async def delete(self, _item):
                order.append("delete")

        hook = AsyncMock(side_effect=lambda *args, **kwargs: order.append("hook"))
        actor = uuid.uuid4()
        with patch.object(document_service, "on_fix_content_changed", new=hook):
            await document_service.delete_document_with_dependencies(_Db(), document, actor_id=actor)
        hook_index = order.index("hook")
        self.assertEqual(["execute:ingest_jobs"], order[:hook_index])
        self.assertLess(hook_index, order.index("execute:document_versions"))
        self.assertLess(hook_index, order.index("delete"))
        hook.assert_awaited_once()
        self.assertEqual(document.id, hook.await_args.args[1])
        self.assertEqual({"reason": "deleted", "actor_id": actor}, hook.await_args.kwargs)


class Migration0043Test(unittest.TestCase):
    def test_migration_follows_0042_and_backfills(self) -> None:
        source = (VERSIONS / "20260923_0043_feedback_regression_question_fix_link.py").read_text(encoding="utf-8")
        self.assertIn('revision: str = "20260923_0043"', source)
        self.assertIn('down_revision: str | None = "20260923_0042"', source)
        for column in (
            "standalone_question", "question_resolution", "regression_question",
            "regression_question_source", "linked_document_id", "linked_min_version_no",
            "fix_changed_at", "fix_changed_reason",
        ):
            self.assertIn(f'"{column}"', source)
        self.assertIn('sa.ForeignKey("documents.id", ondelete="SET NULL")', source)
        self.assertIn("needs_completion", source)
        heads = [
            path.name
            for path in VERSIONS.glob("*.py")
            if 'down_revision: str | None = "20260923_0042"' in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(["20260923_0043_feedback_regression_question_fix_link.py"], heads)

    def test_orm_matches_migration(self) -> None:
        table = FeedbackCase.__table__
        self.assertEqual("SET NULL", next(iter(table.c.linked_document_id.foreign_keys)).ondelete)
        self.assertEqual("original", table.c.regression_question_source.server_default.arg)
        self.assertTrue(Message.__table__.c.standalone_question.nullable)


if __name__ == "__main__":
    unittest.main()

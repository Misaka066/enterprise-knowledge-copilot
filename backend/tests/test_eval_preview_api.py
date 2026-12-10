"""W-05: pre-publish evaluation and question completion through the API."""

import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.eval import create_eval_question, run_eval_endpoint, update_eval_question
from app.evaluation.anchors import quote_digest
from app.models.eval import EvalQuestion
from app.schemas.eval import EvalQuestionCreate, EvalQuestionUpdate, EvalRunRequest


def version_row(kb_id, *, index_status="indexed", publish_status="pending", document_id=None):
    return SimpleNamespace(
        id=uuid.uuid4(), document_id=document_id or uuid.uuid4(), index_status=index_status,
        publish_status=publish_status, knowledge_base_id=kb_id,
    )


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows


class PreviewRunTest(unittest.IsolatedAsyncioTestCase):
    async def _call(self, kb_id, version_ids, rows, *, permission=None):
        run = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
        audit = AsyncMock()
        db = SimpleNamespace(
            get=AsyncMock(return_value=SimpleNamespace(workspace_id=uuid.uuid4())),
            execute=AsyncMock(return_value=Rows(rows)),
        )
        with (
            patch("app.api.v1.eval.require_kb_ai_consume", new=AsyncMock()),
            patch("app.api.v1.eval.require_kb_permission", new=permission or AsyncMock()) as require,
            patch("app.api.v1.eval.preflight_user_budget", new=AsyncMock()),
            patch("app.api.v1.eval.resolve_workspace_runtime_settings",
                  new=AsyncMock(return_value=({}, {"state": "primary"}))),
            patch("app.api.v1.eval.get_effective_settings", new=AsyncMock(return_value={})),
            patch("app.api.v1.eval.run_eval", new=run),
            patch("app.api.v1.eval.record_audit_log", new=audit),
        ):
            await run_eval_endpoint(
                kb_id,
                EvalRunRequest(preview_version_ids=version_ids),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=db,
            )
        return run, require, audit

    async def test_owner_runs_a_pending_version_and_the_run_is_audited(self) -> None:
        kb_id = uuid.uuid4()
        row = version_row(kb_id)
        run, require, audit = await self._call(kb_id, [row.id, row.id], [row])
        self.assertEqual(("owner",), require.await_args.kwargs["levels"])
        self.assertEqual([row.id], run.await_args.kwargs["preview_version_ids"])
        self.assertEqual("eval.preview_run", audit.await_args.kwargs["action"])

    async def test_non_owner_is_refused(self) -> None:
        kb_id = uuid.uuid4()
        denied = AsyncMock(side_effect=HTTPException(status_code=403, detail="denied"))
        with self.assertRaises(HTTPException) as raised:
            await self._call(kb_id, [uuid.uuid4()], [], permission=denied)
        self.assertEqual(403, raised.exception.status_code)

    async def test_only_indexed_pending_versions_of_this_knowledge_base(self) -> None:
        kb_id = uuid.uuid4()
        shared_document = uuid.uuid4()
        for rows in (
            [version_row(uuid.uuid4())],
            [version_row(kb_id, publish_status="published")],
            [version_row(kb_id, index_status="failed")],
            [version_row(kb_id, document_id=shared_document), version_row(kb_id, document_id=shared_document)],
            [],
        ):
            with self.subTest(rows=rows), self.assertRaises(HTTPException) as raised:
                await self._call(kb_id, [row.id for row in rows] or [uuid.uuid4()], rows)
            self.assertEqual(409, raised.exception.status_code)
            self.assertEqual("version_not_previewable", raised.exception.detail["code"])

    async def test_ordinary_run_needs_no_owner_permission(self) -> None:
        run, require, audit = await self._call(uuid.uuid4(), None, [])
        require.assert_not_awaited()
        audit.assert_not_awaited()
        self.assertNotIn("preview_version_ids", run.await_args.kwargs)


class Scalars:
    def __init__(self, values):
        self.values = values

    def __iter__(self):
        return iter(self.values)


class QuestionAnchorApiTest(unittest.IsolatedAsyncioTestCase):
    def test_schema_normalizes_and_rejects_anchors(self) -> None:
        document_id = uuid.uuid4()
        payload = EvalQuestionUpdate(evidence_anchors=[{"document_id": str(document_id), "quote": "7 天内"}])
        self.assertEqual(quote_digest("7 天内"), payload.evidence_anchors[0]["quote_sha256"])
        for anchors in (
            [{"document_id": str(document_id), "quote": "x", "quote_sha256": "0" * 64}],
            ["x", {"document_id": str(document_id), "quote": "x"}],
        ):
            with self.subTest(anchors=anchors), self.assertRaises(ValidationError):
                EvalQuestionCreate(question="q", evidence_anchors=anchors)

    async def test_update_completes_anchors_and_drops_stale_chunk_ids(self) -> None:
        kb_id = uuid.uuid4()
        document_id = uuid.uuid4()
        question = EvalQuestion(id=uuid.uuid4(), knowledge_base_id=kb_id, question="q",
                                expected_chunk_ids=[str(uuid.uuid4())])
        db = SimpleNamespace(
            get=AsyncMock(return_value=question),
            scalars=AsyncMock(return_value=Scalars([document_id])),
            commit=AsyncMock(),
            refresh=AsyncMock(),
        )
        payload = EvalQuestionUpdate(
            evidence_anchors=[{"document_id": str(document_id), "quote": "7 天内"}],
            expected_answer="7 天内提交。",
        )
        with (
            patch("app.api.v1.eval.require_kb_permission", new=AsyncMock()) as require,
            patch("app.api.v1.eval.record_audit_log", new=AsyncMock()) as audit,
        ):
            updated = await update_eval_question(
                question.id, payload, user=SimpleNamespace(id=uuid.uuid4(), is_demo=False), db=db
            )
        self.assertEqual(("write", "owner"), require.await_args.kwargs["levels"])
        self.assertEqual(str(document_id), updated.evidence_anchors[0]["document_id"])
        self.assertIsNone(updated.expected_chunk_ids)
        self.assertEqual("7 天内提交。", updated.expected_answer)
        self.assertEqual(["evidence_anchors", "expected_answer"], audit.await_args.kwargs["metadata"]["fields"])

    async def test_anchor_documents_must_belong_to_the_knowledge_base(self) -> None:
        payload = EvalQuestionCreate(
            question="q", evidence_anchors=[{"document_id": str(uuid.uuid4()), "quote": "7 天内"}]
        )
        db = SimpleNamespace(scalars=AsyncMock(return_value=Scalars([])), add=lambda item: None)
        with (
            patch("app.api.v1.eval.require_kb_permission", new=AsyncMock()),
            self.assertRaises(HTTPException) as raised,
        ):
            await create_eval_question(uuid.uuid4(), payload, user=SimpleNamespace(is_demo=False), db=db)
        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual("evidence_anchor_document_outside_kb", raised.exception.detail["code"])


if __name__ == "__main__":
    unittest.main()

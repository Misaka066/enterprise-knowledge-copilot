"""I-07: business applicability of documents."""

import unittest
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy.dialects import postgresql

from app.api.v1.documents import update_document_applicability
from app.models.document import Document
from app.retrieval.applicability import (
    applicable_condition,
    business_today,
    describe_applicability,
)
from app.retrieval.vector_search import served_version_condition
from app.schemas.document import DocumentApplicabilityUpdate
from app.services import document_service
from app.services.applicability_service import version_status

VERSIONS = Path(__file__).parents[1] / "alembic" / "versions"
TODAY = date(2026, 9, 23)


def _document(**fields) -> Document:
    values = {
        "id": uuid.uuid4(),
        "knowledge_base_id": uuid.uuid4(),
        "filename": "制度.md",
        "current_version_id": uuid.uuid4(),
        "applicability_note": "",
    }
    values.update(fields)
    return Document(**values)


class BusinessTodayTest(unittest.TestCase):
    def test_day_turns_at_shanghai_midnight(self):
        self.assertEqual(date(2026, 9, 23), business_today(datetime(2026, 9, 22, 16, 0, tzinfo=timezone.utc)))
        self.assertEqual(date(2026, 9, 22), business_today(datetime(2026, 9, 22, 15, 59, tzinfo=timezone.utc)))

    def test_naive_now_is_utc(self):
        self.assertEqual(date(2026, 9, 23), business_today(datetime(2026, 9, 22, 16, 0)))


class DescribeApplicabilityTest(unittest.TestCase):
    def test_no_period_is_unspecified_and_served(self):
        described = describe_applicability(_document(), today=TODAY)
        self.assertEqual("unspecified", described.status)
        self.assertTrue(described.served)

    def test_bounds_are_inclusive(self):
        first_day = describe_applicability(_document(effective_from=TODAY), today=TODAY)
        last_day = describe_applicability(_document(effective_until=TODAY), today=TODAY)
        self.assertEqual("effective", first_day.status)
        self.assertEqual("effective", last_day.status)

    def test_future_rule_is_not_current(self):
        described = describe_applicability(_document(effective_from=date(2026, 10, 1)), today=TODAY)
        self.assertEqual("not_yet_effective", described.status)
        self.assertFalse(described.served)

    def test_lapsed_rule_is_expired(self):
        described = describe_applicability(_document(effective_until=date(2026, 9, 22)), today=TODAY)
        self.assertEqual("expired", described.status)
        self.assertFalse(described.served)

    def test_applicable_successor_supersedes(self):
        old = _document()
        new = _document(supersedes_document_id=old.id, effective_from=TODAY)
        described = describe_applicability(old, today=TODAY, superseded_by=new)
        self.assertEqual("superseded", described.status)
        self.assertEqual(new.id, described.superseded_by_document_id)

    def test_future_successor_leaves_old_rule_in_service(self):
        old = _document()
        new = _document(supersedes_document_id=old.id, effective_from=date(2026, 10, 1))
        described = describe_applicability(old, today=TODAY, superseded_by=new)
        self.assertEqual("unspecified", described.status)
        self.assertIsNone(described.superseded_by_document_id)

    def test_lapsed_successor_keeps_the_old_rule_retired(self):
        # A replacement is a retirement: when the successor itself lapses (or
        # a later successor has not started yet), the old rule does not return.
        old = _document()
        new = _document(
            supersedes_document_id=old.id,
            effective_from=date(2025, 1, 1),
            effective_until=date(2025, 12, 31),
        )
        described = describe_applicability(old, today=TODAY, superseded_by=new)
        self.assertEqual("superseded", described.status)
        self.assertEqual("expired", describe_applicability(new, today=TODAY).status)

    def test_successor_without_served_version_does_not_supersede(self):
        old = _document()
        new = _document(supersedes_document_id=old.id, current_version_id=None)
        self.assertEqual("unspecified", describe_applicability(old, today=TODAY, superseded_by=new).status)


class ApplicableConditionSqlTest(unittest.TestCase):
    def _sql(self, clause) -> str:
        return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))

    def test_filter_bounds_both_ends_and_excludes_applicable_successors(self):
        sql = self._sql(applicable_condition(TODAY))
        self.assertIn("documents.effective_from IS NULL OR documents.effective_from <= '2026-09-23'", sql)
        self.assertIn("documents.effective_until IS NULL OR documents.effective_until >= '2026-09-23'", sql)
        self.assertIn("NOT (EXISTS (SELECT", sql)
        self.assertIn("documents_1.supersedes_document_id = documents.id", sql)
        self.assertIn("documents_1.current_version_id IS NOT NULL", sql)
        self.assertIn("documents_1.effective_from <= '2026-09-23'", sql)
        # The successor's end date never resurrects the rule it replaced.
        self.assertNotIn("documents_1.effective_until", sql)

    def test_served_version_applies_filter_but_trial_version_bypasses_it(self):
        version_id = uuid.uuid4()
        sql = self._sql(served_version_condition([version_id], today=TODAY))
        current, _, trial = sql.rpartition(" OR chunks.document_version_id IN")
        self.assertIn("documents.effective_from", current)
        self.assertNotIn("effective", trial)


class VersionStatusTest(unittest.TestCase):
    def test_statuses(self):
        document = _document()
        self.assertEqual("current", version_status(chunk_version_id=document.current_version_id, document=document))
        self.assertEqual("outdated", version_status(chunk_version_id=uuid.uuid4(), document=document))
        self.assertEqual("deleted", version_status(chunk_version_id=None, document=document))
        self.assertEqual("deleted", version_status(chunk_version_id=uuid.uuid4(), document=None))


class _ServiceSession:
    def __init__(self, *documents: Document) -> None:
        self.documents = {item.id: item for item in documents}
        self.commits = 0
        self.added = []
        self.locked = []

    async def get(self, model, object_id, **kwargs):
        if kwargs.get("with_for_update"):
            self.locked.append((model.__name__, object_id))
        if model is Document:
            return self.documents.get(object_id)
        return SimpleNamespace(id=object_id)

    def add(self, item):
        self.added.append(item)

    async def flush(self):
        return None

    async def commit(self):
        self.commits += 1

    async def refresh(self, _item):
        return None

    async def scalars(self, _statement):
        # No feedback case links these documents.
        return []


class SetApplicabilityTest(unittest.IsolatedAsyncioTestCase):
    async def _set(self, db, document, **fields):
        with patch("app.services.document_service.record_audit_log", new=AsyncMock()) as audit:
            result = await document_service.set_document_applicability(
                db, document, actor_id=uuid.uuid4(), fields=fields
            )
        return result, audit

    async def _rejects(self, code, db, document, **fields):
        with self.assertRaises(document_service.InvalidDocumentApplicability) as raised:
            await self._set(db, document, **fields)
        self.assertEqual(code, str(raised.exception))
        self.assertEqual(0, db.commits)

    async def test_partial_update_keeps_other_fields_and_audits(self):
        document = _document(effective_from=date(2026, 1, 1), effective_until=date(2026, 12, 31))
        db = _ServiceSession(document)
        result, audit = await self._set(db, document, effective_until=None)
        self.assertEqual(date(2026, 1, 1), result.effective_from)
        self.assertIsNone(result.effective_until)
        self.assertEqual(1, db.commits)
        metadata = audit.await_args.kwargs["metadata"]
        self.assertEqual("2026-12-31", metadata["before"]["effective_until"])
        self.assertIsNone(metadata["after"]["effective_until"])
        self.assertEqual("document.applicability", audit.await_args.kwargs["action"])

    async def test_inverted_period_is_rejected_against_stored_bound(self):
        document = _document(effective_from=date(2026, 10, 1))
        await self._rejects("invalid_effective_period", _ServiceSession(document), document, effective_until=date(2026, 9, 1))

    async def test_replacement_must_be_other_document_in_same_kb(self):
        document = _document()
        stranger = _document()
        db = _ServiceSession(document, stranger)
        await self._rejects("supersedes_self", db, document, supersedes_document_id=document.id)
        await self._rejects("supersedes_not_in_knowledge_base", db, document, supersedes_document_id=stranger.id)
        await self._rejects("supersedes_not_in_knowledge_base", db, document, supersedes_document_id=uuid.uuid4())

    async def test_replacement_cycle_is_rejected(self):
        kb_id = uuid.uuid4()
        a = _document(knowledge_base_id=kb_id)
        b = _document(knowledge_base_id=kb_id, supersedes_document_id=a.id)
        c = _document(knowledge_base_id=kb_id, supersedes_document_id=b.id)
        db = _ServiceSession(a, b, c)
        await self._rejects("supersedes_cycle", db, a, supersedes_document_id=c.id)

    async def test_replacement_within_kb_is_saved_under_a_kb_lock(self):
        kb_id = uuid.uuid4()
        old = _document(knowledge_base_id=kb_id)
        new = _document(knowledge_base_id=kb_id)
        db = _ServiceSession(old, new)
        result, _ = await self._set(db, new, supersedes_document_id=old.id)
        self.assertEqual(old.id, result.supersedes_document_id)
        # Concurrent A->B / B->A links are serialised on the knowledge base.
        self.assertIn(("KnowledgeBase", kb_id), db.locked)

    async def test_period_only_change_takes_no_kb_lock(self):
        document = _document()
        db = _ServiceSession(document)
        await self._set(db, document, effective_from=TODAY)
        self.assertNotIn("KnowledgeBase", [name for name, _ in db.locked])

    async def test_note_is_redacted_before_it_is_fitted(self):
        document = _document()
        result, audit = await self._set(
            _ServiceSession(document), document, applicability_note="说明" * 95 + " 13812345678"
        )
        self.assertLessEqual(len(result.applicability_note), 200)
        self.assertNotIn("1381234", result.applicability_note)
        self.assertEqual(result.applicability_note, audit.await_args.kwargs["metadata"]["after"]["applicability_note"])

    async def test_note_is_trimmed_and_redacted(self):
        document = _document()
        result, _ = await self._set(
            _ServiceSession(document), document, applicability_note="  联系 13812345678 确认  "
        )
        self.assertNotIn("13812345678", result.applicability_note)
        self.assertFalse(result.applicability_note.startswith(" "))

    async def test_unknown_field_is_rejected(self):
        document = _document()
        await self._rejects("invalid_applicability_field", _ServiceSession(document), document, filename="x")


class ApplicabilityEndpointTest(unittest.IsolatedAsyncioTestCase):
    async def test_owner_permission_is_required(self):
        document = _document()
        db = SimpleNamespace(get=AsyncMock(return_value=document))
        permission = AsyncMock(side_effect=HTTPException(status_code=403, detail="denied"))
        with patch("app.api.v1.documents.require_kb_permission", new=permission):
            with self.assertRaises(HTTPException) as raised:
                await update_document_applicability(
                    document.id,
                    DocumentApplicabilityUpdate(effective_from=TODAY),
                    user=SimpleNamespace(id=uuid.uuid4()),
                    db=db,
                )
        self.assertEqual(403, raised.exception.status_code)
        self.assertEqual(("owner",), permission.await_args.kwargs["levels"])

    async def test_invalid_period_maps_to_422_and_only_sent_fields_reach_service(self):
        document = _document()
        db = SimpleNamespace(get=AsyncMock(return_value=document))
        service = AsyncMock(
            side_effect=document_service.InvalidDocumentApplicability("invalid_effective_period")
        )
        with (
            patch("app.api.v1.documents.require_kb_permission", new=AsyncMock()),
            patch("app.api.v1.documents.document_service.set_document_applicability", new=service),
        ):
            with self.assertRaises(HTTPException) as raised:
                await update_document_applicability(
                    document.id,
                    DocumentApplicabilityUpdate(effective_until=None),
                    user=SimpleNamespace(id=uuid.uuid4()),
                    db=db,
                )
        self.assertEqual(422, raised.exception.status_code)
        self.assertEqual({"effective_until": None}, service.await_args.kwargs["fields"])

    async def test_missing_document_is_404(self):
        db = SimpleNamespace(get=AsyncMock(return_value=None))
        with self.assertRaises(HTTPException) as raised:
            await update_document_applicability(
                uuid.uuid4(),
                DocumentApplicabilityUpdate(),
                user=SimpleNamespace(id=uuid.uuid4()),
                db=db,
            )
        self.assertEqual(404, raised.exception.status_code)


class Migration0042Test(unittest.TestCase):
    def test_migration_follows_0041(self):
        source = (VERSIONS / "20260923_0042_document_applicability.py").read_text(encoding="utf-8")
        self.assertIn('revision: str = "20260923_0042"', source)
        self.assertIn('down_revision: str | None = "20260922_0041"', source)
        for column in ("effective_from", "effective_until", "supersedes_document_id", "applicability_note"):
            self.assertIn(f'"{column}"', source)
        self.assertIn('sa.ForeignKey("documents.id", ondelete="SET NULL")', source)
        self.assertIn("effective_from <= effective_until", source)
        heads = [
            path.name
            for path in VERSIONS.glob("*.py")
            if 'down_revision: str | None = "20260922_0041"' in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(["20260923_0042_document_applicability.py"], heads)

    def test_orm_matches_migration(self):
        table = Document.__table__
        self.assertTrue(table.c.effective_from.nullable)
        self.assertTrue(table.c.effective_until.nullable)
        self.assertEqual("SET NULL", next(iter(table.c.supersedes_document_id.foreign_keys)).ondelete)
        self.assertEqual("", table.c.applicability_note.default.arg)


if __name__ == "__main__":
    unittest.main()

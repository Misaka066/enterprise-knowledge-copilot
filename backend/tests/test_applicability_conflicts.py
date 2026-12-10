"""Wrap-up batch, I-07: documents that look like versions of one matter but
have no replacement link are shown as such, never blended silently; and an
evaluation can pin the day applicability is judged on."""

import unittest
import uuid
from datetime import date

from sqlalchemy.dialects import postgresql

from app.retrieval.applicability import (
    MAX_CONFLICT_GROUP,
    business_today,
    matter_anchor,
    matter_key,
    possible_conflicts,
    use_business_date,
)
from app.services import applicability_service
from app.services.chat_service import _mark_possible_conflicts


class MatterKeyTest(unittest.TestCase):
    def test_year_date_and_version_marks_do_not_separate_one_matter(self):
        same = [
            "报销制度2025.pdf",
            "报销制度（2026修订）.docx",
            "报销制度v2.pdf",
            "报销制度-2026年版.PDF",
            "《报销制度》最新版.pdf",
        ]
        self.assertEqual({"报销制度"}, {matter_key(name) for name in same})
        self.assertEqual(matter_key("员工守则.doc"), matter_key("第二版 员工守则.doc"))
        self.assertEqual(matter_key("Travel Policy.pdf"), matter_key("travel policy v2 final.pdf"))
        self.assertEqual(matter_key("travel policy.pdf"), matter_key("travel_policy (copy).pdf"))

    def test_dated_series_fiscal_years_and_technical_names_stay_apart(self):
        """Review P2-3: these share a stem but are different matters."""

        apart = [
            ("周报2026-09-01.docx", "周报2026-09-08.docx"),
            ("会议纪要20260901.docx", "会议纪要20260908.docx"),
            ("2026年9月例会纪要.docx", "2026年8月例会纪要.docx"),
            ("2025年度预算.xlsx", "2026年度预算.xlsx"),
            ("GB2019 安全规范.pdf", "GB2020 安全规范.pdf"),
            ("IPv4 addressing.pdf", "IPv6 addressing.pdf"),
            ("copyright notice.pdf", "right notice.pdf"),
            ("ISO 20000-1 guide.pdf", "ISO 20000-2 guide.pdf"),
        ]
        for left, right in apart:
            with self.subTest(left=left):
                self.assertNotEqual(matter_key(left), matter_key(right))

    def test_sequence_numbers_and_different_titles_stay_apart(self):
        self.assertNotEqual(matter_key("会议纪要1.docx"), matter_key("会议纪要2.docx"))
        self.assertNotEqual(matter_key("员工手册.pdf"), matter_key("员工手册-附录.pdf"))
        self.assertIsNone(matter_key("1.pdf"))
        self.assertIsNone(matter_key("2026.pdf"))
        self.assertIsNone(matter_key(""))
        # Too little left to compare: generic stems never group documents.
        self.assertIsNone(matter_key("通知2026.pdf"))
        self.assertIsNone(matter_key("faq v2.pdf"))


class PossibleConflictsTest(unittest.TestCase):
    def test_groups_by_knowledge_base_and_key(self):
        kb, other_kb = uuid.uuid4(), uuid.uuid4()
        a, b, c, d = (uuid.uuid4() for _ in range(4))
        conflicts = possible_conflicts(
            [
                (a, kb, "报销制度2025.pdf"),
                (b, kb, "报销制度2026.pdf"),
                (c, other_kb, "报销制度2026.pdf"),  # another knowledge base
                (d, kb, "差旅办法.pdf"),
                (a, kb, "报销制度2025.pdf"),  # a second chunk of the same document
            ]
        )
        self.assertEqual({a: [b], b: [a]}, conflicts)

    def test_a_series_larger_than_the_cap_gets_no_hint(self):
        """Review P2-4: a stem shared by many documents is a series, not
        competing editions; listing all of them would be noise."""

        kb = uuid.uuid4()
        for size, expect_hint in ((MAX_CONFLICT_GROUP, True), (MAX_CONFLICT_GROUP + 1, False)):
            with self.subTest(size=size):
                docs = [(uuid.uuid4(), kb, f"报销制度v{index}.pdf") for index in range(size)]
                self.assertEqual(expect_hint, bool(possible_conflicts(docs)))

    def test_every_variant_of_a_matter_contains_the_anchor(self):
        variants = ["报销制度2025.pdf", "《报销制度》最新版.pdf", "第二版 报销制度.doc", "报销制度v2.pdf"]
        anchor = matter_anchor(variants[0])
        self.assertEqual("报销制", anchor)
        for name in variants:
            self.assertIn(anchor, name.lower())
        self.assertEqual("trav", matter_anchor("Travel Policy v2.pdf"))
        self.assertIn("trav", "travel_policy (copy).pdf")
        self.assertIsNone(matter_anchor("1.pdf"))

    def test_live_citations_are_marked_both_ways(self):
        kb = str(uuid.uuid4())
        a, b, c = (str(uuid.uuid4()) for _ in range(3))
        payloads = _mark_possible_conflicts(
            [
                {"document_id": a, "knowledge_base_id": kb, "filename": "报销制度2025.pdf"},
                {"document_id": b, "knowledge_base_id": kb, "filename": "报销制度（2026修订）.pdf"},
                {"document_id": a, "knowledge_base_id": kb, "filename": "报销制度2025.pdf"},
                {"document_id": c, "knowledge_base_id": kb, "filename": "差旅办法.pdf"},
            ]
        )
        self.assertEqual(
            [[b], [a], [b], []], [item["possible_conflict_document_ids"] for item in payloads]
        )


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _Session:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []

    async def execute(self, statement):
        self.statements.append(
            str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
        )
        return _Result(self.rows)


class ServedConflictsTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_served_documents_of_the_listed_knowledge_bases(self):
        kb = uuid.uuid4()
        listed = type(
            "Doc",
            (),
            {
                "id": uuid.uuid4(),
                "knowledge_base_id": kb,
                "current_version_id": uuid.uuid4(),
                "filename": "报销制度2025.pdf",
            },
        )()
        twin, unrelated = uuid.uuid4(), uuid.uuid4()
        session = _Session(
            [
                (listed.id, kb, "报销制度2025.pdf"),
                (twin, kb, "报销制度2026.pdf"),
                (unrelated, kb, "差旅办法.pdf"),
            ]
        )
        conflicts = await applicability_service.served_conflicts(
            session, [listed], today=date(2026, 9, 23)
        )
        self.assertEqual({listed.id: [(twin, "报销制度2026.pdf")]}, conflicts)
        sql = session.statements[0]
        # Same served judgement as retrieval: current version, in period, not
        # replaced by a started successor.
        self.assertIn("documents.current_version_id IS NOT NULL", sql)
        self.assertIn("documents.effective_from <= '2026-09-23'", sql)
        self.assertIn("NOT (EXISTS", sql)
        # Review P2-4: only candidates sharing the listed document's anchor are
        # loaded, never the whole knowledge base.
        self.assertIn("documents.filename ILIKE '%%' || '报销制' || '%%' ESCAPE '/'", sql)

    async def test_documents_without_a_key_or_not_served_need_no_query(self):
        kb = uuid.uuid4()
        docs = [
            type("Doc", (), {"id": uuid.uuid4(), "knowledge_base_id": kb, "current_version_id": uuid.uuid4(),
                             "filename": "1.pdf"})(),
            type("Doc", (), {"id": uuid.uuid4(), "knowledge_base_id": kb, "current_version_id": None,
                             "filename": "报销制度.pdf"})(),
        ]
        session = _Session([])
        self.assertEqual({}, await applicability_service.served_conflicts(session, docs))
        self.assertEqual([], session.statements)

    async def test_no_documents_means_no_query(self):
        session = _Session([])
        self.assertEqual({}, await applicability_service.served_conflicts(session, []))
        self.assertEqual([], session.statements)


class PinnedBusinessDateTest(unittest.IsolatedAsyncioTestCase):
    async def test_pinned_day_applies_inside_and_resets_after(self):
        real = business_today()
        with use_business_date(date(2027, 1, 1)):
            self.assertEqual(date(2027, 1, 1), business_today())
            # An explicit clock still wins (used by tests of the day boundary).
            from datetime import datetime, timezone

            self.assertEqual(
                date(2026, 1, 2), business_today(datetime(2026, 1, 1, 16, 0, tzinfo=timezone.utc))
            )
        self.assertEqual(real, business_today())


if __name__ == "__main__":
    unittest.main()

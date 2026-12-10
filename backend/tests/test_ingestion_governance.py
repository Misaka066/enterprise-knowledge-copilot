import unittest
from unittest.mock import AsyncMock, patch
import uuid
import io

from app.ingestion.base import Block, ParsedDocument
from app.ingestion.cleaning import clean_parsed_document
from app.ingestion.chunker import chunk_document
from app.ingestion.quality import evaluate_parsed_document
from app.ingestion.redaction import redact_parsed_document
from app.ingestion.parsers.docx import parse_docx
from app.models.document import DocumentVersion
from app.models.ingest_job import IngestJob
from app.services.document_service import InvalidDocumentReview, review_document_version


class CleaningGovernanceTest(unittest.TestCase):
    def test_removes_repeated_page_edges_without_storing_original_text(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="机密文档", page=1),
                Block(text="第一页正文", page=1),
                Block(text="机密文档", page=2),
                Block(text="第二页正文", page=2),
                Block(text="机密文档", page=3),
                Block(text="第三页正文", page=3),
            ],
            page_count=3,
            parser_name="native_pdf",
        )

        report = clean_parsed_document(parsed)

        self.assertNotIn("机密文档", [block.text for block in parsed.blocks])
        self.assertEqual(3, report.removed_repeated_blocks)
        self.assertNotIn("机密文档", str(report.as_metadata()))

    def test_two_page_unique_body_is_never_treated_as_repeated_edge(self):
        # I-01 regression: 2 pages x 6 distinct paragraphs used to lose 8 of 12
        # blocks because a single occurrence already satisfied count / pages >= 0.5.
        parsed = ParsedDocument(
            blocks=[
                Block(text=f"第{page}页第{index}段：这是独立的业务正文内容。", page=page)
                for page in (1, 2)
                for index in range(1, 7)
            ],
            page_count=2,
            parser_name="native_pdf",
        )

        report = clean_parsed_document(parsed)

        self.assertEqual(0, report.removed_repeated_blocks)
        self.assertEqual(12, len(parsed.blocks))
        self.assertEqual((), report.removed_pages)

    def test_two_page_real_header_is_removed_but_body_kept(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="内部资料 请勿外传", page=1),
                Block(text="第一页正文一", page=1),
                Block(text="第一页正文二", page=1),
                Block(text="内部资料 请勿外传", page=2),
                Block(text="第二页正文一", page=2),
                Block(text="第二页正文二", page=2),
            ],
            page_count=2,
            parser_name="native_pdf",
        )

        report = clean_parsed_document(parsed)

        self.assertEqual(2, report.removed_repeated_blocks)
        self.assertEqual((1, 2), report.removed_pages)
        self.assertEqual(
            ["第一页正文一", "第一页正文二", "第二页正文一", "第二页正文二"],
            [block.text for block in parsed.blocks],
        )

    def test_same_page_repeat_does_not_count_as_cross_page_boilerplate(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="重要提示：请先阅读", page=1),
                Block(text="第一页正文", page=1),
                Block(text="重要提示：请先阅读", page=1),
                Block(text="第二页正文一", page=2),
                Block(text="第二页正文二", page=2),
            ],
            page_count=2,
            parser_name="native_pdf",
        )

        report = clean_parsed_document(parsed)

        self.assertEqual(0, report.removed_repeated_blocks)
        self.assertEqual(5, len(parsed.blocks))

    def test_repeated_edge_never_empties_a_short_page(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="机密文档", page=1),
                Block(text="第一页正文", page=1),
                Block(text="机密文档", page=2),
                Block(text="第二页正文", page=2),
                Block(text="机密文档", page=3),
            ],
            page_count=3,
            parser_name="native_pdf",
        )

        report = clean_parsed_document(parsed)

        self.assertEqual(2, report.removed_repeated_blocks)
        self.assertEqual((1, 2), report.removed_pages)
        self.assertEqual((3,), report.protected_pages)
        self.assertEqual(
            ["第一页正文", "第二页正文", "机密文档"],
            [block.text for block in parsed.blocks],
        )

    def test_long_edge_paragraph_is_body_even_when_repeated(self):
        paragraph = "适用范围：" + "本制度适用于全体在职员工及外包人员，" * 12
        parsed = ParsedDocument(
            blocks=[
                Block(text=paragraph, page=1),
                Block(text="第一页正文", page=1),
                Block(text=paragraph, page=2),
                Block(text="第二页正文", page=2),
            ],
            page_count=2,
            parser_name="native_pdf",
        )

        report = clean_parsed_document(parsed)

        self.assertEqual(0, report.removed_repeated_blocks)
        self.assertEqual(4, len(parsed.blocks))

    def test_cleaning_metadata_exposes_only_hashes_and_counts(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="内部资料 请勿外传", page=1),
                Block(text="第一页正文", page=1),
                Block(text="内部资料 请勿外传", page=2),
                Block(text="第二页正文", page=2),
            ],
            page_count=2,
            parser_name="native_pdf",
        )

        metadata = clean_parsed_document(parsed).as_metadata()

        self.assertEqual("cleaning-v3", metadata["policy_version"])
        self.assertEqual(1, len(metadata["removed_hashes"]))
        self.assertEqual(64, len(metadata["removed_hashes"][0]))
        for value in ("内部资料", "请勿外传", "正文"):
            self.assertNotIn(value, str(metadata))


class RedactionGovernanceTest(unittest.TestCase):
    def test_redacts_deterministic_pii_with_stable_placeholders(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="电话 13800138000，邮箱 alice@example.com"),
                Block(text="再次联系 13800138000；IP 192.168.1.10"),
            ]
        )

        report = redact_parsed_document(parsed)
        output = "\n".join(block.text for block in parsed.blocks)

        self.assertEqual("redacted", report.status)
        self.assertEqual(2, output.count("[PHONE_1]"))
        self.assertIn("[EMAIL_1]", output)
        self.assertIn("[IP_ADDRESS_1]", output)
        self.assertNotIn("13800138000", output)
        self.assertNotIn("alice@example.com", str(report.as_metadata()))

    def test_only_valid_checksum_values_are_redacted(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="身份证 11010519491231002X；银行卡 4111 1111 1111 1111")
            ]
        )

        redact_parsed_document(parsed)

        self.assertIn("[ID_CARD_1]", parsed.blocks[0].text)
        self.assertIn("[BANK_CARD_1]", parsed.blocks[0].text)

    def test_image_assets_require_review_before_publication(self):
        parsed = ParsedDocument(
            blocks=[Block(text="[IMAGE]", block_type="image", source_ref="page:1")]
        )

        report = redact_parsed_document(parsed)

        self.assertEqual("review_required", report.status)

    def test_contextual_name_and_address_are_redacted_and_require_review(self):
        parsed = ParsedDocument(
            blocks=[Block(text="联系人：张三，收货地址：北京市海淀区中关村路1号")]
        )

        report = redact_parsed_document(parsed)

        self.assertEqual("review_required", report.status)
        self.assertIn("[NAME_1]", parsed.blocks[0].text)
        self.assertIn("[ADDRESS_1]", parsed.blocks[0].text)
        self.assertNotIn("张三", parsed.blocks[0].text)


class QualityGovernanceTest(unittest.TestCase):
    def test_hard_failure_cannot_be_offset_by_score(self):
        parsed = ParsedDocument(
            blocks=[Block(text="完整正文", page=1, confidence=1.0)],
            page_count=2,
            parser_name="native_pdf",
        )

        quality = evaluate_parsed_document(parsed, expected_pages=2)

        self.assertEqual("failed", quality.status)
        self.assertIn("pdf_page_coverage_too_low", quality.hard_failures)
        self.assertEqual("quality-v3", quality.as_metadata()["policy_version"])

    def test_numeric_table_is_not_treated_as_numeric_only_prose(self):
        parsed = ParsedDocument(
            blocks=[
                Block(
                    text="100 200 300 400",
                    block_type="table",
                    source_ref="sheet:1",
                )
            ],
            parser_name="docx",
        )

        quality = evaluate_parsed_document(parsed)

        self.assertNotIn("numeric_or_page_number_only", quality.hard_failures)


class _ReviewSession:
    def __init__(self):
        self.added = []
        self.commits = 0

    async def scalar(self, statement):
        return None

    def add(self, item):
        self.added.append(item)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        return None


class ReviewGovernanceTest(unittest.IsolatedAsyncioTestCase):
    async def test_approval_is_immutable_and_creates_one_index_job(self):
        version = DocumentVersion(
            id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            version_no=2,
            file_path="/tmp/redacted-candidate.pdf",
            quality_status="degraded",
            review_status="pending",
            index_status="candidate",
            redaction_status="redacted",
            scan_status="clean",
        )
        db = _ReviewSession()
        enqueue = AsyncMock()

        with patch("app.services.document_service.enqueue_ingest", new=enqueue):
            reviewed, job = await review_document_version(
                db,
                version,
                decision="approve",
                reason="关键页已人工核对",
                idempotency_key="review-1",
                actor_id=uuid.uuid4(),
            )

        self.assertEqual("approved", reviewed.review_status)
        self.assertIsInstance(job, IngestJob)
        self.assertEqual(1, len([item for item in db.added if isinstance(item, IngestJob)]))
        enqueue.assert_awaited_once_with(str(job.id))

        with self.assertRaises(InvalidDocumentReview):
            await review_document_version(
                db,
                version,
                decision="reject",
                reason="改变决定",
                idempotency_key="review-2",
                actor_id=uuid.uuid4(),
            )

    async def test_failed_version_cannot_be_approved(self):
        version = DocumentVersion(
            id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            version_no=1,
            file_path="/tmp/rejected.pdf",
            quality_status="failed",
            review_status="pending",
            index_status="skipped",
            redaction_status="redacted",
            scan_status="clean",
        )

        with self.assertRaisesRegex(InvalidDocumentReview, "version_not_approvable"):
            await review_document_version(
                _ReviewSession(),
                version,
                decision="approve",
                reason="不应放行",
                idempotency_key="review-failed",
                actor_id=uuid.uuid4(),
            )

    async def test_failed_candidate_with_redaction_review_cannot_be_approved(self):
        version = DocumentVersion(
            id=uuid.uuid4(),
            document_id=uuid.uuid4(),
            version_no=1,
            file_path="/tmp/failed-candidate.pdf",
            quality_status="failed",
            review_status="pending",
            index_status="candidate",
            redaction_status="review_required",
            scan_status="clean",
        )

        with self.assertRaisesRegex(InvalidDocumentReview, "version_not_approvable"):
            await review_document_version(
                _ReviewSession(),
                version,
                decision="approve",
                reason="质量不达标不应放行",
                idempotency_key="review-failed-candidate",
                actor_id=uuid.uuid4(),
            )


class DocxStructureGovernanceTest(unittest.TestCase):
    @staticmethod
    def _bytes(builder) -> bytes:
        from docx import Document

        document = Document()
        builder(document)
        output = io.BytesIO()
        document.save(output)
        return output.getvalue()

    def test_preserves_paragraph_table_order_and_merge_metadata(self):
        def build(document):
            document.add_heading("费用制度", level=1)
            document.add_paragraph("表格之前")
            table = document.add_table(rows=2, cols=3)
            table.cell(0, 0).text = "部门"
            table.cell(0, 1).text = "金额"
            table.cell(0, 2).text = "备注"
            table.cell(1, 0).merge(table.cell(1, 1)).text = "研发部"
            table.cell(1, 2).text = "通过"
            document.add_paragraph("表格之后")

        parsed = parse_docx(self._bytes(build))

        self.assertEqual(["text", "table", "text"], [block.block_type for block in parsed.blocks])
        self.assertEqual("表格之前", parsed.blocks[0].text)
        self.assertEqual("表格之后", parsed.blocks[2].text)
        merged = [
            cell
            for cell in parsed.blocks[1].metadata["cells"]
            if cell["row"] == 1 and cell["column"] == 0
        ][0]
        self.assertEqual(2, merged["column_span"])
        self.assertEqual(["费用制度"], parsed.blocks[1].heading_path)

    def test_long_tables_repeat_header_in_each_segment(self):
        def build(document):
            table = document.add_table(rows=70, cols=2)
            table.cell(0, 0).text = "项目"
            table.cell(0, 1).text = "说明"
            for row in range(1, 70):
                table.cell(row, 0).text = f"项目{row}"
                table.cell(row, 1).text = "说明" * 30

        parsed = parse_docx(self._bytes(build))
        tables = [block for block in parsed.blocks if block.block_type == "table"]

        self.assertGreater(len(tables), 1)
        self.assertTrue(all(block.text.startswith("| 项目 | 说明 |") for block in tables))
        self.assertEqual(
            list(range(len(tables))),
            [block.metadata["table_segment"] for block in tables],
        )
        chunks = chunk_document(parsed, max_tokens=500, overlap_tokens=80)
        table_chunks = [chunk for chunk in chunks if chunk.block_type == "table"]
        self.assertEqual(len(tables), len(table_chunks))
        self.assertTrue(all(chunk.content.startswith("| 项目 | 说明 |") for chunk in table_chunks))

"""真实 PDF 解析端到端测试(需 PyMuPDF)。

用 fitz 即时生成一个含「标题/正文/表格/低文本页」的 PDF,跑真实 parse_pdf 的
balanced / high_accuracy 路径(dict 版面推断、find_tables 表格抽取、低文本页标记),
并以 Dev vision/OCR provider 验证 enrich 阶段对低文本页的 OCR 回退装配。

无 PyMuPDF 时整体 skip(纯函数覆盖见 test_parsing_upgrade)。
"""
import unittest

try:
    import fitz  # PyMuPDF
    _HAS_FITZ = True
except ImportError:  # pragma: no cover - 无 PyMuPDF 时整体 skip
    fitz = None
    _HAS_FITZ = False

from app.ingestion.enrich import enrich_assets
from app.ingestion.parsers.pdf import parse_pdf
from app.services.settings_service import default_settings

HEADING = "差旅报销制度"
BODY1 = "报销周期为七个工作日，需在月底前提交发票。"


def _build_pdf() -> bytes:
    doc = fitz.open()
    # 页1:大字号标题(24pt)+ 正文(11pt)→ 触发字号标题层级推断。
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((72, 80), HEADING, fontsize=24, fontname="china-s")
    p1.insert_text((72, 130), BODY1, fontsize=11, fontname="china-s")
    p1.insert_text((72, 160), "超标费用需要部门经理审批后方可报销。", fontsize=11, fontname="china-s")
    # 页2:画网格表格 + 单元格文字 → 触发 find_tables。
    p2 = doc.new_page(width=595, height=842)
    x0, y0, cw, ch = 72, 100, 120, 30
    rows = [["项目", "金额"], ["交通费", "100"], ["住宿费", "800"]]
    for r in range(len(rows) + 1):
        p2.draw_line((x0, y0 + r * ch), (x0 + 2 * cw, y0 + r * ch))
    for c in range(3):
        p2.draw_line((x0 + c * cw, y0), (x0 + c * cw, y0 + len(rows) * ch))
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            p2.insert_text((x0 + c * cw + 6, y0 + r * ch + 20), cell, fontsize=11, fontname="china-s")
    # 页3:近乎空白(<16 字符)→ high_accuracy 标记低文本页。
    p3 = doc.new_page(width=595, height=842)
    p3.insert_text((72, 80), "X", fontsize=11, fontname="china-s")
    data = doc.tobytes()
    doc.close()
    return data


@unittest.skipUnless(_HAS_FITZ, "PyMuPDF not installed")
class RealPdfParsingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.data = _build_pdf()

    def test_balanced_extracts_heading_body_and_markdown_table(self) -> None:
        parsed = parse_pdf(self.data, profile="balanced")
        self.assertEqual(3, parsed.page_count)

        texts = [b.text for b in parsed.blocks]
        self.assertTrue(any(BODY1 in t for t in texts), "正文未提取到")
        # 标题层级:大字号标题进入 heading_path。
        self.assertTrue(
            any(HEADING in (b.heading_path or []) for b in parsed.blocks),
            "标题层级未填充 heading_path",
        )
        # find_tables:表格抽为 markdown 块。
        tables = [b for b in parsed.blocks if b.block_type == "table"]
        self.assertTrue(tables, "未抽取到表格块")
        md = tables[0].text
        self.assertTrue(md.startswith("|"))
        self.assertIn("项目", md)
        self.assertIn("交通费", md)

    def test_high_accuracy_flags_low_text_pages(self) -> None:
        parsed = parse_pdf(self.data, profile="high_accuracy")
        low = parsed.metadata.get("low_text_pages") or []
        # 近乎空白的第 3 页必被标记;纯表格的第 2 页(正文 0 字)通常也被标记。
        self.assertIn(3, low)
        self.assertTrue(parsed.warnings)
        self.assertIn("low-text", parsed.warnings[0])


@unittest.skipUnless(_HAS_FITZ, "PyMuPDF not installed")
class RealPdfOcrEnrichmentTest(unittest.IsolatedAsyncioTestCase):
    async def test_low_text_pages_get_dev_ocr_blocks(self) -> None:
        data = _build_pdf()
        parsed = parse_pdf(data, profile="high_accuracy")
        runtime = {
            **default_settings(),
            "enable_vision_fallback": True,
            "vision_provider": "dev",
            "ocr_provider": "dev",
            "max_vision_calls_per_document": 4,
        }
        await enrich_assets(
            parsed, data=data, filename="report.pdf", mime_type="application/pdf", runtime_settings=runtime
        )
        ocr_blocks = [b for b in parsed.blocks if b.parser_name == "ocr"]
        self.assertTrue(ocr_blocks, "低文本页未追加 OCR 块")
        self.assertTrue(any(b.text.strip() for b in ocr_blocks))

    async def test_middle_page_ocr_recovery_keeps_page_order_monotonic(self) -> None:
        """低文本页在中间时,OCR 恢复块必须插回原页位置,否则质量门硬失败。"""
        doc = fitz.open()
        p1 = doc.new_page(width=595, height=842)
        p1.insert_text((72, 80), HEADING, fontsize=24, fontname="china-s")
        p1.insert_text((72, 130), BODY1, fontsize=11, fontname="china-s")
        p2 = doc.new_page(width=595, height=842)
        p2.insert_text((72, 80), "X", fontsize=11, fontname="china-s")
        p3 = doc.new_page(width=595, height=842)
        p3.insert_text((72, 80), "附则：本制度自发布之日起施行，由行政部负责解释。", fontsize=11, fontname="china-s")
        data = doc.tobytes()
        doc.close()

        parsed = parse_pdf(data, profile="high_accuracy")
        self.assertIn(2, parsed.metadata.get("low_text_pages") or [])
        runtime = {
            **default_settings(),
            "enable_vision_fallback": True,
            "vision_provider": "dev",
            "ocr_provider": "dev",
            "max_vision_calls_per_document": 4,
        }
        await enrich_assets(
            parsed, data=data, filename="report.pdf", mime_type="application/pdf", runtime_settings=runtime
        )

        recovered = [b for b in parsed.blocks if b.parser_name == "ocr" and b.page == 2]
        self.assertTrue(recovered, "第 2 页未被 OCR 恢复")
        positive_pages = [int(b.page) for b in parsed.blocks if int(b.page or 0) > 0]
        self.assertEqual(sorted(positive_pages), positive_pages, "恢复后页序必须单调不减")

        from app.ingestion.quality import evaluate_parsed_document

        quality = evaluate_parsed_document(parsed, expected_pages=parsed.page_count)
        self.assertNotIn("page_order_not_monotonic", quality.hard_failures)


if __name__ == "__main__":
    unittest.main()

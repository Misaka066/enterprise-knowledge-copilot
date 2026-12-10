"""I-02: structural integrity findings are locatable, never a bare score.

Synthetic documents with a known-correct source are compared against parses
that lost or misaligned content: ragged table rows, a dropped numbered item,
a negation cut off at a block boundary, a two-column page whose reading order
left brackets open, an empty page. Each finding names the page, block, heading
and character span so a proofreader can jump to it.
"""
import unittest

from app.ingestion.base import Block, ParsedDocument
from app.ingestion.quality import evaluate_parsed_document
from app.ingestion.structure import (
    EMPTY_PAGE,
    EVIDENCE_HINT,
    EVIDENCE_LOSS,
    HEADING_DEPTH_JUMP,
    LIST_NUMBERING_GAP,
    SENTENCE_CUT_OFF,
    STRUCTURE_POLICY_VERSION,
    TABLE_EMPTY_HEADER,
    TABLE_RAGGED_ROWS,
    TABLE_ROW_COUNT_MISMATCH,
    UNBALANCED_BRACKETS,
    block_spans,
    check_structure,
)


def _codes(report):
    return [finding.code for finding in report.findings]


class TableStructureTest(unittest.TestCase):
    def test_well_formed_table_has_no_findings(self):
        parsed = ParsedDocument(
            blocks=[
                Block(
                    text="| 项目 | 金额 | 单位 |\n| --- | --- | --- |\n| 差旅 | 300 | 元/天 |\n| 住宿 | 500 | 元/晚 |",
                    block_type="table",
                    page=2,
                    heading_path=["报销标准"],
                )
            ]
        )
        self.assertEqual([], _codes(check_structure(parsed)))

    def test_ragged_rows_are_reported_with_row_numbers_and_location(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="第三章 报销标准", page=2, heading_path=["报销标准"]),
                Block(
                    text="| 项目 | 金额 | 单位 |\n| --- | --- | --- |\n| 差旅 | 300 |\n| 住宿 | 500 | 元/晚 | 备注 |",
                    block_type="table",
                    page=2,
                    heading_path=["报销标准"],
                    source_ref="pdf:page:2:table:0",
                ),
            ]
        )

        report = check_structure(parsed)

        self.assertEqual([TABLE_RAGGED_ROWS], _codes(report))
        finding = report.findings[0]
        self.assertEqual(2, finding.page)
        self.assertEqual(1, finding.block_index)
        self.assertEqual("报销标准", finding.heading_path)
        self.assertEqual("pdf:page:2:table:0", finding.source_ref)
        self.assertEqual(3, finding.detail["header_columns"])
        self.assertEqual(
            [{"row": 1, "cells": 2}, {"row": 2, "cells": 4}], finding.detail["rows"]
        )
        # The span points at the table inside the normalized full text.
        start, end = block_spans(parsed)[1]
        self.assertEqual((start, end), (finding.char_start, finding.char_end))
        self.assertTrue(start > 0 and end > start)

    def test_empty_header_and_missing_declared_rows(self):
        parsed = ParsedDocument(
            blocks=[
                Block(
                    text="|  |  |\n| 差旅 | 300 |",
                    block_type="table",
                    metadata={
                        "row_count": 4,
                        "cells": [
                            {"row": 0, "column": 0, "text": ""},
                            {"row": 1, "column": 0, "text": "差旅"},
                            {"row": 2, "column": 0, "text": "住宿"},
                            {"row": 3, "column": 0, "text": "餐饮"},
                        ],
                    },
                )
            ]
        )

        codes = _codes(check_structure(parsed))

        self.assertIn(TABLE_EMPTY_HEADER, codes)
        self.assertIn(TABLE_ROW_COUNT_MISMATCH, codes)

    def test_docx_cell_metadata_beats_pipe_splitting(self):
        # A cell containing "|" would look ragged in the markdown text; the
        # parser's cell metadata gives the true shape.
        cells = [
            {"row": 0, "column": 0, "text": "项目", "column_span": 1},
            {"row": 0, "column": 1, "text": "说明", "column_span": 1},
            {"row": 1, "column": 0, "text": "A|B 通道", "column_span": 1},
            {"row": 1, "column": 1, "text": "合并", "column_span": 1},
            {"row": 2, "column": 0, "text": "合计", "column_span": 2},
        ]
        parsed = ParsedDocument(
            blocks=[
                Block(
                    text="| 项目 | 说明 |\n| A|B 通道 | 合并 |\n| 合计 |",
                    block_type="table",
                    metadata={"row_count": 3, "cells": cells},
                )
            ]
        )
        self.assertEqual([], _codes(check_structure(parsed)))

    def test_authored_markdown_short_rows_are_legal_and_long_rows_only_a_hint(self):
        # GFM fills missing trailing cells with empty ones: nothing was lost.
        parsed = ParsedDocument(
            blocks=[
                Block(
                    text="| 项目 | 金额 | 单位 |\n| --- | --- | --- |\n| 差旅 | 300 |\n| 住宿 | 500 | 元/晚 |",
                    block_type="table",
                )
            ],
            parser_name="native_markdown",
        )
        self.assertEqual([], _codes(check_structure(parsed)))
        # Extra cells are dropped by renderers: worth a look, not lost content.
        parsed.blocks[0].text = "| 项目 | 金额 |\n| --- | --- |\n| 差旅 | 300 | 元/天 |"
        report = check_structure(parsed)
        self.assertEqual([TABLE_RAGGED_ROWS], _codes(report))
        self.assertEqual(EVIDENCE_HINT, report.findings[0].evidence)
        self.assertEqual((), report.loss_codes)
        quality = evaluate_parsed_document(parsed)
        self.assertEqual("passed", quality.status)
        self.assertNotIn(TABLE_RAGGED_ROWS, quality.warnings)

    def test_pdf_row_widths_reveal_ragged_rows_hidden_by_padding(self):
        # The PDF parser pads rows before rendering markdown; the shape the
        # extractor returned travels in block metadata.
        parsed = ParsedDocument(
            blocks=[
                Block(
                    text="| 项目 | 金额 | 单位 |\n| --- | --- | --- |\n| 差旅 | 300 |  |\n| 住宿 | 500 | 元/晚 |",
                    block_type="table",
                    page=1,
                    metadata={"row_widths": [3, 2, 3]},
                )
            ],
            parser_name="native_pdf",
        )
        report = check_structure(parsed)
        self.assertEqual([TABLE_RAGGED_ROWS], _codes(report))
        self.assertEqual(EVIDENCE_LOSS, report.findings[0].evidence)
        self.assertEqual([{"row": 1, "cells": 2}], report.findings[0].detail["rows"])
        self.assertEqual("degraded", evaluate_parsed_document(parsed, expected_pages=1).status)

    def test_mineru_html_table_rows_are_checked_with_colspan(self):
        html = (
            "<table><tr><td>项目</td><td>金额</td><td>单位</td></tr>"
            "<tr><td colspan=\"2\">合计</td><td>元</td></tr>"
            "<tr><td>差旅</td><td>300</td></tr></table>"
        )
        parsed = ParsedDocument(
            blocks=[Block(text=html, block_type="table", page=1)],
            parser_name="mineru_pipeline",
        )
        report = check_structure(parsed)
        self.assertEqual([TABLE_RAGGED_ROWS], _codes(report))
        self.assertEqual([{"row": 2, "cells": 2}], report.findings[0].detail["rows"])
        self.assertEqual(EVIDENCE_LOSS, report.findings[0].evidence)

    def test_escaped_pipes_in_markdown_cells_are_not_columns(self):
        parsed = ParsedDocument(
            blocks=[
                Block(
                    text="| 项目 | 说明 |\n| --- | --- |\n| A\\|B | 通道 |",
                    block_type="table",
                )
            ]
        )
        self.assertEqual([], _codes(check_structure(parsed)))

    def test_findings_never_carry_source_text(self):
        secret = "员工张三身份证 110101199001011234"
        parsed = ParsedDocument(
            blocks=[
                Block(
                    text=f"| 姓名 | 证件 |\n| --- | --- |\n| {secret} |",
                    block_type="table",
                    page=1,
                )
            ]
        )

        metadata = check_structure(parsed).as_metadata()

        self.assertEqual(STRUCTURE_POLICY_VERSION, metadata["policy_version"])
        self.assertEqual({TABLE_RAGGED_ROWS: 1}, metadata["counts"])
        self.assertEqual(EVIDENCE_LOSS, metadata["findings"][0]["evidence"])
        self.assertNotIn("张三", str(metadata))
        self.assertNotIn("110101", str(metadata))


class ProseStructureTest(unittest.TestCase):
    def test_dropped_numbered_item_is_a_gap_under_the_same_heading(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="1. 提交申请并附发票。", page=3, heading_path=["流程"]),
                Block(text="2. 部门负责人审批。", page=3, heading_path=["流程"]),
                Block(text="4. 财务复核后付款。", page=4, heading_path=["流程"]),
                # A different heading restarts numbering without a false gap.
                Block(text="1. 例外情形。", page=4, heading_path=["例外"]),
                Block(text="3. 其他例外。", page=4, heading_path=["例外"]),
            ]
        )

        report = check_structure(parsed)

        gaps = [finding for finding in report.findings if finding.code == LIST_NUMBERING_GAP]
        self.assertEqual(2, len(gaps))
        self.assertEqual((4, 2, "流程"), (gaps[0].page, gaps[0].block_index, gaps[0].heading_path))
        self.assertEqual({"style": "arabic", "expected": 3, "found": 4}, gaps[0].detail)
        self.assertEqual(4, gaps[1].block_index)

    def test_whole_list_in_one_block_advances_the_sequence(self):
        # A parser may keep a whole list in a single block; the next block
        # continues from the block's last item, not its first.
        parsed = ParsedDocument(
            blocks=[
                Block(text="1. 提交申请\n2. 部门审批\n3. 财务复核", heading_path=["流程"]),
                Block(text="4. 总经理审批", heading_path=["流程"]),
            ]
        )
        self.assertEqual([], _codes(check_structure(parsed)))
        parsed.blocks[1].text = "5. 总经理审批"
        gaps = [f for f in check_structure(parsed).findings if f.code == LIST_NUMBERING_GAP]
        self.assertEqual([{"style": "arabic", "expected": 4, "found": 5}], [f.detail for f in gaps])

    def test_clause_cross_references_are_not_headings(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="第一条 总则。", heading_path=["制度"]),
                Block(text="第二条 适用范围。", heading_path=["制度"]),
                Block(text="第十条规定的情形不适用本条。", heading_path=["制度"]),
                Block(text="第三条 其他。", heading_path=["制度"]),
            ]
        )
        self.assertEqual([], _codes(check_structure(parsed)))
        parsed.blocks[3].text = "第五条 其他。"
        gaps = [f for f in check_structure(parsed).findings if f.code == LIST_NUMBERING_GAP]
        self.assertEqual([{"style": "cn_article", "expected": 3, "found": 5}], [f.detail for f in gaps])

    def test_chapters_sections_and_articles_are_independent_sequences(self):
        # A regulation on the flat PDF route (no heading path): 第二章 follows
        # 第三条 and 第一节 restarts in every chapter; none of that is a gap.
        parsed = ParsedDocument(
            blocks=[
                Block(text="第一章 总则", page=1),
                Block(text="第一节 目的", page=1),
                Block(text="第一条 为规范差旅管理，制定本办法。", page=1),
                Block(text="第二条 本办法适用于全体员工。", page=1),
                Block(text="第三条 差旅费包括交通费与住宿费。", page=1),
                Block(text="第二章 报销", page=2),
                Block(text="第一节 标准", page=2),
                Block(text="第四条 交通费按实际发生额报销。", page=2),
                Block(text="第二节 流程", page=2),
                Block(text="第五条 报销单须附原始发票。", page=2),
                Block(text="第三章 附则", page=3),
                Block(text="第六条 本办法自发布之日起施行。", page=3),
            ],
            parser_name="native_pdf",
        )
        self.assertEqual([], _codes(check_structure(parsed)))
        parsed.blocks[11].text = "第八条 本办法自发布之日起施行。"
        gaps = [f for f in check_structure(parsed).findings if f.code == LIST_NUMBERING_GAP]
        self.assertEqual([{"style": "cn_article", "expected": 6, "found": 8}], [f.detail for f in gaps])

    def test_dot_and_parenthesis_arabic_lists_are_independent_sequences(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="1. 提交申请", page=1),
                Block(text="2. 部门审批", page=1),
                Block(text="3. 财务复核", page=1),
                Block(text="1) 核对发票", page=1),
                Block(text="2) 核对金额", page=1),
                Block(text="4. 打款", page=1),
            ],
            parser_name="native_pdf",
        )
        self.assertEqual([], _codes(check_structure(parsed)))
        parsed.blocks[4].text = "3) 核对金额"
        gaps = [f for f in check_structure(parsed).findings if f.code == LIST_NUMBERING_GAP]
        self.assertEqual([{"style": "arabic_paren", "expected": 2, "found": 3}], [f.detail for f in gaps])

    def test_decimals_and_hierarchical_numbers_are_not_list_items(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="3.5 万元以上的采购需要招标。", heading_path=["采购"]),
                Block(text="10.5 万元以上的采购需要集中招标。", heading_path=["采购"]),
                Block(text="5.1 采购流程", heading_path=["采购"]),
                Block(text="5.3 验收流程", heading_path=["采购"]),
            ]
        )
        self.assertEqual([], _codes(check_structure(parsed)))

    def test_chinese_numbering_styles_are_tracked_separately(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="一、总则", heading_path=["制度"]),
                Block(text="（一）适用范围", heading_path=["制度"]),
                Block(text="（三）职责分工", heading_path=["制度"]),
                Block(text="二、细则", heading_path=["制度"]),
            ]
        )

        report = check_structure(parsed)

        self.assertEqual([LIST_NUMBERING_GAP], _codes(report))
        self.assertEqual({"style": "cn_paren", "expected": 2, "found": 3}, report.findings[0].detail)

    def test_negation_cut_at_block_boundary_is_flagged_with_next_location(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="未经审批的差旅费用一律不", page=1, heading_path=["差旅"]),
                Block(text="第三章 住宿", page=2, heading_path=["住宿"]),
                Block(text="住宿费按实际发生额报销。", page=2, heading_path=["住宿"]),
            ]
        )

        report = check_structure(parsed)

        cut = [finding for finding in report.findings if finding.code == SENTENCE_CUT_OFF]
        self.assertEqual(1, len(cut))
        self.assertEqual("不", cut[0].detail["ending"])
        self.assertEqual(2, cut[0].detail["next_page"])
        self.assertTrue(cut[0].detail["next_heading_differs"])
        self.assertEqual(0, cut[0].block_index)

    def test_complete_sentences_and_headings_are_not_cut_off(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="关于加强差旅管理的通知", page=1),
                Block(text="费用超过标准的部分不予报销。", page=1),
                Block(text="附件：报销单模板（2024 版）", page=1),
                # Form-style answers end in a particle without being cut.
                Block(text="本申请是否需要总经理审批：是", page=1),
                Block(text="加班是否需要提前报备：不", page=1),
            ]
        )
        self.assertNotIn(SENTENCE_CUT_OFF, _codes(check_structure(parsed)))

    def test_list_markers_do_not_count_as_unopened_brackets(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="1）提交申请。\n2）主管审批。\n3）财务付款。", heading_path=["流程"]),
                Block(text="b) 备用流程说明。", heading_path=["流程"]),
            ]
        )
        self.assertNotIn(UNBALANCED_BRACKETS, _codes(check_structure(parsed)))

    def test_two_column_misorder_leaves_brackets_open(self):
        # Column interleaving split "（含税）" across blocks: the opener sits in
        # one block and the closer in another.
        parsed = ParsedDocument(
            blocks=[
                Block(text="单价 300 元（含", page=5, heading_path=["价格"]),
                Block(text="税），按月结算。", page=5, heading_path=["价格"]),
            ]
        )

        report = check_structure(parsed)

        brackets = [finding for finding in report.findings if finding.code == UNBALANCED_BRACKETS]
        self.assertEqual([0, 1], [finding.block_index for finding in brackets])
        self.assertEqual({"unclosed": 1}, brackets[0].detail)
        self.assertEqual({"unopened": 1}, brackets[1].detail)

    def test_code_fences_are_exempt_from_bracket_checks(self):
        parsed = ParsedDocument(
            blocks=[Block(text="```python\nvalues = {\n```", heading_path=["示例"])]
        )
        self.assertEqual([], _codes(check_structure(parsed)))

    def test_heading_depth_jump_and_empty_page(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="总则内容。", page=1, heading_path=["总则"]),
                Block(text="细则内容。", page=3, heading_path=["总则", "细则", "第三级"]),
            ],
            page_count=3,
        )

        report = check_structure(parsed, expected_pages=3)

        self.assertEqual([HEADING_DEPTH_JUMP, EMPTY_PAGE], _codes(report))
        self.assertEqual({"from_depth": 1, "to_depth": 3}, report.findings[0].detail)
        empty = report.findings[1]
        self.assertEqual((2, -1, -1), (empty.page, empty.block_index, empty.char_start))


class QualityGateIntegrationTest(unittest.TestCase):
    def test_structure_findings_are_part_of_the_quality_report(self):
        parsed = ParsedDocument(
            blocks=[
                Block(text="| 项目 | 金额 |\n| --- | --- |\n| 差旅 |", block_type="table", page=1),
                Block(text="1. 第一步。", page=1, heading_path=["流程"]),
                Block(text="3. 第三步。", page=1, heading_path=["流程"]),
            ],
            page_count=1,
            parser_name="native_pdf",
        )

        quality = evaluate_parsed_document(parsed, expected_pages=1)

        # Evidence of lost content demotes the version to an owner decision
        # without pretending it is a hard parse failure.
        self.assertEqual("degraded", quality.status)
        self.assertIn(TABLE_RAGGED_ROWS, quality.warnings)
        self.assertIn(LIST_NUMBERING_GAP, quality.warnings)
        self.assertEqual(2.0, quality.metrics["structure_findings"])
        self.assertEqual({TABLE_RAGGED_ROWS: 1, LIST_NUMBERING_GAP: 1}, quality.structure.counts())

    def test_heuristic_only_findings_do_not_change_status(self):
        parsed = ParsedDocument(
            blocks=[Block(text="费用超过标准的部分（含税", page=1, confidence=1.0)],
            page_count=1,
            parser_name="native_pdf",
        )

        quality = evaluate_parsed_document(parsed, expected_pages=1)

        self.assertEqual("passed", quality.status)
        self.assertEqual([UNBALANCED_BRACKETS], list(quality.structure.codes))
        self.assertEqual(1.0, quality.metrics["structure_findings"])


if __name__ == "__main__":
    unittest.main()

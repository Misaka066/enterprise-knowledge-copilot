"""DOCX parsing keeps Word auto-numbering, manual headings and inline screenshots usable (Q-03, Q-04)."""

import io
import unittest

import docx
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from PIL import Image

from app.ingestion.chunker import chunk_document
from app.ingestion.contextualizer import build_contextualized_content, document_excerpt
from app.ingestion.parsers.docx import parse_docx


def _save(document) -> bytes:
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def _png() -> io.BytesIO:
    image = io.BytesIO()
    Image.new("RGB", (10, 10)).save(image, format="PNG")
    image.seek(0)
    return image


def _add_list(document, levels: list[tuple[str, str]], *, abstract_id: int = 90, num_id: int = 90) -> str:
    """Register a custom multi-level list; ``levels`` holds ``(numFmt, lvlText)`` per ilvl."""

    lvl_xml = "".join(
        f'<w:lvl w:ilvl="{ilvl}"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/>'
        f'<w:lvlText w:val="{text}"/></w:lvl>'
        for ilvl, (fmt, text) in enumerate(levels)
    )
    numbering = document.part.numbering_part.element
    abstract = parse_xml(f'<w:abstractNum {nsdecls("w")} w:abstractNumId="{abstract_id}">{lvl_xml}</w:abstractNum>')
    first_num = numbering.find(qn("w:num"))
    if first_num is not None:
        first_num.addprevious(abstract)
    else:
        numbering.append(abstract)
    numbering.append(
        parse_xml(f'<w:num {nsdecls("w")} w:numId="{num_id}"><w:abstractNumId w:val="{abstract_id}"/></w:num>')
    )
    return str(num_id)


def _numbered(document, text: str, num_id: str, ilvl: int):
    paragraph = document.add_paragraph(text)
    paragraph._p.get_or_add_pPr().append(
        parse_xml(
            f'<w:numPr {nsdecls("w")}><w:ilvl w:val="{ilvl}"/><w:numId w:val="{num_id}"/></w:numPr>'
        )
    )
    return paragraph


def _texts(data: bytes) -> list[tuple[str, list[str]]]:
    return [(block.text, block.heading_path) for block in parse_docx(data).blocks]


class DocxNumberingTest(unittest.TestCase):
    def test_review_repro_keeps_step_numbers_under_the_manual_heading(self) -> None:
        document = docx.Document()
        heading = document.add_paragraph("一、VPN 故障处理")
        heading.runs[0].bold = True
        for step in ["断开并重新连接 VPN", "如仍失败，重启电脑", "完成第 2 步后仍失败则提交工单"]:
            document.add_paragraph(step, style="List Number")

        blocks = parse_docx(_save(document)).blocks

        self.assertEqual(
            [
                ("1. 断开并重新连接 VPN", ["一、VPN 故障处理"]),
                ("2. 如仍失败，重启电脑", ["一、VPN 故障处理"]),
                ("3. 完成第 2 步后仍失败则提交工单", ["一、VPN 故障处理"]),
            ],
            [(block.text, block.heading_path) for block in blocks],
        )
        self.assertEqual(
            {"list_number": "1.", "list_level": 0, "numbering_source": "style"},
            {key: blocks[0].metadata[key] for key in ("list_number", "list_level", "numbering_source")},
        )

    def test_multi_level_numbers_reset_when_the_parent_advances(self) -> None:
        document = docx.Document()
        num_id = _add_list(document, [("decimal", "%1."), ("decimal", "%1.%2")])
        for text, ilvl in [("准备", 0), ("备份", 1), ("停机", 1), ("执行", 0), ("升级", 1)]:
            _numbered(document, text, num_id, ilvl)

        self.assertEqual(
            ["1. 准备", "1.1 备份", "1.2 停机", "2. 执行", "2.1 升级"],
            [text for text, _ in _texts(_save(document))],
        )

    def test_chinese_and_other_formats(self) -> None:
        document = docx.Document()
        chinese = _add_list(document, [("chineseCounting", "%1、"), ("decimalEnclosedCircle", "%2")])
        letters = _add_list(document, [("upperLetter", "%1)"), ("lowerRoman", "%2.")], abstract_id=91, num_id=91)
        for text, ilvl in [("总则", 0), ("适用范围", 1), ("职责", 0)]:
            _numbered(document, text, chinese, ilvl)
        for text, ilvl in [("甲方", 0), ("条款", 1)]:
            _numbered(document, text, letters, ilvl)

        self.assertEqual(
            ["一、总则", "① 适用范围", "二、职责", "A) 甲方", "i. 条款"],
            [text for text, _ in _texts(_save(document))],
        )

    def test_unknown_format_falls_back_to_arabic_and_is_flagged(self) -> None:
        document = docx.Document()
        num_id = _add_list(document, [("koreanCounting", "%1.")])
        _numbered(document, "第一步", num_id, 0)

        block = parse_docx(_save(document)).blocks[0]

        self.assertEqual("1. 第一步", block.text)
        self.assertTrue(block.metadata["numbering_fallback"])

    def test_bullets_render_as_dashes(self) -> None:
        document = docx.Document()
        document.add_paragraph("检查网线", style="List Bullet")

        self.assertEqual([("- 检查网线", [])], _texts(_save(document)))

    def test_document_without_numbering_definitions(self) -> None:
        document = docx.Document()
        numbering_rel = next(
            rel_id for rel_id, rel in document.part.rels.items() if rel.reltype.endswith("/numbering")
        )
        document.part.drop_rel(numbering_rel)
        document.add_paragraph("普通段落。")

        self.assertEqual([("普通段落。", [])], _texts(_save(document)))


class DocxHeadingTest(unittest.TestCase):
    def test_numbering_patterns_build_the_heading_path(self) -> None:
        document = docx.Document()
        for line in ["第一章 总则", "第一节 适用范围", "第三条 报销时限", "员工应在七日内提交。"]:
            document.add_paragraph(line)
        document.add_paragraph("二、差旅")
        document.add_paragraph("（一）交通")
        document.add_paragraph("高铁二等座。")
        document.add_paragraph("3.2 住宿标准")
        document.add_paragraph("一线城市 600 元。")

        self.assertEqual(
            [
                ("员工应在七日内提交。", ["第一章 总则", "第一节 适用范围", "第三条 报销时限"]),
                ("高铁二等座。", ["二、差旅", "（一）交通"]),
                ("一线城市 600 元。", ["二、差旅", "3.2 住宿标准"]),
            ],
            _texts(_save(document)),
        )

    def test_bold_short_line_is_a_weak_heading_below_the_last_real_heading(self) -> None:
        document = docx.Document()
        document.add_heading("VPN 手册", level=1)
        for title, body in [("连接失败", "重启客户端。"), ("证书错误", "联系服务台。")]:
            document.add_paragraph().add_run(title).bold = True
            document.add_paragraph(body)

        self.assertEqual(
            [("重启客户端。", ["VPN 手册", "连接失败"]), ("联系服务台。", ["VPN 手册", "证书错误"])],
            _texts(_save(document)),
        )

    def test_outline_level_marks_a_heading(self) -> None:
        document = docx.Document()
        heading = document.add_paragraph("网络规范")
        heading._p.get_or_add_pPr().append(parse_xml(f'<w:outlineLvl {nsdecls("w")} w:val="0"/>'))
        document.add_paragraph("内网网段 10.0.0.0/8。")

        self.assertEqual([("内网网段 10.0.0.0/8。", ["网络规范"])], _texts(_save(document)))

    def test_body_lines_are_not_mistaken_for_headings(self) -> None:
        document = docx.Document()
        long_bold = document.add_paragraph()
        long_bold.add_run("所有员工在出差前必须通过系统提交申请并等待部门负责人审批后方可预订交通与住宿").bold = True
        short_with_period = document.add_paragraph()
        short_with_period.add_run("注意安全。").bold = True
        lead_in = document.add_paragraph()
        lead_in.add_run("操作如下：").bold = True
        document.add_paragraph("1. 打开客户端")
        document.add_paragraph("1.5 倍系数")

        self.assertEqual(
            [
                "所有员工在出差前必须通过系统提交申请并等待部门负责人审批后方可预订交通与住宿",
                "注意安全。",
                "操作如下：",
                "1. 打开客户端",
                "1.5 倍系数",
            ],
            [text for text, path in _texts(_save(document)) if not path],
        )

    def test_heading_style_documents_keep_their_output(self) -> None:
        document = docx.Document()
        document.add_heading("报销制度", level=1)
        document.add_heading("差旅", level=2)
        document.add_paragraph("住宿按城市分级报销。")
        document.add_heading("办公", level=2)
        document.add_paragraph("办公用品按月申领。")

        self.assertEqual(
            [
                ("住宿按城市分级报销。", ["报销制度", "差旅"]),
                ("办公用品按月申领。", ["报销制度", "办公"]),
            ],
            _texts(_save(document)),
        )

    def test_document_of_only_heading_like_lines_keeps_them_as_text(self) -> None:
        document = docx.Document()
        document.add_paragraph("一、目标")
        document.add_paragraph("二、范围")

        self.assertEqual(["一、目标", "二、范围"], [text for text, _ in _texts(_save(document))])


class DocxInlineImageTest(unittest.TestCase):
    def test_review_repro_becomes_one_text_chunk_with_the_image_attached(self) -> None:
        document = docx.Document()
        document.add_heading("VPN 配置", level=1)
        document.add_paragraph("按下图填写服务器地址。")
        document.add_picture(_png())
        document.add_paragraph("保存后点击连接。")

        chunks = chunk_document(parse_docx(_save(document)))

        self.assertEqual(1, len(chunks))
        self.assertEqual("text", chunks[0].block_type)
        self.assertIn("按下图填写服务器地址。", chunks[0].content)
        self.assertIn("保存后点击连接。", chunks[0].content)
        self.assertNotIn("[DOCX_IMAGE]", chunks[0].content)
        self.assertEqual(1, len(chunks[0].metadata["inline_images"]))
        self.assertTrue(chunks[0].metadata["inline_images"][0]["content_hash"])

    def test_contextualized_text_never_contains_the_placeholder(self) -> None:
        document = docx.Document()
        document.add_picture(_png())
        document.add_paragraph("按下图填写服务器地址。")
        parsed = parse_docx(_save(document))

        chunk = chunk_document(parsed)[0]

        self.assertNotIn("[DOCX_IMAGE]", document_excerpt(parsed))
        self.assertNotIn(
            "[DOCX_IMAGE]",
            build_contextualized_content(filename="vpn.docx", parsed=parsed, draft=chunk),
        )

    def test_placeholder_blocks_are_marked(self) -> None:
        document = docx.Document()
        document.add_paragraph("见截图。")
        document.add_picture(_png())

        image = [block for block in parse_docx(_save(document)).blocks if block.block_type == "image"][0]

        self.assertTrue(image.metadata["placeholder"])

    def test_image_at_document_start_joins_the_following_text(self) -> None:
        document = docx.Document()
        document.add_picture(_png())
        document.add_picture(_png())
        document.add_paragraph("以上为登录界面。")

        chunks = chunk_document(parse_docx(_save(document)))

        self.assertEqual(["以上为登录界面。"], [chunk.content for chunk in chunks])
        self.assertEqual(2, len(chunks[0].metadata["inline_images"]))

    def test_image_does_not_cross_a_heading_boundary(self) -> None:
        document = docx.Document()
        document.add_heading("第一部分", level=1)
        document.add_paragraph("第一部分正文。")
        document.add_heading("第二部分", level=1)
        document.add_picture(_png())
        document.add_paragraph("第二部分正文。")

        chunks = chunk_document(parse_docx(_save(document)))

        self.assertEqual(["第一部分正文。", "第二部分正文。"], [chunk.content for chunk in chunks])
        self.assertNotIn("inline_images", chunks[0].metadata)
        self.assertEqual(1, len(chunks[1].metadata["inline_images"]))

    def test_section_with_only_images_is_dropped_and_warned(self) -> None:
        document = docx.Document()
        document.add_heading("正文", level=1)
        document.add_paragraph("说明。")
        document.add_heading("附图", level=1)
        document.add_picture(_png())

        parsed = parse_docx(_save(document))
        chunks = chunk_document(parsed)

        self.assertEqual(["说明。"], [chunk.content for chunk in chunks])
        self.assertIn("image_placeholders_without_text:1", parsed.warnings)

    def test_screenshot_heavy_document_recommends_vision(self) -> None:
        document = docx.Document()
        for index in range(5):
            document.add_paragraph(f"第 {index + 1} 步。")
            document.add_picture(_png())
        document.add_paragraph("结束。")
        for index in range(20):
            document.add_paragraph(f"补充说明 {index}。")

        self.assertIn("vision_recommended:5", parse_docx(_save(document)).warnings)

    def test_described_images_stay_separate_chunks(self) -> None:
        document = docx.Document()
        document.add_paragraph("按下图操作。")
        document.add_picture(_png())
        document.add_paragraph("完成。")
        parsed = parse_docx(_save(document))
        for block in parsed.blocks:
            if block.block_type == "image":
                block.text = "登录界面截图，含用户名与密码输入框"
                block.metadata = {**block.metadata, "placeholder": False, "enriched": True}

        chunks = chunk_document(parsed)

        self.assertEqual(["text", "image", "text"], [chunk.block_type for chunk in chunks])


if __name__ == "__main__":
    unittest.main()

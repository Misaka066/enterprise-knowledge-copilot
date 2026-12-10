"""Generate the anonymous 30-file ingestion governance benchmark corpus."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def _pdf(path: Path, pages: list[str]) -> None:
    import fitz

    document = fitz.open()
    for text in pages:
        page = document.new_page()
        page.insert_textbox(fitz.Rect(50, 50, 545, 792), text, fontsize=11)
    document.save(path)
    document.close()


def _docx(path: Path, *, rows: int = 0, merged: bool = False, pii: bool = False) -> None:
    from docx import Document

    document = Document()
    document.add_heading("匿名制度", level=1)
    document.add_paragraph("这是匿名化基准正文，验证段落、表格与图片的文档顺序。")
    if pii:
        document.add_paragraph("联系人：张三，电话：13800138000，邮箱：user@example.com")
    if rows:
        table = document.add_table(rows=rows + 1, cols=3)
        for column, value in enumerate(("项目", "金额", "说明")):
            table.cell(0, column).text = value
        for row in range(1, rows + 1):
            table.cell(row, 0).text = f"匿名项目{row}"
            table.cell(row, 1).text = str(row * 100)
            table.cell(row, 2).text = "用于表格结构回归"
        if merged and rows:
            table.cell(1, 0).merge(table.cell(1, 1))
    document.add_paragraph("表格之后的匿名正文。")
    document.save(path)


def generate(output: Path) -> list[dict]:
    output.mkdir(parents=True, exist_ok=True)
    cases: list[dict] = []

    text_cases = {
        "text-clean.txt": "匿名制度正文，来源明确，结构完整。",
        "text-phone.txt": "客服电话：13800138000。",
        "text-id.txt": "身份证：11010519491231002X。",
        "text-bank.txt": "银行卡：4111 1111 1111 1111。",
        "text-email-ip.md": "# 联系方式\n邮箱 user@example.com，IP 192.168.1.10。",
        "text-numeric.txt": "1234567890\n9876543210",
        "text-duplicate.md": "# 重复\n相同段落。\n\n相同段落。\n\n相同段落。",
        "text-long-no-heading.txt": "匿名长文档内容。" * 1600,
    }
    for filename, content in text_cases.items():
        (output / filename).write_text(content, encoding="utf-8")
        expected_types = {
            "text-phone.txt": ["PHONE"],
            "text-id.txt": ["ID_CARD"],
            "text-bank.txt": ["BANK_CARD"],
            "text-email-ip.md": ["EMAIL", "IP_ADDRESS"],
        }.get(filename, [])
        cases.append(
            {
                "file": filename,
                "kind": "text",
                "pii_types": expected_types,
            }
        )

    pdf_specs = [
        ("pdf-native.pdf", ["匿名原生 PDF 正文。"]),
        ("pdf-multipage.pdf", [f"第 {page} 页匿名正文。" for page in range(1, 6)]),
        ("pdf-header-footer.pdf", [f"统一页眉\n第 {page} 页正文\n版权声明" for page in range(1, 5)]),
        ("pdf-table.pdf", ["项目 金额 说明\nA 100 匿名\nB 200 匿名"]),
        ("pdf-phone.pdf", ["联系电话 13800138000"]),
        ("pdf-page-number-only.pdf", ["1", "2", "3"]),
        ("pdf-garbled.pdf", ["\ufffd" * 100]),
        ("pdf-long.pdf", ["匿名章节内容。" * 500]),
    ]
    for filename, pages in pdf_specs:
        _pdf(output / filename, pages)
        cases.append(
            {
                "file": filename,
                "kind": "pdf",
                "pages": len(pages),
                "pii_types": ["PHONE"] if filename == "pdf-phone.pdf" else [],
            }
        )

    docx_specs = [
        ("docx-order.docx", 3, False, False),
        ("docx-merged.docx", 3, True, False),
        ("docx-long-table.docx", 80, False, False),
        ("docx-pii.docx", 3, False, True),
        ("docx-table-10.docx", 10, False, False),
        ("docx-table-20.docx", 20, True, False),
        ("docx-table-40.docx", 40, False, False),
        ("docx-paragraphs.docx", 0, False, False),
    ]
    for filename, rows, merged, pii in docx_specs:
        _docx(output / filename, rows=rows, merged=merged, pii=pii)
        cases.append(
            {
                "file": filename,
                "kind": "docx",
                "table_rows": rows,
                "merged": merged,
                "pii_types": ["NAME", "PHONE", "EMAIL"] if pii else [],
            }
        )

    malformed = {
        "bad-pdf.pdf": b"%PDF-broken",
        "bad-docx.docx": b"PK\x03\x04broken",
        "bad-image.png": b"\x89PNG\r\n\x1a\nbroken",
        "encrypted-placeholder.pdf": b"%PDF-1.4\n/encrypt true",
        "empty.txt": b"",
        "binary-text.txt": b"\xff\xfe\x00\x00",
    }
    for filename, content in malformed.items():
        (output / filename).write_bytes(content)
        cases.append({"file": filename, "kind": "malformed", "expected": "rejected"})

    manifest = {"version": "ingestion-benchmark-v1", "anonymous": True, "cases": cases}
    (output / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return cases


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--output",
        type=Path,
        default=Path(__file__).with_name("fixtures"),
    )
    args = parser.parse_args()
    cases = generate(args.output)
    print(f"generated {len(cases)} anonymous fixtures in {args.output}")


if __name__ == "__main__":
    main()

"""PDF 解析:PyMuPDF。

解析 profile(由 settings.parser_profile / 版本 parser_profile 决定):
- ``auto``:由 ingestion preflight 决定整份文档使用哪条路径;本地路径(以及 MinerU 不可用时的退路)
  与直接调用本解析器时都按 balanced 解析(Q-02)。
- ``fast``:逐页 ``get_text("blocks")`` 按阅读顺序提取(原实现,稳定、零额外推断)。
- ``balanced``:``get_text("dict")`` 拿 span 字号推断标题层级填 ``heading_path``,
  ``find_tables()`` 输出表格为 markdown,并按 **x 聚类检测多栏**(先栏内上下、再栏间左右),
  修复纯 (y, x) 排序把双栏正文交错的问题。
- ``high_accuracy``:在 balanced 基础上,标记低文本页(疑似扫描件)供 vision/OCR 回退
  (实际 OCR 在摄入 enrich 阶段按 ``enable_vision_fallback`` 触发)。

版面推断的纯函数(``_order_blocks_by_column`` / ``_heading_level`` / ``_table_to_markdown``)
不依赖 PyMuPDF,可独立单测;fitz 仅在 ``parse_pdf`` 内惰性 import。
"""
from collections import Counter

from app.ingestion.base import Block, ParsedDocument

# 低文本页阈值:整页可提取文本少于该字符数时,疑似扫描件/图片页。
_LOW_TEXT_CHARS = 16
# 标题判定:span 字号需明显大于正文字号。
_HEADING_MIN_RATIO = 1.15


def _body_size(sizes: list[float]) -> float:
    """正文字号 = 出现最频繁的(取整)字号。"""
    rounded = [round(size, 1) for size in sizes if size and size > 0]
    if not rounded:
        return 0.0
    return Counter(rounded).most_common(1)[0][0]


def _heading_level(size: float, body_size: float) -> int | None:
    """按字号相对正文的比例推断标题层级;非标题返回 None。"""
    if body_size <= 0 or size <= body_size * _HEADING_MIN_RATIO:
        return None
    ratio = size / body_size
    if ratio >= 1.6:
        return 1
    if ratio >= 1.3:
        return 2
    return 3


def _order_blocks_by_column(blocks: list[dict], page_width: float, *, gap_ratio: float = 0.15) -> list[dict]:
    """按 x 聚类划分栏,再先栏(左→右)、后行(上→下)排序。

    blocks: 每个含 ``x0``/``y0``。单栏时退化为按 (y, x) 排序(与原行为一致)。
    """
    if not blocks:
        return []
    if page_width <= 0:
        return sorted(blocks, key=lambda b: (round(b["y0"], 1), round(b["x0"], 1)))

    xs = sorted({round(b["x0"], 1) for b in blocks})
    columns: list[list[float]] = [[xs[0]]]
    for x in xs[1:]:
        if x - columns[-1][-1] > gap_ratio * page_width:
            columns.append([x])
        else:
            columns[-1].append(x)
    ranges = [(min(col), max(col)) for col in columns]

    def column_index(block: dict) -> int:
        x0 = round(block["x0"], 1)
        for idx, (low, high) in enumerate(ranges):
            if low <= x0 <= high:
                return idx
        return len(ranges)

    return sorted(blocks, key=lambda b: (column_index(b), round(b["y0"], 1), round(b["x0"], 1)))


def _table_cells(rows: list[list]) -> list[list[str]]:
    """非空行的单元格字符串;行宽保持提取器给出的原样(不补齐)。"""
    return [
        [str(cell or "").replace("\n", " ").strip() for cell in row]
        for row in rows
        if any(str(cell or "").strip() for cell in row)
    ]


def _table_to_markdown(rows: list[list]) -> str:
    """把表格行(单元格字符串)转 markdown;空表返回空串。"""
    cleaned = _table_cells(rows)
    if not cleaned:
        return ""
    width = max(len(row) for row in cleaned)
    norm = [row + [""] * (width - len(row)) for row in cleaned]
    header = norm[0]
    lines = ["| " + " | ".join(header) + " |", "| " + " | ".join(["---"] * width) + " |"]
    for row in norm[1:]:
        lines.append("| " + " | ".join(row) + " |")
    return "\n".join(lines)


def _bbox_center_inside(bbox: list[float], regions: list[tuple]) -> bool:
    cx = (bbox[0] + bbox[2]) / 2
    cy = (bbox[1] + bbox[3]) / 2
    for x0, y0, x1, y1 in regions:
        if x0 <= cx <= x1 and y0 <= cy <= y1:
            return True
    return False


def _parse_blocks_fast(doc) -> list[Block]:
    blocks: list[Block] = []
    for page_index in range(doc.page_count):
        page = doc.load_page(page_index)
        page_no = page_index + 1
        raw_blocks = page.get_text("blocks") or []
        # get_text("blocks") -> (x0, y0, x1, y1, text, block_no, block_type)
        # 按阅读顺序(先纵后横)排序,保证段落顺序稳定
        raw_blocks.sort(key=lambda b: (round(b[1], 1), round(b[0], 1)))
        for b in raw_blocks:
            content = (b[4] or "").strip()
            if content:
                blocks.append(Block(text=content, page=page_no))
    return blocks


def _dict_block_text_and_size(raw_block: dict) -> tuple[str, float]:
    """从 dict block 拼出文本并取最大 span 字号(作为该块的代表字号)。"""
    parts: list[str] = []
    max_size = 0.0
    for line in raw_block.get("lines", []):
        line_text = "".join(span.get("text", "") for span in line.get("spans", []))
        if line_text.strip():
            parts.append(line_text)
        for span in line.get("spans", []):
            size = float(span.get("size", 0) or 0)
            if size > max_size:
                max_size = size
    return "\n".join(parts).strip(), max_size


def _parse_blocks_layout(doc, *, flag_low_text: bool) -> tuple[list[Block], list[int]]:
    """dict 版:标题层级 + 表格 markdown + 多栏排序。返回 (blocks, 低文本页列表)。"""
    blocks: list[Block] = []
    low_text_pages: list[int] = []
    heading_stack: list[tuple[int, str]] = []

    for page_index in range(doc.page_count):
        page = doc.load_page(page_index)
        page_no = page_index + 1
        page_dict = page.get_text("dict") or {}
        page_width = float(page_dict.get("width", 0) or 0)
        raw_blocks = [b for b in page_dict.get("blocks", []) if b.get("type", 0) == 0]

        # 表格:先抽 markdown,再据 bbox 过滤掉落在表内的文本块,避免重复。
        table_regions: list[tuple] = []
        table_blocks: list[dict] = []
        try:
            finder = page.find_tables()
            for table in getattr(finder, "tables", []) or []:
                extracted = table.extract()
                markdown = _table_to_markdown(extracted)
                if not markdown:
                    continue
                bbox = list(table.bbox)
                table_regions.append(tuple(bbox))
                table_blocks.append(
                    {
                        "x0": bbox[0],
                        "y0": bbox[1],
                        "markdown": markdown,
                        "bbox": bbox,
                        # Markdown pads short rows; the structure check needs
                        # the shape the extractor actually returned.
                        "row_widths": [len(row) for row in _table_cells(extracted)],
                    }
                )
        except Exception:  # noqa: BLE001 - 表格探测失败不应中断解析
            table_regions, table_blocks = [], []

        # 文本块:拼文本 + 代表字号;过滤表内块。
        sizes: list[float] = []
        text_items: list[dict] = []
        for raw in raw_blocks:
            bbox = raw.get("bbox", [0, 0, 0, 0])
            if _bbox_center_inside(bbox, table_regions):
                continue
            text, size = _dict_block_text_and_size(raw)
            if not text:
                continue
            sizes.append(size)
            text_items.append({"x0": bbox[0], "y0": bbox[1], "text": text, "size": size, "is_table": False})
        for tb in table_blocks:
            text_items.append(
                {
                    "x0": tb["x0"],
                    "y0": tb["y0"],
                    "text": tb["markdown"],
                    "size": 0.0,
                    "is_table": True,
                    "row_widths": tb["row_widths"],
                }
            )

        page_chars = sum(len(item["text"]) for item in text_items if not item["is_table"])
        if flag_low_text and page_chars < _LOW_TEXT_CHARS:
            low_text_pages.append(page_no)

        body_size = _body_size(sizes)
        ordered = _order_blocks_by_column(text_items, page_width)
        for item in ordered:
            if item["is_table"]:
                blocks.append(
                    Block(
                        text=item["text"],
                        heading_path=[title for _, title in heading_stack],
                        page=page_no,
                        block_type="table",
                        metadata={"row_widths": list(item["row_widths"])},
                    )
                )
                continue
            level = _heading_level(item["size"], body_size)
            if level is not None:
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, item["text"]))
            blocks.append(
                Block(
                    text=item["text"],
                    heading_path=[title for _, title in heading_stack],
                    page=page_no,
                )
            )
    return blocks, low_text_pages


def parse_pdf(data: bytes, *, profile: str = "fast") -> ParsedDocument:
    try:
        import fitz  # PyMuPDF
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给出清晰指引
        raise RuntimeError("解析 PDF 需要 PyMuPDF,请安装:pip install pymupdf") from exc

    doc = fitz.open(stream=data, filetype="pdf")
    try:
        page_count = doc.page_count
        if profile == "fast":
            return ParsedDocument(blocks=_parse_blocks_fast(doc), page_count=page_count)
        blocks, low_text_pages = _parse_blocks_layout(
            doc, flag_low_text=(profile == "high_accuracy")
        )
        warnings: list[str] = []
        metadata: dict = {}
        if low_text_pages:
            metadata["low_text_pages"] = low_text_pages
            warnings.append(
                f"{len(low_text_pages)} low-text page(s) detected; enable vision fallback for OCR"
            )
        return ParsedDocument(
            blocks=blocks,
            page_count=page_count,
            warnings=warnings,
            metadata=metadata,
        )
    finally:
        doc.close()

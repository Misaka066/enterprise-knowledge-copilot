"""Markdown 解析:按 ATX 标题(#)还原层级,正文按空行分段。

自实现轻量解析,避免额外依赖;代码块(``` 围栏)整体作为一个段落保留,
不在内部按空行拆分。
"""
import re

from app.ingestion.base import Block, ParsedDocument

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_FENCE = re.compile(r"^\s*```")
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")


def parse_markdown(data: bytes) -> ParsedDocument:
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    blocks: list[Block] = []
    heading_stack: list[tuple[int, str]] = []  # (level, title)
    buf: list[str] = []
    in_fence = False

    def current_path() -> list[str]:
        return [title for _, title in heading_stack]

    def flush() -> None:
        nonlocal buf
        para = "\n".join(buf).strip()
        if para:
            block_type = "table" if _looks_like_table(para) else "text"
            blocks.append(
                Block(
                    text=para,
                    heading_path=current_path(),
                    block_type=block_type,
                    parser_name="native_markdown",
                )
            )
        buf = []

    for line in lines:
        if _FENCE.match(line):
            in_fence = not in_fence
            buf.append(line)
            continue
        if in_fence:
            buf.append(line)
            continue

        m = _HEADING.match(line)
        if m:
            flush()
            level = len(m.group(1))
            title = m.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            continue

        image = _IMAGE.search(line)
        if image:
            flush()
            alt = image.group(1).strip()
            target = image.group(2).strip()
            blocks.append(
                Block(
                    text=f"图片引用: {alt or target}",
                    heading_path=current_path(),
                    block_type="image",
                    asset_ref=target,
                    parser_name="native_markdown",
                    source_ref=target,
                    confidence=0.8,
                    metadata={"alt": alt, "path": target},
                )
            )
            continue

        if line.strip() == "":
            flush()
        else:
            buf.append(line)

    flush()
    return ParsedDocument(blocks=blocks, page_count=0, parser_name="native_markdown")


def _looks_like_table(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return len(lines) >= 2 and "|" in lines[0] and re.match(r"^\|?\s*:?-{3,}", lines[1]) is not None

"""纯文本解析:按空行分段。"""
from app.ingestion.base import Block, ParsedDocument


def parse_text(data: bytes) -> ParsedDocument:
    text = data.decode("utf-8", errors="replace")
    blocks: list[Block] = []
    for para in text.split("\n\n"):
        stripped = para.strip()
        if stripped:
            blocks.append(Block(text=stripped))
    if not blocks and text.strip():
        blocks.append(Block(text=text.strip()))
    return ParsedDocument(blocks=blocks, page_count=0)

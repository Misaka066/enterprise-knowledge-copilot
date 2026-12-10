"""按文件类型分发到对应解析器(格式分发层)。"""

from app.ingestion.base import ParsedDocument
from app.ingestion.registry import select_parser


def load_and_parse(
    filename: str,
    mime_type: str,
    data: bytes,
    *,
    parser_profile: str = "fast",
) -> ParsedDocument:
    """根据扩展名 / mime 选择解析器。"""
    adapter = select_parser(filename, mime_type, profile=parser_profile)
    return adapter.parse(data, filename)

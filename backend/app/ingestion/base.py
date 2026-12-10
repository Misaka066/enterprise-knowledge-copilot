"""摄入 pipeline 的中间数据结构。

解析器把不同格式统一成 Block 序列(携带结构元数据),
chunker 再把 Block 序列切成带 metadata 的 ChunkDraft,
pipeline 据此 embed 并写入 chunks 表。
"""
from dataclasses import dataclass, field


@dataclass
class Block:
    """解析后的最小文本单元(段落/标题正文),携带结构定位信息。"""

    text: str
    # 从根到当前的标题链,如 ["第3章 报销制度", "差旅报销", "交通费"]
    heading_path: list[str] = field(default_factory=list)
    # 1-based 页码;无页码概念的格式(md/docx/txt)为 0
    page: int = 0
    block_type: str = "text"
    # Native parsers may omit this; MinerU returns the source quadrilateral
    # as a four-number list. Keep both JSON shapes so layout coordinates are
    # not lossy-converted at the ingestion boundary.
    bbox: dict | list[float] | None = None
    asset_ref: str | None = None
    confidence: float = 1.0
    parser_name: str = "native"
    source_ref: str = ""
    metadata: dict = field(default_factory=dict)


@dataclass
class ParsedDocument:
    """单个文档解析结果。"""

    blocks: list[Block]
    page_count: int = 0
    parser_name: str = "native"
    warnings: list[str] = field(default_factory=list)
    metadata: dict = field(default_factory=dict)


@dataclass
class ChunkDraft:
    """切片草稿。pipeline 据此写入 chunks 表;embedding 在 embed 阶段补齐。"""

    seq: int
    content: str
    heading_path: str  # 用 " > " 连接的可读路径
    page_from: int
    page_to: int
    char_start: int  # 在文档规范化全文中的起始偏移
    char_end: int
    token_count: int
    block_type: str = "text"
    bbox: dict | list[float] | None = None
    asset_ref: str | None = None
    source_ref: str = ""
    parser_name: str = "native"
    parse_confidence: float = 1.0
    metadata: dict = field(default_factory=dict)


class PermanentIngestionError(RuntimeError):
    """A version that will fail the same way on every retry.

    The worker records it on the job without retrying; the message is shown
    to the knowledge base owner as is.
    """

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")

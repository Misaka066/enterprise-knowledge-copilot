from app.ingestion.base import Block, ParsedDocument


def parse_image(data: bytes, *, filename: str) -> ParsedDocument:
    text = f"图片文件 {filename}。该文件已作为图片资产保存,等待 OCR 或视觉模型提取细节。"
    block = Block(
        text=text,
        block_type="image",
        asset_ref=filename,
        parser_name="native_image",
        source_ref=filename,
        confidence=0.6,
        metadata={"filename": filename, "size_bytes": len(data)},
    )
    return ParsedDocument(
        blocks=[block],
        page_count=1,
        parser_name="native_image",
        warnings=["image asset indexed with placeholder OCR/caption text"],
    )

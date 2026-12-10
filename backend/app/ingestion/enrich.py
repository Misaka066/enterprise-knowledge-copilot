"""摄入侧多模态增强:图片块 / PDF 低文本页 → 视觉描述 + OCR 文本。

解析器只产出占位/疑似扫描标记;真正的 vision/OCR 调用集中在此异步步骤完成,因此解析层
保持同步、零网络。受 ``enable_vision_fallback`` 控制(该开关由此真正生效),并以
``max_vision_calls_per_document`` 限制单文档模型调用次数(成本护栏)。任何失败都跳过、
不中断摄入。
"""
import io
import logging
from typing import Any

from app.config import settings
from app.ingestion.base import Block, ParsedDocument
from app.providers.gateway import get_ocr_provider, get_vision_provider

logger = logging.getLogger(__name__)


def _flag(runtime_settings: dict[str, Any], key: str, fallback: bool) -> bool:
    value = runtime_settings.get(key)
    return fallback if value is None else bool(value)


async def enrich_assets(
    parsed: ParsedDocument,
    *,
    data: bytes,
    filename: str,
    mime_type: str,
    runtime_settings: dict[str, Any],
) -> None:
    """就地增强 parsed:为图片块补视觉描述+OCR;PDF 低文本页补 OCR。"""
    if not _flag(runtime_settings, "enable_vision_fallback", settings.enable_vision_fallback):
        return
    budget = int(
        runtime_settings.get("max_vision_calls_per_document", settings.max_vision_calls_per_document)
        or 0
    )
    if budget <= 0:
        return

    try:
        vision = get_vision_provider(runtime_settings, purpose="vision")
        ocr = get_ocr_provider(runtime_settings, purpose="ocr")
    except ValueError as exc:
        logger.warning("vision/OCR provider unavailable, skip enrichment: %s", exc)
        return

    remaining = await _enrich_image_blocks(
        parsed, data=data, filename=filename, vision=vision, ocr=ocr, remaining=budget
    )
    remaining = await _ocr_low_text_pages(
        parsed, data=data, filename=filename, ocr=ocr, remaining=remaining
    )
    if remaining < budget:
        parsed.warnings.append(f"asset enrichment applied ({budget - remaining} model call(s))")


_VISION_IMAGE_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}


def _docx_image(data: bytes, relationship_id: str, cache: dict) -> bytes:
    """Bytes of one inline DOCX image; the package is opened once per document."""

    if "package" not in cache:
        try:
            from docx import Document as DocxDocument

            cache["package"] = DocxDocument(io.BytesIO(data)).part.related_parts
        except Exception as exc:  # noqa: BLE001 - a broken package only skips enrichment
            logger.warning("reopen docx for image enrichment failed: %s", type(exc).__name__)
            cache["package"] = {}
    part = cache["package"].get(relationship_id)
    return bytes(getattr(part, "blob", b"") or b"")


async def _enrich_image_blocks(
    parsed: ParsedDocument, *, data: bytes, filename: str, vision, ocr, remaining: int
) -> int:
    docx_cache: dict = {}
    for block in parsed.blocks:
        if remaining <= 0:
            break
        if block.block_type != "image":
            continue
        metadata = block.metadata or {}
        if block.asset_ref != filename:
            # An inline DOCX screenshot (Q-04): one vision call per image, so
            # the per-document budget covers as many screenshots as possible.
            content_type = str(metadata.get("content_type") or "")
            relationship_id = str(metadata.get("relationship_id") or "")
            if not (
                metadata.get("placeholder")
                and relationship_id
                and content_type in _VISION_IMAGE_TYPES
                and filename.lower().endswith(".docx")
            ):
                continue
            blob = _docx_image(data, relationship_id, docx_cache)
            if not blob:
                continue
            # A neutral name: the provider only needs the image type.
            image_name = f"docx-image-{metadata.get('source_position', 0)}{_VISION_IMAGE_TYPES[content_type]}"
            try:
                caption = await vision.describe_image(blob, filename=image_name)
                remaining -= 1
            except Exception as exc:  # noqa: BLE001 - 单块增强失败不中断摄入
                logger.warning("inline image enrichment failed: %s", type(exc).__name__)
                continue
            if caption.content.strip():
                block.text = f"截图说明: {caption.content.strip()}"
                block.confidence = max(block.confidence, 0.85)
                block.parser_name = f"{block.parser_name}+vision"
                block.metadata = {**metadata, "placeholder": False, "enriched": True}
            continue
        # 本文件即图片:data 就是其字节。
        parts: list[str] = []
        try:
            if remaining > 0:
                caption = await vision.describe_image(data, filename=filename)
                remaining -= 1
                if caption.content.strip():
                    parts.append(caption.content.strip())
            if remaining > 0:
                text = await ocr.extract_text(data, filename=filename)
                remaining -= 1
                if text.content.strip():
                    parts.append(f"图片文字: {text.content.strip()}")
        except Exception as exc:  # noqa: BLE001 - 单块增强失败不中断摄入
            logger.warning("image enrichment failed for %s: %s", filename, exc)
            continue
        if parts:
            block.text = "\n".join(parts)
            block.confidence = max(block.confidence, 0.85)
            block.parser_name = f"{block.parser_name}+vision"
            block.metadata = {**metadata, "enriched": True}
    return remaining


def _insert_block_in_page_order(parsed: ParsedDocument, block: Block) -> None:
    """恢复块必须插回原页位置:质量门要求正页码单调不减,追加到末尾会硬失败。"""
    insert_at = len(parsed.blocks)
    for index, existing in enumerate(parsed.blocks):
        page = int(existing.page or 0)
        if page > 0 and page > block.page:
            insert_at = index
            break
    parsed.blocks.insert(insert_at, block)


async def _ocr_low_text_pages(
    parsed: ParsedDocument, *, data: bytes, filename: str, ocr, remaining: int
) -> int:
    pages = parsed.metadata.get("low_text_pages") or []
    if not pages or remaining <= 0:
        return remaining
    try:
        import fitz  # PyMuPDF
    except ImportError:  # pragma: no cover - 无 PyMuPDF 时静默跳过
        return remaining
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:  # noqa: BLE001
        logger.warning("reopen pdf for OCR failed: %s", exc)
        return remaining
    try:
        for page_no in pages:
            if remaining <= 0:
                break
            try:
                page = doc.load_page(int(page_no) - 1)
                png = page.get_pixmap(dpi=150).tobytes("png")
                result = await ocr.extract_text(png, filename=f"{filename}#page={page_no}")
                remaining -= 1
                if result.content.strip():
                    _insert_block_in_page_order(
                        parsed,
                        Block(
                            text=result.content.strip(),
                            page=int(page_no),
                            parser_name="ocr",
                            confidence=0.7,
                            metadata={"ocr_page": int(page_no)},
                        ),
                    )
            except Exception as exc:  # noqa: BLE001 - 单页 OCR 失败跳过
                logger.warning("page OCR failed (page %s): %s", page_no, exc)
                continue
    finally:
        doc.close()
    return remaining

"""存量回填:仅重算当前版本 chunk 的 fts_vector(jieba 切词),不重 embed。

背景:早期索引用 `to_tsvector('simple', <整句中文>)`,中文不分词导致关键词检索
恒空;后续又引入 `weighted_clean` 分权索引(剥离 320 字共享摘录,按文件名/标题 A、
正文 B、可选别名 C 分权)。本脚本只更新 `fts_vector` 一列,不触碰 content /
contextualized_content / embedding,比全量 reindex 快且省。

运行:
    python -m scripts.resegment_fts                          # 按当前配置回填
    python -m scripts.resegment_fts --mode weighted_clean    # 升级为干净分权 FTS
    python -m scripts.resegment_fts --batch 1000
"""
import argparse
import asyncio

from sqlalchemy import select, update

from app.config import settings
from app.db import SessionLocal, engine
from app.ingestion.redaction import redact_text_value
from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.retrieval.segmentation import (
    FTS_INDEX_MODES,
    build_chunk_tsvector_expr,
    warmup,
)


def _aliases_text(block_metadata: object) -> str:
    if not isinstance(block_metadata, dict):
        return ""
    raw = block_metadata.get("lexical_aliases")
    if not isinstance(raw, list):
        return ""
    return " ".join(str(item).strip() for item in raw if str(item).strip())


async def resegment_all(
    batch_size: int = 500,
    *,
    mode: str | None = None,
) -> int:
    """按 id keyset 分批回填,返回更新的 chunk 数。"""
    resolved_mode = mode or settings.fts_index_mode
    if resolved_mode not in FTS_INDEX_MODES:
        raise ValueError(f"unsupported fts_index_mode: {resolved_mode}")
    warmup()  # 预加载 jieba 词典,避免逐条切词时反复初始化
    updated = 0
    last_id = None

    async with SessionLocal() as db:
        while True:
            stmt = (
                select(
                    Chunk.id,
                    Document.filename,
                    Chunk.heading_path,
                    Chunk.contextualized_content,
                    Chunk.content,
                    Chunk.block_metadata,
                )
                .join(DocumentVersion, DocumentVersion.id == Chunk.document_version_id)
                .join(Document, Document.id == Chunk.document_id)
                .where(DocumentVersion.is_current.is_(True))
                .order_by(Chunk.id)
                .limit(batch_size)
            )
            if last_id is not None:
                stmt = stmt.where(Chunk.id > last_id)

            rows = (await db.execute(stmt)).all()
            if not rows:
                break

            for chunk_id, filename, heading_path, contextualized, content, metadata in rows:
                safe_filename = redact_text_value(filename or "")[0]
                fts_expr = build_chunk_tsvector_expr(
                    filename=safe_filename,
                    heading_path=heading_path or "",
                    content=content or "",
                    aliases=_aliases_text(metadata),
                    contextual_text=contextualized or content or "",
                    mode=resolved_mode,
                )
                await db.execute(
                    update(Chunk)
                    .where(Chunk.id == chunk_id)
                    .values(fts_vector=fts_expr)
                )
                last_id = chunk_id

            await db.commit()
            updated += len(rows)
            print(f"  已回填 {updated} 个 chunk (mode={resolved_mode})...", flush=True)

    return updated


async def main() -> None:
    parser = argparse.ArgumentParser(description="回填当前版本 chunk 的中文分词 FTS 向量")
    parser.add_argument("--batch", type=int, default=500, help="每批处理的 chunk 数")
    parser.add_argument(
        "--mode",
        choices=FTS_INDEX_MODES,
        default=None,
        help="FTS 索引模式(默认沿用配置 FTS_INDEX_MODE)",
    )
    args = parser.parse_args()

    total = await resegment_all(batch_size=args.batch, mode=args.mode)
    print(f"完成:共回填 {total} 个 chunk 的 fts_vector。")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())

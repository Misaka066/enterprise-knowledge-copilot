"""本地快速建库脚本:创建 pgvector 扩展、建表、seed 管理员。

正式启动路径使用 Alembic 迁移;此脚本仅作为本地 create_all 兜底。
运行:python -m scripts.init_db
"""
import asyncio

from sqlalchemy import text

import app.models  # noqa: F401  导入全部模型以填充 metadata
from app.config import settings
from app.db import engine
from app.models.base import Base
from scripts.seed_admin import main as seed_admin


async def main() -> None:
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.run_sync(Base.metadata.create_all)

    await seed_admin()
    print(f"DB ready. embedding_dim={settings.embedding_dim}")


if __name__ == "__main__":
    asyncio.run(main())

"""Batch 三 against a migrated PostgreSQL database (Q-01, Q-02, G-05).

Opt-in like the other PostgreSQL gates: set ``TEST_POSTGRES_DATABASE_URL`` to
a disposable database whose name contains ``test``, upgraded to head. The
ingestion runs for real with the dev embedding provider, so the knowledge
base's allowlist column, the platform default in ``app_settings`` and the
spreadsheet parser all go through the production path.
"""

from __future__ import annotations

import io
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, patch

from openpyxl import Workbook
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.ingestion.pipeline import run_ingestion
from app.models.chunk import Chunk
from app.models.document import Document, DocumentVersion
from app.models.knowledge_base import KnowledgeBase
from app.models.setting import AppSetting
from app.models.user import User
from app.models.workspace import Workspace
from app.services.redaction_policy import redaction_allowlist_for
from app.services.settings_service import default_settings, get_parser_profile

DATABASE_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "")


def _runtime(**overrides):
    return {
        **default_settings(),
        "llm_provider": "dev",
        "llm_model": "dev-llm",
        "embedding_provider": "dev",
        "embedding_model": "dev-embedding",
        "embedding_dim": settings.embedding_dim,
        "rerank_provider": "none",
        "enable_llm_contextualizer": False,
        "enable_vision_fallback": False,
        **overrides,
    }


def _contacts_xlsx() -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "服务台"
    sheet.append(["系统", "联系方式", "地址"])
    sheet.append(["VPN", "itsupport@corp.example.com", "10.20.30.40"])
    sheet.append(["个人", "wang@gmail.com", "8.8.8.8"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


@unittest.skipUnless(DATABASE_URL, "TEST_POSTGRES_DATABASE_URL is not configured")
class PostgresIngestionPolicyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        database_name = DATABASE_URL.rsplit("/", 1)[-1].split("?", 1)[0]
        if "test" not in database_name.casefold():
            self.skipTest("requires a disposable test database")
        self.engine = create_async_engine(DATABASE_URL, pool_size=4, max_overflow=0)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions() as db:
            self.user = User(email=f"b3-{uuid.uuid4()}@example.com", hashed_password="x", role="user")
            db.add(self.user)
            await db.flush()
            self.workspace = Workspace(name=f"B3 {uuid.uuid4()}", owner_id=self.user.id)
            db.add(self.workspace)
            await db.flush()
            self.kb = KnowledgeBase(workspace_id=self.workspace.id, name=f"KB {uuid.uuid4()}", embedding_model="dev")
            db.add(self.kb)
            await db.commit()
            stored = await db.scalar(select(AppSetting).where(AppSetting.key == "global"))
            self.saved_global = dict(stored.value) if stored is not None else None

    async def asyncTearDown(self) -> None:
        async with self.sessions() as db:
            stored = await db.scalar(select(AppSetting).where(AppSetting.key == "global"))
            if self.saved_global is None and stored is not None:
                await db.delete(stored)
            elif stored is not None:
                stored.value = self.saved_global
            await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == self.kb.id))
            await db.execute(delete(Workspace).where(Workspace.id == self.workspace.id))
            await db.execute(delete(User).where(User.id == self.user.id))
            await db.commit()
        await self.engine.dispose()

    async def _set_global(self, db, **values) -> None:
        stored = await db.scalar(select(AppSetting).where(AppSetting.key == "global"))
        if stored is None:
            db.add(AppSetting(key="global", value={**default_settings(), **values}))
        else:
            stored.value = {**stored.value, **values}
        await db.commit()

    async def test_column_defaults_to_empty_and_merges_with_the_platform_default(self) -> None:
        async with self.sessions() as db:
            raw = await db.scalar(
                text("select redaction_allowlist from knowledge_bases where id = :id"), {"id": self.kb.id}
            )
            self.assertEqual({}, raw)
            await self._set_global(db, redaction_allowlist={"ip_cidrs": ["10.0.0.0/8"]})
            kb = await db.get(KnowledgeBase, self.kb.id)
            kb.redaction_allowlist = {"email_domains": ["corp.example.com"]}
            await db.commit()
            allowlist = await redaction_allowlist_for(db, self.kb.id)
        self.assertTrue(allowlist.allows("EMAIL", "a@corp.example.com"))
        self.assertTrue(allowlist.allows("IP_ADDRESS", "10.1.1.1"))
        self.assertFalse(allowlist.allows("EMAIL", "a@gmail.com"))

    async def test_uploads_record_the_admin_parser_profile(self) -> None:
        async with self.sessions() as db:
            await self._set_global(db, parser_profile="balanced")
            self.assertEqual("balanced", await get_parser_profile(db))

    async def _ingest(
        self, data: bytes, *, suffix: str = ".xlsx",
        mime_type: str = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        approve_candidate: bool = False,
    ) -> tuple[DocumentVersion, list[Chunk]]:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"v1{suffix}"
            path.write_bytes(data)
            async with self.sessions() as db:
                document = Document(knowledge_base_id=self.kb.id, filename=f"{uuid.uuid4()}{suffix}",
                                    mime_type=mime_type)
                db.add(document)
                await db.flush()
                version = DocumentVersion(document_id=document.id, version_no=1, file_path=str(path),
                                          file_hash=uuid.uuid4().hex, scan_status="clean", parser_profile="auto")
                db.add(version)
                await db.commit()
                with patch(
                    "app.ingestion.pipeline.get_effective_settings",
                    new=AsyncMock(return_value=_runtime(
                        redaction_allowlist=(await db.scalar(
                            select(AppSetting.value).where(AppSetting.key == "global")
                        ) or {}).get("redaction_allowlist"),
                    )),
                ):
                    await run_ingestion(db, document, version_id=version.id)
                    await db.commit()
                    if approve_candidate:
                        # The owner accepts the redaction review; the worker re-runs the version.
                        self.assertEqual("candidate", version.index_status)
                        version.review_status = "approved"
                        await db.commit()
                        await run_ingestion(db, document, version_id=version.id)
                await db.commit()
            async with self.sessions() as db:
                version = await db.get(DocumentVersion, version.id)
                chunks = list(await db.scalars(
                    select(Chunk).where(Chunk.document_version_id == version.id).order_by(Chunk.seq)
                ))
        return version, chunks

    async def test_spreadsheet_ingestion_keeps_allowlisted_contacts_only(self) -> None:
        async with self.sessions() as db:
            kb = await db.get(KnowledgeBase, self.kb.id)
            kb.redaction_allowlist = {"email_domains": ["corp.example.com"], "ip_cidrs": ["10.0.0.0/8"]}
            await db.commit()
        version, chunks = await self._ingest(_contacts_xlsx())
        content = "\n".join(chunk.content for chunk in chunks)
        self.assertEqual("native_xlsx", version.parser_name)
        self.assertEqual(["table"], sorted({chunk.block_type for chunk in chunks}))
        self.assertTrue(content.startswith("| 系统 | 联系方式 | 地址 |"))
        self.assertIn("itsupport@corp.example.com", content)
        self.assertIn("10.20.30.40", content)
        self.assertNotIn("wang@gmail.com", content)
        self.assertNotIn("8.8.8.8", content)
        redaction = version.parse_metadata["redaction"]
        self.assertEqual({"EMAIL": 1, "IP_ADDRESS": 1}, redaction["allowlisted"])
        self.assertEqual("pii-local-v2", redaction["policy_version"])

    async def test_an_approved_candidate_parsed_with_an_allowlist_is_indexed_not_stale(self) -> None:
        async with self.sessions() as db:
            kb = await db.get(KnowledgeBase, self.kb.id)
            kb.redaction_allowlist = {"email_domains": ["corp.example.com"]}
            await db.commit()
        # A contact name holds the version for redaction review.
        version, chunks = await self._ingest(
            "服务台邮箱 itsupport@corp.example.com，联系人：王建国。".encode("utf-8"),
            suffix=".txt", mime_type="text/plain", approve_candidate=True,
        )
        self.assertEqual("indexed", version.index_status)
        self.assertTrue(chunks)
        self.assertIn("itsupport@corp.example.com", chunks[0].content)
        self.assertIn("[NAME_1]", chunks[0].content)

    async def test_without_allowlist_the_same_sheet_is_fully_redacted(self) -> None:
        _, chunks = await self._ingest(_contacts_xlsx())
        content = "\n".join(chunk.content for chunk in chunks)
        self.assertNotIn("@", content)
        self.assertIn("[EMAIL_1]", content)
        self.assertIn("[IP_ADDRESS_2]", content)


if __name__ == "__main__":
    unittest.main()

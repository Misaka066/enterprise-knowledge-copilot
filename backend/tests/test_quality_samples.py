"""Q-12: online answer-quality sampling."""

from __future__ import annotations

import os
import unittest
import uuid
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models.chunk import Chunk
from app.models.conversation import Citation, Conversation, Message
from app.models.document import Document, DocumentVersion
from app.models.feedback import FeedbackCase
from app.models.knowledge_base import KnowledgeBase
from app.models.quality_sample import QualitySample
from app.models.user import User
from app.models.workspace import Workspace
from app.observability.budget import shanghai_budget_date
from app.services.quality_sample_service import (
    day_bounds,
    delete_expired_quality_samples,
    low_score_reasons,
    sample_answer_quality,
    sample_fraction,
    select_for_sampling,
)

DATABASE_URL = os.getenv("TEST_POSTGRES_DATABASE_URL", "")


class SamplingRulesTest(unittest.TestCase):
    def test_selection_is_stable_bounded_and_rate_limited(self) -> None:
        ids = [uuid.uuid4() for _ in range(2000)]
        chosen = select_for_sampling(ids, rate=0.01, cap=20)
        self.assertEqual(chosen, select_for_sampling(list(reversed(ids)), rate=0.01, cap=20))
        self.assertLessEqual(len(chosen), 20)
        self.assertTrue(all(sample_fraction(item) < 0.01 for item in chosen))
        self.assertEqual(5, len(select_for_sampling(ids, rate=1.0, cap=5)))
        self.assertEqual([], select_for_sampling(ids, rate=0.0, cap=20))
        self.assertEqual(sample_fraction(ids[0]), sample_fraction(str(ids[0])))

    def test_day_bounds_are_shanghai_days_in_naive_utc(self) -> None:
        start, end = day_bounds(date(2026, 9, 23))
        self.assertEqual(datetime(2026, 9, 22, 16, 0), start)
        self.assertEqual(datetime(2026, 9, 23, 16, 0), end)

    def test_low_score_reasons(self) -> None:
        self.assertEqual([], low_score_reasons(
            {"faithfulness": 1.0, "citation_accuracy": 0.5, "answer_relevancy": 1.0}, min_score=0.5))
        self.assertEqual(["faithfulness_low", "citation_support_low", "off_topic"], low_score_reasons(
            {"faithfulness": 0.2, "citation_accuracy": 0.0, "answer_relevancy": 0.0}, min_score=0.5))
        # An answer with no claims has no faithfulness score: that alone is not low.
        self.assertEqual([], low_score_reasons(
            {"faithfulness": None, "citation_accuracy": None, "answer_relevancy": 1.0}, min_score=0.5))

    def test_switched_off_does_nothing(self) -> None:
        import asyncio

        self.assertEqual({"status": "disabled"}, asyncio.run(sample_answer_quality(object())))


JUDGE = {"llm_provider": "openai", "llm_model": "glm-5.2"}
RUNTIME = {"llm_provider": "openai", "llm_model": "deepseek-v4-flash"}


@unittest.skipUnless(DATABASE_URL, "TEST_POSTGRES_DATABASE_URL is not configured")
class PostgresQualitySampleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        database_name = DATABASE_URL.rsplit("/", 1)[-1].split("?", 1)[0]
        if "test" not in database_name.casefold():
            self.skipTest("requires a disposable test database")
        self.engine = create_async_engine(DATABASE_URL, pool_size=4, max_overflow=0)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.day = shanghai_budget_date(datetime.now(timezone.utc))
        async with self.sessions() as db:
            self.user = User(email=f"q12-{uuid.uuid4()}@example.com", hashed_password="x", role="user")
            db.add(self.user)
            await db.flush()
            self.workspace = Workspace(name=f"Q12 {uuid.uuid4()}", owner_id=self.user.id)
            db.add(self.workspace)
            await db.flush()
            self.kb = KnowledgeBase(workspace_id=self.workspace.id, name=f"KB {uuid.uuid4()}", embedding_model="dev")
            db.add(self.kb)
            await db.flush()
            document = Document(knowledge_base_id=self.kb.id, filename="vpn.md", status="indexed")
            db.add(document)
            await db.flush()
            version = DocumentVersion(document_id=document.id, version_no=1, file_path="v1",
                                      index_status="indexed", is_current=True)
            db.add(version)
            await db.flush()
            self.chunk = Chunk(document_id=document.id, document_version_id=version.id,
                               knowledge_base_id=self.kb.id, seq=0, heading_path="VPN",
                               content="VPN 默认使用 TCP 443，备用 UDP 4433。")
            db.add(self.chunk)
            document.current_version_id = version.id
            await db.flush()
            self.good = await self._turn(db, "VPN 用什么端口？", "默认 TCP 443[1]。")
            self.bad = await self._turn(db, "VPN 能用多久？", "VPN 永久有效，无需续期[1]。")
            self.uncited = await self._turn(db, "你好", "你好，有什么可以帮你？", cite=False)
            self.demo = await self._turn(db, "演示问题", "演示回答[1]。", demo=True)
            await db.commit()

    async def _turn(self, db, question, answer, *, cite=True, demo=False):
        conversation = Conversation(workspace_id=self.workspace.id, user_id=self.user.id,
                                    knowledge_base_id=self.kb.id,
                                    demo_session_id=f"demo-{uuid.uuid4()}" if demo else None)
        db.add(conversation)
        await db.flush()
        db.add(Message(conversation_id=conversation.id, role="user", content=question))
        await db.flush()
        message = Message(conversation_id=conversation.id, role="assistant", content=answer,
                          verification_status="verified", question_resolution="original")
        db.add(message)
        await db.flush()
        if cite:
            db.add(Citation(message_id=message.id, chunk_id=self.chunk.id, snippet="VPN"))
        return message.id

    async def asyncTearDown(self) -> None:
        async with self.sessions() as db:
            await db.execute(delete(QualitySample).where(QualitySample.workspace_id == self.workspace.id))
            await db.execute(delete(FeedbackCase).where(FeedbackCase.workspace_id == self.workspace.id))
            await db.execute(delete(Conversation).where(Conversation.workspace_id == self.workspace.id))
            await db.execute(delete(KnowledgeBase).where(KnowledgeBase.id == self.kb.id))
            await db.execute(delete(Workspace).where(Workspace.id == self.workspace.id))
            await db.execute(delete(User).where(User.id == self.user.id))
            await db.commit()
        await self.engine.dispose()

    async def _sample(self, *, judge=JUDGE, runtime=RUNTIME):
        async def faithful(answer, context, judge_settings, *, strict):
            return 0.0 if "永久" in answer else 1.0

        with (
            patch.object(settings, "quality_sampling_enabled", True),
            patch.object(settings, "quality_sample_rate", 1.0),
            patch.object(settings, "quality_sample_daily_cap", 20),
            patch("app.services.quality_sample_service.get_effective_settings", new=AsyncMock(return_value=runtime)),
            patch("app.services.quality_sample_service.independent_judge_runtime", return_value=judge),
            patch("app.services.quality_sample_service.faithfulness", new=faithful),
            patch("app.services.quality_sample_service.citation_support_accuracy", new=AsyncMock(return_value=1.0)),
            patch("app.services.quality_sample_service.answer_relevancy", new=AsyncMock(return_value=1.0)),
        ):
            async with self.sessions() as db:
                return await sample_answer_quality(db, day=self.day)

    async def _samples(self):
        async with self.sessions() as db:
            return {row.message_id: row for row in await db.scalars(
                select(QualitySample).where(QualitySample.workspace_id == self.workspace.id))}

    async def test_scores_cited_answers_and_opens_a_case_on_a_low_score(self) -> None:
        result = await self._sample()
        self.assertEqual("completed", result["status"])
        samples = await self._samples()
        self.assertEqual({self.good, self.bad}, set(samples))  # no uncited, no demo turn
        self.assertFalse(samples[self.good].low_score)
        self.assertIsNone(samples[self.good].feedback_case_id)
        bad = samples[self.bad]
        self.assertEqual(["faithfulness_low"], bad.low_score_reasons)
        self.assertEqual("glm-5.2", bad.judge_model)
        self.assertEqual(64, len(bad.citations[0]["content_sha256"]))
        async with self.sessions() as db:
            case = await db.get(FeedbackCase, bad.feedback_case_id)
        self.assertEqual("quality_sample", case.source_kind)
        self.assertIsNone(case.feedback_id)
        self.assertEqual("low_quality_score", case.reporter_reason)
        self.assertEqual("VPN 能用多久？", case.regression_question)
        self.assertIn("faithfulness=0.00", case.reporter_comment)

    async def test_rerunning_a_day_samples_nothing_twice(self) -> None:
        await self._sample()
        again = await self._sample()
        self.assertEqual(0, again["sampled"])
        self.assertEqual(2, len(await self._samples()))

    async def test_same_family_judge_is_refused(self) -> None:
        result = await self._sample(judge={"llm_provider": "openai", "llm_model": "deepseek-v4-pro"})
        self.assertEqual("judge_not_independent", result["status"])
        self.assertEqual({}, await self._samples())

    async def test_expired_samples_go_unless_their_case_is_active(self) -> None:
        await self._sample()
        later = datetime.now(timezone.utc) + timedelta(days=settings.quality_sample_retention_days + 1)
        async with self.sessions() as db:
            await delete_expired_quality_samples(db, now=later)
        remaining = await self._samples()
        self.assertEqual({self.bad}, set(remaining))  # held by its open case
        async with self.sessions() as db:
            case = await db.get(FeedbackCase, remaining[self.bad].feedback_case_id)
            case.status = "dismissed"
            await db.commit()
        async with self.sessions() as db:
            await delete_expired_quality_samples(
                db, now=later + timedelta(days=settings.quality_sample_retention_days + 1)
            )
        self.assertEqual({}, await self._samples())


if __name__ == "__main__":
    unittest.main()

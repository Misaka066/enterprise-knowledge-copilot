"""Run the actual 0054 migration against session-local, pre-upgrade PostgreSQL tables."""

import json
import os
import runpy
import unittest
from pathlib import Path
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


@unittest.skipUnless(os.getenv("TEST_POSTGRES_DATABASE_URL"), "requires test PostgreSQL")
class CitationMigrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_unambiguous_positions_are_backfilled(self):
        path = Path(__file__).parents[1] / "alembic/versions/20261212_0054_business_integrity.py"
        migration = runpy.run_path(str(path))
        self.assertEqual(migration["down_revision"], "20261120_0053")
        engine = create_async_engine(os.environ["TEST_POSTGRES_DATABASE_URL"])
        self.addAsyncCleanup(engine.dispose)
        async with engine.connect() as db:
            await db.execute(text("SET LOCAL search_path = pg_temp"))
            for table in (
                "messages(id integer PRIMARY KEY, content text)",
                "message_traces(message_id integer UNIQUE, trace jsonb)",
                "citations(id integer PRIMARY KEY, message_id integer, chunk_id uuid)",
                "feedback_cases(id uuid PRIMARY KEY)",
                "ingest_jobs(id uuid PRIMARY KEY)",
            ):
                await db.execute(text(f"CREATE TEMP TABLE {table}"))
            a, b = str(uuid4()), str(uuid4())
            cases = [
                # Citations in storage order, trace, answer, expected positions.
                ([a, b], [b, a], "[2][1]", [2, 1]),
                ([a, b], [a, b], "[1][2]", [1, 2]),
                ([a, b], [a, a], "[1]", [None, None]),
                ([a, a], [a, b], "[1]", [None, None]),
                ([a, b], [b], "[1]", [None, None]),
                ([a, None], [b, a], "[1]", [None, None]),
                ([a], [a], "[1]", [1]),
                ([a], [b], "[1]", [None]),
                ([a], [], "[1]", [None]),
                ([a], False, "[1]", [None]),
                ([a], None, "[1]", [1]),
                ([a], None, "[1][2]", [None]),
            ]
            expected = []
            for msg, (chunks, ids, content, positions) in enumerate(cases):
                await db.execute(
                    text("INSERT INTO messages VALUES (:m, :c)"), {"m": msg, "c": content}
                )
                if ids is not None:
                    trace = json.dumps({"verification": {"cited_chunk_ids": ids}})
                    await db.execute(
                        text("INSERT INTO message_traces VALUES (:m, CAST(:t AS jsonb))"),
                        {"m": msg, "t": trace},
                    )
                for chunk, index in zip(chunks, positions, strict=True):
                    await db.execute(
                        text("INSERT INTO citations VALUES (:id, :m, :chunk)"),
                        {"id": len(expected), "m": msg, "chunk": chunk},
                    )
                    expected.append(index)

            def upgrade(connection):
                with Operations.context(MigrationContext.configure(connection)):
                    migration["upgrade"]()

            await db.run_sync(upgrade)
            actual = await db.scalars(text("SELECT citation_index FROM citations ORDER BY id"))
            self.assertEqual(list(actual), expected)

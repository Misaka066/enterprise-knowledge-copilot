"""Preserve citation order, retry lineage and feedback regression ownership."""

import sqlalchemy as sa
from alembic import op

revision = "20261212_0054"
down_revision = "20261120_0053"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("citations", sa.Column("citation_index", sa.Integer()))
    op.create_unique_constraint(
        "uq_citation_position", "citations", ["message_id", "citation_index"]
    )
    op.add_column("feedback_cases", sa.Column("regression_token", sa.Uuid()))
    op.add_column("ingest_jobs", sa.Column("failure_kind", sa.String()))
    op.add_column(
        "ingest_jobs",
        sa.Column("retry_of_id", sa.Uuid(), sa.ForeignKey("ingest_jobs.id", ondelete="SET NULL")),
    )
    op.create_unique_constraint("uq_ingest_retry_source", "ingest_jobs", ["retry_of_id"])
    # Only restore a complete one-to-one map. The packed context is NOT the final order.
    op.execute(r"""
        WITH trace AS (
          SELECT message_id, trace #> '{verification,cited_chunk_ids}' AS ids FROM message_traces
          WHERE jsonb_typeof(trace #> '{verification,cited_chunk_ids}') = 'array'
        ), positions AS (
          SELECT c.id, c.message_id, p.n, jsonb_array_length(t.ids) AS expected
          FROM trace t CROSS JOIN LATERAL jsonb_array_elements_text(t.ids) WITH ORDINALITY p(chunk, n)
          JOIN citations c ON c.chunk_id::text = p.chunk AND c.message_id = t.message_id
        ), valid AS (
          -- A valid group has each position 1..expected exactly once. Keep its
          -- ordered IDs here to avoid rescanning all positions for every message.
          SELECT message_id, array_agg(id ORDER BY n) AS ids
          FROM positions p GROUP BY message_id
          HAVING count(*) = max(expected) AND count(*) = count(DISTINCT id)
             AND count(*) = count(DISTINCT n)
             AND count(*) = (SELECT count(*) FROM citations c WHERE c.message_id=p.message_id)
        )
        UPDATE citations c SET citation_index = p.n
        FROM valid v CROSS JOIN LATERAL unnest(v.ids) WITH ORDINALITY AS p(id, n)
        WHERE c.id=p.id
    """)
    op.execute(r"""
        UPDATE citations c SET citation_index=1 FROM messages m
        WHERE c.message_id=m.id AND c.citation_index IS NULL
        AND m.content LIKE '%[1]%' AND replace(m.content, '[1]', '') !~ '\[[0-9]+\]'
        AND NOT EXISTS (SELECT 1 FROM citations x WHERE x.message_id=m.id AND x.id<>c.id)
        AND NOT EXISTS (SELECT 1 FROM message_traces t WHERE t.message_id=m.id
                        AND t.trace #> '{verification,cited_chunk_ids}' IS NOT NULL)
    """)


def downgrade():
    op.drop_column("ingest_jobs", "retry_of_id")
    op.drop_column("ingest_jobs", "failure_kind")
    op.drop_column("feedback_cases", "regression_token")
    op.drop_column("citations", "citation_index")

"""workspace-scoped multi-KB conversations and persisted verification

Revision ID: 20260717_0016
Revises: 20260715_0015
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20260717_0016"
down_revision: str | None = "20260715_0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "conversations",
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.alter_column(
        "conversations",
        "knowledge_base_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=True,
    )
    op.create_foreign_key(
        "fk_conversations_workspace_id",
        "conversations",
        "workspaces",
        ["workspace_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_conversations_workspace_id", "conversations", ["workspace_id"])

    op.create_table(
        "conversation_knowledge_bases",
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("knowledge_base_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversations.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["knowledge_base_id"], ["knowledge_bases.id"], ondelete="RESTRICT"
        ),
        sa.PrimaryKeyConstraint("conversation_id", "knowledge_base_id"),
    )
    op.create_index(
        "ix_conversation_knowledge_bases_knowledge_base_id",
        "conversation_knowledge_bases",
        ["knowledge_base_id"],
    )

    op.execute(
        "UPDATE conversations AS c "
        "SET workspace_id = kb.workspace_id "
        "FROM knowledge_bases AS kb "
        "WHERE kb.id = c.knowledge_base_id"
    )
    op.execute(
        "INSERT INTO conversation_knowledge_bases (conversation_id, knowledge_base_id) "
        "SELECT id, knowledge_base_id FROM conversations "
        "WHERE knowledge_base_id IS NOT NULL"
    )
    op.alter_column(
        "conversations",
        "workspace_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )

    op.add_column(
        "messages", sa.Column("verification_status", sa.String(24), nullable=True)
    )
    op.add_column(
        "messages", sa.Column("verification_reason", sa.String(64), nullable=True)
    )


def downgrade() -> None:
    invalid_scope_count = op.get_bind().execute(
        sa.text(
            "SELECT count(*) FROM ("
            "SELECT c.id FROM conversations AS c "
            "LEFT JOIN conversation_knowledge_bases AS scope "
            "ON scope.conversation_id = c.id "
            "GROUP BY c.id "
            "HAVING count(scope.knowledge_base_id) <> 1"
            ") AS invalid_conversations"
        )
    ).scalar_one()
    if invalid_scope_count:
        raise RuntimeError(
            "Cannot downgrade 20260717_0016: every conversation must have exactly "
            "one knowledge-base scope"
        )

    op.execute(
        "UPDATE conversations AS c SET knowledge_base_id = scope.knowledge_base_id "
        "FROM conversation_knowledge_bases AS scope "
        "WHERE c.id = scope.conversation_id"
    )
    op.drop_column("messages", "verification_reason")
    op.drop_column("messages", "verification_status")
    op.drop_index(
        "ix_conversation_knowledge_bases_knowledge_base_id",
        table_name="conversation_knowledge_bases",
    )
    op.drop_table("conversation_knowledge_bases")
    op.drop_index("ix_conversations_workspace_id", table_name="conversations")
    op.drop_constraint(
        "fk_conversations_workspace_id", "conversations", type_="foreignkey"
    )
    op.drop_column("conversations", "workspace_id")
    op.alter_column(
        "conversations",
        "knowledge_base_id",
        existing_type=postgresql.UUID(as_uuid=True),
        nullable=False,
    )

"""Add cross-process chat leases and enforce one workspace owner.

Revision ID: 20260723_0027
Revises: 20260722_0026
"""
from collections.abc import Sequence
import uuid

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "20260723_0027"
down_revision: str | None = "20260722_0026"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Workspace.owner_id is authoritative. Repair legacy duplicate member roles
    # before installing the database invariant.
    op.execute(
        """
        UPDATE workspace_members AS member
        SET role = 'admin'
        FROM workspaces AS workspace
        WHERE member.workspace_id = workspace.id
          AND member.role = 'owner'
          AND member.user_id <> workspace.owner_id
        """
    )
    # The authoritative owner may have a stale non-owner role, or the member
    # row may be missing entirely in legacy data. Repair both cases before the
    # partial unique index is installed.
    op.execute(
        """
        UPDATE workspace_members AS member
        SET role = 'owner'
        FROM workspaces AS workspace
        WHERE member.workspace_id = workspace.id
          AND member.user_id = workspace.owner_id
          AND member.role <> 'owner'
        """
    )
    bind = op.get_bind()
    missing_owner_members = bind.execute(
        sa.text(
            """
            SELECT workspace.id AS workspace_id, workspace.owner_id AS user_id
            FROM workspaces AS workspace
            LEFT JOIN workspace_members AS member
              ON member.workspace_id = workspace.id
             AND member.user_id = workspace.owner_id
            WHERE member.id IS NULL
            ORDER BY workspace.id
            """
        )
    ).mappings().all()
    for row in missing_owner_members:
        bind.execute(
            sa.text(
                """
                INSERT INTO workspace_members
                    (id, workspace_id, user_id, role, created_at, updated_at)
                VALUES
                    (:id, :workspace_id, :user_id, 'owner', now(), now())
                """
            ),
            {
                "id": uuid.uuid4(),
                "workspace_id": row["workspace_id"],
                "user_id": row["user_id"],
            },
        )
    op.create_index(
        "uq_workspace_members_single_owner",
        "workspace_members",
        ["workspace_id"],
        unique=True,
        postgresql_where=sa.text("role = 'owner'"),
    )
    op.create_table(
        "chat_turn_leases",
        sa.Column("conversation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("holder_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("fencing_token", sa.BigInteger(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"], ["conversations.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("conversation_id"),
    )
    op.create_index(
        "ix_chat_turn_leases_expires_at",
        "chat_turn_leases",
        ["expires_at"],
        unique=False,
    )


def downgrade() -> None:
    raise RuntimeError(
        "20260723_0027 is forward-only because dropping concurrency guards is unsafe"
    )

"""workspace membership, memory and cost attribution

Revision ID: 20260713_0012
Revises: 20260713_0011
"""
import uuid
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20260713_0012"
down_revision: str | None = "20260713_0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
    ]


def upgrade() -> None:
    # Existing workspaces predate governance.  New personal/legacy workspaces are
    # marked explicitly so a team workspace is never mistaken for a user's default.
    op.add_column(
        "workspaces",
        sa.Column("workspace_type", sa.String(16), server_default="team", nullable=False),
    )
    op.create_index(
        "uq_workspaces_personal_owner", "workspaces", ["owner_id"], unique=True,
        postgresql_where=sa.text("workspace_type = 'personal'"),
    )
    op.create_table(
        "workspace_members",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False), *_timestamps(),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("role", sa.String(length=16), server_default="member", nullable=False),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"), sa.UniqueConstraint("workspace_id", "user_id"),
    )
    op.create_index("ix_workspace_members_workspace_id", "workspace_members", ["workspace_id"])
    op.create_index("ix_workspace_members_user_id", "workspace_members", ["user_id"])
    op.create_table(
        "workspace_ai_policies",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False), *_timestamps(),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("daily_budget", sa.Numeric(20, 10), server_default="0", nullable=False),
        sa.Column("soft_threshold_percent", sa.Integer(), server_default="80", nullable=False),
        sa.Column("hard_threshold_percent", sa.Integer(), server_default="120", nullable=False),
        sa.Column("primary_provider", sa.String(32), server_default="", nullable=False),
        sa.Column("primary_model", sa.String(128), server_default="", nullable=False),
        sa.Column("fallback_provider", sa.String(32), server_default="", nullable=False),
        sa.Column("fallback_model", sa.String(128), server_default="", nullable=False),
        sa.Column("max_prompt_tokens", sa.Integer(), server_default="6000", nullable=False),
        sa.Column("override_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("override_reason", sa.String(500), nullable=True),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"), sa.UniqueConstraint("workspace_id"),
    )
    op.create_table(
        "workspace_cost_buckets",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False), *_timestamps(),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("budget_date", sa.Date(), nullable=False),
        sa.Column("spent_cost", sa.Numeric(20, 10), server_default="0", nullable=False),
        sa.Column("reserved_cost", sa.Numeric(20, 10), server_default="0", nullable=False),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"), sa.UniqueConstraint("workspace_id", "budget_date"),
    )
    op.create_index("ix_workspace_cost_buckets_workspace_id", "workspace_cost_buckets", ["workspace_id"])
    op.create_index("ix_workspace_cost_buckets_budget_date", "workspace_cost_buckets", ["budget_date"])

    bind = op.get_bind()
    rows = bind.execute(sa.text("""SELECT kb.id, kb.workspace_id, p.user_id
        FROM knowledge_bases kb
        LEFT JOIN LATERAL (SELECT user_id FROM permissions WHERE knowledge_base_id = kb.id AND level = 'owner' ORDER BY created_at LIMIT 1) p ON true""")).mappings().all()
    workspace_by_owner: dict[uuid.UUID, uuid.UUID] = {}
    legacy_workspace_id: uuid.UUID | None = None
    for row in rows:
        if row["workspace_id"] is not None:
            continue
        owner = row["user_id"]
        if owner is None:
            if legacy_workspace_id is None:
                admin = bind.execute(sa.text("SELECT id FROM users WHERE role = 'admin' ORDER BY created_at LIMIT 1")).scalar()
                if admin is None:
                    raise RuntimeError("Cannot migrate knowledge base without an owner or admin user")
                legacy_workspace_id = uuid.uuid4()
                bind.execute(
                    sa.text("INSERT INTO workspaces (id, name, owner_id, workspace_type, created_at, updated_at) VALUES (:id, 'Legacy', :owner, 'legacy', now(), now())"),
                    {"id": legacy_workspace_id, "owner": admin},
                )
            workspace_id = legacy_workspace_id
        else:
            workspace_id = workspace_by_owner.get(owner)
            if workspace_id is None:
                workspace_id = uuid.uuid4()
                workspace_by_owner[owner] = workspace_id
                bind.execute(
                    sa.text("INSERT INTO workspaces (id, name, owner_id, workspace_type, created_at, updated_at) VALUES (:id, :name, :owner, 'personal', now(), now())"),
                    {"id": workspace_id, "name": "个人工作区", "owner": owner},
                )
        bind.execute(sa.text("UPDATE knowledge_bases SET workspace_id=:workspace_id WHERE id=:kb_id"), {"workspace_id": workspace_id, "kb_id": row["id"]})
    existing_workspaces = bind.execute(sa.text("SELECT id, owner_id FROM workspaces")).mappings().all()
    for row in existing_workspaces:
        bind.execute(sa.text("INSERT INTO workspace_members (id, workspace_id, user_id, role, created_at, updated_at) VALUES (:id,:workspace,:user,'owner',now(),now()) ON CONFLICT (workspace_id,user_id) DO NOTHING"), {"id": uuid.uuid4(), "workspace": row["id"], "user": row["owner_id"]})
        bind.execute(sa.text("INSERT INTO workspace_ai_policies (id, workspace_id, created_at, updated_at) VALUES (:id,:workspace,now(),now()) ON CONFLICT (workspace_id) DO NOTHING"), {"id": uuid.uuid4(), "workspace": row["id"]})
    # Preserve every legacy KB permission by making that user a workspace member.
    # A KB owner becomes a workspace admin (not owner), and read/write users are
    # members. Legacy workspaces intentionally stay platform-admin-only.
    permission_rows = bind.execute(sa.text("""
        SELECT DISTINCT kb.workspace_id, p.user_id,
               CASE WHEN p.level = 'owner' THEN 'admin' ELSE 'member' END AS role
        FROM permissions p
        JOIN knowledge_bases kb ON kb.id = p.knowledge_base_id
        JOIN workspaces w ON w.id = kb.workspace_id
        WHERE w.workspace_type <> 'legacy'
    """)).mappings().all()
    for row in permission_rows:
        bind.execute(
            sa.text("""
                INSERT INTO workspace_members (id, workspace_id, user_id, role, created_at, updated_at)
                VALUES (:id, :workspace, :user, :role, now(), now())
                ON CONFLICT (workspace_id, user_id) DO NOTHING
            """),
            {"id": uuid.uuid4(), "workspace": row["workspace_id"], "user": row["user_id"], "role": row["role"]},
        )
    op.alter_column("knowledge_bases", "workspace_id", nullable=False)

    op.add_column("agent_runs", sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key("fk_agent_runs_workspace", "agent_runs", "workspaces", ["workspace_id"], ["id"], ondelete="RESTRICT")
    op.create_index("ix_agent_runs_workspace_id", "agent_runs", ["workspace_id"])
    op.execute("UPDATE agent_runs ar SET workspace_id = kb.workspace_id FROM knowledge_bases kb WHERE ar.knowledge_base_id = kb.id")
    op.alter_column("agent_runs", "workspace_id", nullable=False)
    op.add_column("model_cost_entries", sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("model_cost_entries", sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("model_cost_entries", sa.Column("conversation_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("model_cost_entries", sa.Column("agent_run_id", postgresql.UUID(as_uuid=True), nullable=True))
    for column, table in (("workspace_id", "workspaces"), ("user_id", "users"), ("conversation_id", "conversations"), ("agent_run_id", "agent_runs")):
        op.create_foreign_key(f"fk_model_cost_entries_{column}", "model_cost_entries", table, [column], ["id"], ondelete="SET NULL")
        op.create_index(f"ix_model_cost_entries_{column}", "model_cost_entries", [column])

    op.create_table(
        "memories",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False), *_timestamps(),
        sa.Column("scope", sa.String(32), nullable=False), sa.Column("owner_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=True), sa.Column("memory_type", sa.String(32), nullable=False),
        sa.Column("memory_key", sa.String(128), nullable=False), sa.Column("value", sa.Text(), nullable=False),
        sa.Column("confidence", sa.Float(), server_default="1", nullable=False), sa.Column("status", sa.String(16), server_default="active", nullable=False),
        sa.Column("source_message_id", postgresql.UUID(as_uuid=True), nullable=True), sa.Column("source_agent_run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True), sa.Column("metadata_json", postgresql.JSONB(), server_default="{}", nullable=False),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE"), sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["source_message_id"], ["messages.id"], ondelete="SET NULL"), sa.ForeignKeyConstraint(["source_agent_run_id"], ["agent_runs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    for name, column in (("ix_memories_owner_id", "owner_id"), ("ix_memories_workspace_id", "workspace_id"), ("ix_memories_status", "status"), ("ix_memories_expires_at", "expires_at"), ("ix_memories_memory_key", "memory_key")):
        op.create_index(name, "memories", [column])
    op.create_index(
        "uq_memories_active_private_key", "memories", ["owner_id", "memory_key"], unique=True,
        postgresql_where=sa.text("scope = 'global_private' AND status = 'active' AND workspace_id IS NULL"),
    )
    op.create_index(
        "uq_memories_active_shared_key", "memories", ["workspace_id", "memory_key"], unique=True,
        postgresql_where=sa.text("scope = 'workspace_shared' AND status = 'active' AND owner_id IS NULL"),
    )
    op.create_table(
        "memory_suppressions",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False), *_timestamps(),
        sa.Column("scope", sa.String(32), nullable=False), sa.Column("owner_id", postgresql.UUID(as_uuid=True), nullable=True), sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("fingerprint", sa.String(64), nullable=False), sa.Column("reason", sa.String(200), server_default="user_rejected", nullable=False),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE"), sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_memory_suppressions_private", "memory_suppressions", ["owner_id", "fingerprint"], unique=True,
        postgresql_where=sa.text("scope = 'global_private' AND workspace_id IS NULL"),
    )
    op.create_index(
        "uq_memory_suppressions_shared", "memory_suppressions", ["workspace_id", "fingerprint"], unique=True,
        postgresql_where=sa.text("scope = 'workspace_shared' AND owner_id IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_workspaces_personal_owner", table_name="workspaces")
    op.drop_column("workspaces", "workspace_type")
    op.drop_table("memory_suppressions")
    op.drop_table("memories")
    for column in ("agent_run_id", "conversation_id", "user_id", "workspace_id"):
        op.drop_index(f"ix_model_cost_entries_{column}", table_name="model_cost_entries")
        op.drop_constraint(f"fk_model_cost_entries_{column}", "model_cost_entries", type_="foreignkey")
        op.drop_column("model_cost_entries", column)
    op.drop_index("ix_agent_runs_workspace_id", table_name="agent_runs")
    op.drop_constraint("fk_agent_runs_workspace", "agent_runs", type_="foreignkey")
    op.drop_column("agent_runs", "workspace_id")
    op.alter_column("knowledge_bases", "workspace_id", nullable=True)
    op.drop_index("ix_workspace_cost_buckets_budget_date", table_name="workspace_cost_buckets")
    op.drop_index("ix_workspace_cost_buckets_workspace_id", table_name="workspace_cost_buckets")
    op.drop_table("workspace_cost_buckets")
    op.drop_table("workspace_ai_policies")
    op.drop_index("ix_workspace_members_user_id", table_name="workspace_members")
    op.drop_index("ix_workspace_members_workspace_id", table_name="workspace_members")
    op.drop_table("workspace_members")

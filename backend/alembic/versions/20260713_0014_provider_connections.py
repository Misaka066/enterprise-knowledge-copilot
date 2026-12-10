"""provider connection pool and workspace output policy

Revision ID: 20260713_0014
Revises: 20260713_0013
"""
import os
import uuid
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20260713_0014"
down_revision: str | None = "20260713_0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column("created_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.text("now()"), nullable=False),
    ]


def _kind(provider: str, capability: str) -> str:
    if provider == "dev":
        return "dev"
    if provider == "ollama":
        return "ollama"
    if provider == "local_bge":
        return "local_bge"
    if provider == "cohere" and capability == "rerank":
        return "cohere"
    return "openai_compatible"


def _insert_environment_connection(
    bind,
    *,
    name: str,
    provider: str,
    base_url: str,
    capability: str,
    environment_key_name: str,
) -> tuple[uuid.UUID, bool]:
    connection_id = uuid.uuid4()
    kind = _kind(provider, capability)
    initially_ready = kind == "dev"
    bind.execute(
        sa.text("""
            INSERT INTO provider_connections (
                id, name, kind, base_url, capabilities, credential_source,
                environment_key_name, status, available_models, is_read_only,
                created_at, updated_at
            ) VALUES (
                :id, :name, :kind, :base_url, CAST(:capabilities AS jsonb), 'environment',
                :environment_key_name, :status, '[]'::jsonb, true, now(), now()
            )
        """),
        {
            "id": connection_id,
            "name": name,
            "kind": kind,
            "base_url": base_url,
            "capabilities": f'["{capability}"]',
            "environment_key_name": environment_key_name,
            "status": "ready" if initially_ready else "untested",
        },
    )
    return connection_id, initially_ready


def upgrade() -> None:
    op.create_table(
        "provider_connections",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        *_timestamps(),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("base_url", sa.String(500), server_default="", nullable=False),
        sa.Column("capabilities", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("credential_ciphertext", sa.Text(), nullable=True),
        sa.Column("api_key_hint", sa.String(8), nullable=True),
        sa.Column("credential_source", sa.String(16), server_default="none", nullable=False),
        sa.Column("environment_key_name", sa.String(64), nullable=True),
        sa.Column("status", sa.String(32), server_default="untested", nullable=False),
        sa.Column("last_tested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_test_message", sa.String(500), nullable=True),
        sa.Column("available_models", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("is_read_only", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.CheckConstraint(
            "kind IN ('openai_compatible','ollama','cohere','local_bge','dev')",
            name="ck_provider_connections_kind",
        ),
        sa.CheckConstraint(
            "credential_source IN ('none','database','environment')",
            name="ck_provider_connections_credential_source",
        ),
        sa.CheckConstraint(
            "status IN ('untested','ready','auth_failed','unreachable','incompatible','timeout')",
            name="ck_provider_connections_status",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )
    op.create_index("ix_provider_connections_name", "provider_connections", ["name"], unique=True)
    op.create_index("ix_provider_connections_kind", "provider_connections", ["kind"])
    op.create_index("ix_provider_connections_status", "provider_connections", ["status"])

    op.add_column(
        "workspace_ai_policies",
        sa.Column("primary_connection_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "workspace_ai_policies",
        sa.Column("fallback_connection_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "workspace_ai_policies",
        sa.Column("max_output_tokens", sa.Integer(), server_default="4096", nullable=False),
    )
    op.create_foreign_key(
        "fk_workspace_policy_primary_connection",
        "workspace_ai_policies",
        "provider_connections",
        ["primary_connection_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.add_column(
        "model_cost_entries",
        sa.Column("provider_connection_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_model_cost_entries_provider_connection",
        "model_cost_entries",
        "provider_connections",
        ["provider_connection_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_model_cost_entries_provider_connection_id",
        "model_cost_entries",
        ["provider_connection_id"],
    )
    op.create_foreign_key(
        "fk_workspace_policy_fallback_connection",
        "workspace_ai_policies",
        "provider_connections",
        ["fallback_connection_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    bind = op.get_bind()
    values = bind.execute(
        sa.text("SELECT value FROM app_settings WHERE key='global'")
    ).scalar() or {}
    current_output = max(
        256,
        min(
            16384,
            int(
                values.get("llm_max_output_tokens")
                or os.getenv("LLM_MAX_OUTPUT_TOKENS")
                or 4096
            ),
        ),
    )
    bind.execute(
        sa.text("UPDATE workspace_ai_policies SET max_output_tokens=:tokens"),
        {"tokens": current_output},
    )

    llm_id, llm_ready = _insert_environment_connection(
        bind,
        name="部署环境 · 生成模型",
        provider=str(values.get("llm_provider") or os.getenv("LLM_PROVIDER") or "dev"),
        base_url=str(values.get("llm_base_url") or os.getenv("LLM_BASE_URL") or ""),
        capability="llm",
        environment_key_name="llm_api_key",
    )
    embedding_id, embedding_ready = _insert_environment_connection(
        bind,
        name="部署环境 · Embedding",
        provider=str(
            values.get("embedding_provider") or os.getenv("EMBEDDING_PROVIDER") or "dev"
        ),
        base_url=str(
            values.get("embedding_base_url") or os.getenv("EMBEDDING_BASE_URL") or ""
        ),
        capability="embedding",
        environment_key_name="embedding_api_key",
    )
    # Preserve the legacy runtime until a real external connection has passed
    # detection.  Selecting an `untested` connection here would make the first
    # post-migration chat/ingestion fail closed before an administrator can act.
    connection_values: dict[str, str] = {}
    if llm_ready:
        connection_values["llm_connection_id"] = str(llm_id)
    if embedding_ready:
        connection_values["embedding_connection_id"] = str(embedding_id)
    rerank_provider = str(
        values.get("rerank_provider") or os.getenv("RERANK_PROVIDER") or "none"
    )
    if rerank_provider != "none":
        rerank_id, rerank_ready = _insert_environment_connection(
            bind,
            name="部署环境 · Reranker",
            provider=rerank_provider,
            base_url=str(
                values.get("rerank_base_url") or os.getenv("RERANK_BASE_URL") or ""
            ),
            capability="rerank",
            environment_key_name="rerank_api_key",
        )
        if rerank_ready:
            connection_values["rerank_connection_id"] = str(rerank_id)
    for key, value in connection_values.items():
        bind.execute(
            sa.text("""
                UPDATE app_settings
                SET value = jsonb_set(value, CAST(:path AS text[]), to_jsonb(CAST(:value AS text)), true)
                WHERE key = 'global'
            """),
            {"path": [key], "value": value},
        )


def downgrade() -> None:
    op.drop_index(
        "ix_model_cost_entries_provider_connection_id", table_name="model_cost_entries"
    )
    op.drop_constraint(
        "fk_model_cost_entries_provider_connection", "model_cost_entries", type_="foreignkey"
    )
    op.drop_column("model_cost_entries", "provider_connection_id")
    op.drop_constraint(
        "fk_workspace_policy_fallback_connection", "workspace_ai_policies", type_="foreignkey"
    )
    op.drop_constraint(
        "fk_workspace_policy_primary_connection", "workspace_ai_policies", type_="foreignkey"
    )
    op.drop_column("workspace_ai_policies", "max_output_tokens")
    op.drop_column("workspace_ai_policies", "fallback_connection_id")
    op.drop_column("workspace_ai_policies", "primary_connection_id")
    op.drop_index("ix_provider_connections_status", table_name="provider_connections")
    op.drop_index("ix_provider_connections_kind", table_name="provider_connections")
    op.drop_index("ix_provider_connections_name", table_name="provider_connections")
    op.drop_table("provider_connections")

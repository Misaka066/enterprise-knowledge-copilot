"""Per-knowledge-base redaction allowlist (Q-01).

Revision ID: 20260924_0045
Revises: 20260924_0044

Redaction replaced every email, mobile number, IPv4 address and "账号：" value,
including the service desk mailbox, the VPN gateway and shared service
accounts that IT answers are about. ``knowledge_bases.redaction_allowlist``
lists corporate contact details that are not personal information:
``{email_domains, ip_cidrs, phone_numbers, service_accounts}``. It is merged
with the platform default in ``app_settings`` and applies to versions parsed
after it changes; existing chunks keep their placeholders until re-parsed.
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20260924_0045"
down_revision: str | None = "20260924_0044"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "knowledge_bases",
        sa.Column(
            "redaction_allowlist",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("knowledge_bases", "redaction_allowlist")

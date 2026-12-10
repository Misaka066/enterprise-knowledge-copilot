"""Persist the verification method without guessing it for historical answers."""
from alembic import op
import sqlalchemy as sa

revision = "20261120_0053"
down_revision = "20261115_0052"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("messages", sa.Column("verification_mode", sa.String(24), nullable=True))


def downgrade():
    op.drop_column("messages", "verification_mode")

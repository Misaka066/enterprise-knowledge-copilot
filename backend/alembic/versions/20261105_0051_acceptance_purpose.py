"""质量与性能验收预算分开；保留原 quality 累计费用和身份。"""
from alembic import op
import sqlalchemy as sa

revision = '20261105_0051'
down_revision = '20261104_0050'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('workspace_acceptance_budgets', sa.Column(
        'purpose', sa.String(16), server_default='quality', nullable=False))
    op.drop_constraint('ck_acceptance_cap', 'workspace_acceptance_budgets', type_='check')
    op.create_check_constraint('ck_acceptance_cap', 'workspace_acceptance_budgets',
        "(purpose = 'quality' AND cap_usd > 0 AND cap_usd <= 5) OR "
        "(purpose = 'performance' AND cap_usd > 0 AND cap_usd <= 10)")
    op.execute("""CREATE OR REPLACE FUNCTION protect_acceptance_cap() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'acceptance_cap_immutable'; END IF;
      IF NEW.workspace_id <> OLD.workspace_id OR NEW.purpose <> OLD.purpose OR NEW.cap_usd > OLD.cap_usd THEN
        RAISE EXCEPTION 'acceptance_cap_immutable';
      END IF;
      RETURN NEW;
    END $$""")


def downgrade():
    op.execute("""DO $$ BEGIN
      IF EXISTS (SELECT 1 FROM workspace_acceptance_budgets WHERE purpose <> 'quality') THEN
        RAISE EXCEPTION 'performance_budget_prevents_downgrade';
      END IF;
    END $$""")
    op.execute("""CREATE OR REPLACE FUNCTION protect_acceptance_cap() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'acceptance_cap_immutable'; END IF;
      IF NEW.workspace_id <> OLD.workspace_id OR NEW.cap_usd > OLD.cap_usd THEN
        RAISE EXCEPTION 'acceptance_cap_immutable';
      END IF;
      RETURN NEW;
    END $$""")
    op.drop_constraint('ck_acceptance_cap', 'workspace_acceptance_budgets', type_='check')
    op.create_check_constraint('ck_acceptance_cap', 'workspace_acceptance_budgets', 'cap_usd > 0 AND cap_usd <= 5')
    op.drop_column('workspace_acceptance_budgets', 'purpose')

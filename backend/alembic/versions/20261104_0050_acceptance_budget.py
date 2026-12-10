"""专用验收工作区跨日总预算（不改变普通工作区）。"""
from alembic import op
import sqlalchemy as sa
revision: str = '20261104_0050'
down_revision = '20261104_0049'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('workspace_acceptance_budgets',
        sa.Column('workspace_id', sa.UUID(), sa.ForeignKey('workspaces.id', ondelete='RESTRICT'), primary_key=True),
        sa.Column('cap_usd', sa.Numeric(20, 10), nullable=False),
        sa.CheckConstraint('cap_usd > 0 AND cap_usd <= 5', name='ck_acceptance_cap'))
    op.execute("""CREATE FUNCTION protect_acceptance_cap() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'acceptance_cap_immutable'; END IF;
      IF NEW.workspace_id <> OLD.workspace_id OR NEW.cap_usd > OLD.cap_usd THEN
        RAISE EXCEPTION 'acceptance_cap_immutable';
      END IF;
      RETURN NEW;
    END $$""")
    op.execute('CREATE TRIGGER protect_acceptance_cap BEFORE UPDATE OR DELETE ON workspace_acceptance_budgets FOR EACH ROW EXECUTE FUNCTION protect_acceptance_cap()')


def downgrade():
    op.drop_table('workspace_acceptance_budgets')
    op.execute('DROP FUNCTION protect_acceptance_cap()')

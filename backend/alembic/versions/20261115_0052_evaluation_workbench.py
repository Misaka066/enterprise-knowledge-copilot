"""评测工作台：评分配置、实验、跨任务预算、复核与回流。"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
revision = '20261115_0052'
down_revision = '20261105_0051'
branch_labels = None
depends_on = None

def upgrade():
    op.execute('\nCREATE TABLE evaluation_budget_domains (\n\tworkspace_id UUID NOT NULL, \n\tcreated_by_id UUID NOT NULL, \n\tname VARCHAR NOT NULL, \n\tcap_usd NUMERIC(20, 10) NOT NULL, \n\tacceptance_reserve_usd NUMERIC(20, 10) NOT NULL, \n\tid UUID NOT NULL, \n\tcreated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tupdated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(workspace_id) REFERENCES workspaces (id), \n\tFOREIGN KEY(created_by_id) REFERENCES users (id)\n)\n\n')
    op.execute('CREATE INDEX ix_evaluation_budget_domains_workspace_id ON evaluation_budget_domains (workspace_id)')
    op.execute('\nCREATE TABLE evaluation_experiments (\n\tknowledge_base_id UUID NOT NULL, \n\tcreated_by_id UUID NOT NULL, \n\tname VARCHAR NOT NULL, \n\tdataset_version_id UUID NOT NULL, \n\tsnapshot_id UUID, \n\tbudget_domain_id UUID NOT NULL, \n\tdefinition JSONB NOT NULL, \n\tstatus VARCHAR NOT NULL, \n\tid UUID NOT NULL, \n\tcreated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tupdated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(knowledge_base_id) REFERENCES knowledge_bases (id), \n\tFOREIGN KEY(created_by_id) REFERENCES users (id), \n\tFOREIGN KEY(dataset_version_id) REFERENCES eval_dataset_versions (id), \n\tFOREIGN KEY(snapshot_id) REFERENCES knowledge_snapshots (id), \n\tFOREIGN KEY(budget_domain_id) REFERENCES evaluation_budget_domains (id)\n)\n\n')
    op.execute('CREATE INDEX ix_evaluation_experiments_knowledge_base_id ON evaluation_experiments (knowledge_base_id)')
    op.execute('\nCREATE TABLE evaluation_budget_entries (\n\tbudget_domain_id UUID NOT NULL, \n\tcost_entry_id UUID NOT NULL, \n\ttask_id UUID NOT NULL, \n\tphase VARCHAR NOT NULL, \n\treserved_usd NUMERIC(20, 10) NOT NULL, \n\tactual_usd NUMERIC(20, 10), \n\tid UUID NOT NULL, \n\tcreated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tupdated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (cost_entry_id), \n\tFOREIGN KEY(budget_domain_id) REFERENCES evaluation_budget_domains (id), \n\tFOREIGN KEY(cost_entry_id) REFERENCES model_cost_entries (id), \n\tFOREIGN KEY(task_id) REFERENCES evaluation_tasks (id)\n)\n\n')
    op.execute('CREATE INDEX ix_evaluation_budget_entries_budget_domain_id ON evaluation_budget_entries (budget_domain_id)')
    op.execute('\nCREATE TABLE evaluation_prompt_revisions (\n\tknowledge_base_id UUID NOT NULL, \n\tcreated_by_id UUID NOT NULL, \n\tname VARCHAR NOT NULL, \n\tmodule VARCHAR NOT NULL, \n\tcontent VARCHAR NOT NULL, \n\tcontent_hash VARCHAR NOT NULL, \n\tid UUID NOT NULL, \n\tcreated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tupdated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(knowledge_base_id) REFERENCES knowledge_bases (id), \n\tFOREIGN KEY(created_by_id) REFERENCES users (id)\n)\n\n')
    op.execute('CREATE INDEX ix_evaluation_prompt_revisions_knowledge_base_id ON evaluation_prompt_revisions (knowledge_base_id)')
    op.execute('\nCREATE TABLE evaluation_reviews (\n\ttask_id UUID NOT NULL, \n\tcase_id VARCHAR NOT NULL, \n\treviewer_id UUID NOT NULL, \n\tselection VARCHAR NOT NULL, \n\tmachine_quality JSONB NOT NULL, \n\tquality JSONB NOT NULL, \n\treason VARCHAR NOT NULL, \n\tid UUID NOT NULL, \n\tcreated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tupdated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(task_id) REFERENCES evaluation_tasks (id), \n\tFOREIGN KEY(reviewer_id) REFERENCES users (id)\n)\n\n')
    op.execute('CREATE INDEX ix_evaluation_reviews_task_id ON evaluation_reviews (task_id)')
    op.execute('\nCREATE TABLE evaluation_issues (\n\tknowledge_base_id UUID NOT NULL, \n\ttask_id UUID NOT NULL, \n\tcase_id VARCHAR NOT NULL, \n\tcategory VARCHAR NOT NULL, \n\tstatus VARCHAR NOT NULL, \n\tassignee_id UUID, \n\tfeedback_case_id UUID, \n\tfix JSONB NOT NULL, \n\tregression_task_id UUID, \n\tnote VARCHAR NOT NULL, \n\tid UUID NOT NULL, \n\tcreated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tupdated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (task_id, case_id), \n\tFOREIGN KEY(knowledge_base_id) REFERENCES knowledge_bases (id), \n\tFOREIGN KEY(task_id) REFERENCES evaluation_tasks (id), \n\tFOREIGN KEY(assignee_id) REFERENCES users (id), \n\tFOREIGN KEY(feedback_case_id) REFERENCES feedback_cases (id), \n\tFOREIGN KEY(regression_task_id) REFERENCES evaluation_tasks (id)\n)\n\n')
    op.execute('CREATE INDEX ix_evaluation_issues_knowledge_base_id ON evaluation_issues (knowledge_base_id)')
    op.execute('\nCREATE TABLE evaluation_sampling_policies (\n\tknowledge_base_id UUID NOT NULL, \n\tcreated_by_id UUID NOT NULL, \n\tenabled BOOLEAN NOT NULL, \n\ttarget_size INTEGER NOT NULL, \n\tdataset_id UUID, \n\tnext_refresh_at TIMESTAMP WITH TIME ZONE, \n\tlast_result JSONB NOT NULL, \n\tid UUID NOT NULL, \n\tcreated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tupdated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (knowledge_base_id), \n\tFOREIGN KEY(knowledge_base_id) REFERENCES knowledge_bases (id), \n\tFOREIGN KEY(created_by_id) REFERENCES users (id), \n\tFOREIGN KEY(dataset_id) REFERENCES eval_datasets (id)\n)\n\n')
    op.execute('\nCREATE TABLE evaluation_samples (\n\tknowledge_base_id UUID NOT NULL, \n\tsource_message_id UUID, \n\tsource_user_id UUID NOT NULL, \n\tsource_kind VARCHAR NOT NULL, \n\tsnapshot JSONB NOT NULL, \n\tstatus VARCHAR NOT NULL, \n\tannotation JSONB NOT NULL, \n\tid UUID NOT NULL, \n\tcreated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tupdated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT now() NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (knowledge_base_id, source_message_id), \n\tFOREIGN KEY(knowledge_base_id) REFERENCES knowledge_bases (id), \n\tFOREIGN KEY(source_message_id) REFERENCES messages (id) ON DELETE SET NULL, \n\tFOREIGN KEY(source_user_id) REFERENCES users (id)\n)\n\n')
    op.execute('CREATE INDEX ix_evaluation_samples_knowledge_base_id ON evaluation_samples (knowledge_base_id)')
    op.add_column('eval_datasets', sa.Column("evaluation_config", postgresql.JSONB(), nullable=False, server_default="{}"))
    op.add_column('eval_dataset_versions', sa.Column("evaluation_config", postgresql.JSONB(), nullable=False, server_default="{}"))
    op.add_column("evaluation_tasks", sa.Column('experiment_id', sa.UUID(), sa.ForeignKey("evaluation_experiments.id", ondelete="RESTRICT"), nullable=True))
    op.add_column("evaluation_tasks", sa.Column('budget_domain_id', sa.UUID(), sa.ForeignKey("evaluation_budget_domains.id", ondelete="RESTRICT"), nullable=True))

def downgrade():
    op.drop_column("evaluation_tasks", "experiment_id")
    op.drop_column("evaluation_tasks", "budget_domain_id")
    op.drop_column("eval_datasets", "evaluation_config")
    op.drop_column("eval_dataset_versions", "evaluation_config")
    op.drop_table('evaluation_samples')
    op.drop_table('evaluation_sampling_policies')
    op.drop_table('evaluation_issues')
    op.drop_table('evaluation_reviews')
    op.drop_table('evaluation_prompt_revisions')
    op.drop_table('evaluation_budget_entries')
    op.drop_table('evaluation_experiments')
    op.drop_table('evaluation_budget_domains')

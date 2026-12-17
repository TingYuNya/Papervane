"""Bounded daily operational metric aggregates; no historical backfill."""
from alembic import op
import sqlalchemy as sa
revision = '20261016_0015'
down_revision = '20261016_0014'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('platform_metric_days',
        sa.Column('day',sa.String(10),primary_key=True),
        sa.Column('metric',sa.String(40),primary_key=True),
        sa.Column('bucket',sa.Integer(),primary_key=True),
        sa.Column('count',sa.BigInteger(),nullable=False),
        sa.Column('first_observed_at',sa.DateTime(timezone=True),nullable=False),
        sa.Column('last_observed_at',sa.DateTime(timezone=True),nullable=False))
    op.create_table('workspace_metric_days',
        sa.Column('workspace_id',sa.String(36),sa.ForeignKey('workspaces.id',ondelete='CASCADE'),primary_key=True),
        sa.Column('day',sa.String(10),primary_key=True),
        sa.Column('metric',sa.String(40),primary_key=True),
        sa.Column('count',sa.BigInteger(),nullable=False),
        sa.Column('first_observed_at',sa.DateTime(timezone=True),nullable=False),
        sa.Column('last_observed_at',sa.DateTime(timezone=True),nullable=False))
    op.create_index('ix_workspace_metric_days_day','workspace_metric_days',['day'])


def downgrade():
    op.drop_table('workspace_metric_days')
    op.drop_table('platform_metric_days')

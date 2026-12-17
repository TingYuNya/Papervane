"""Persist platform limits and atomic UTC request reservations."""
from alembic import op
import sqlalchemy as sa
revision = '20261016_0011'
down_revision = '20261016_0010'
branch_labels = None
depends_on = None


def upgrade():
    policy = op.create_table('platform_policies',
        sa.Column('id', sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column('version', sa.Integer(), nullable=False),
        sa.Column('active_subscription_limit', sa.Integer(), nullable=False),
        sa.Column('x_daily_request_limit', sa.Integer(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True)))
    op.bulk_insert(policy, [dict(id=1,version=1,active_subscription_limit=0,x_daily_request_limit=0)])
    op.create_table('x_request_days', sa.Column('day',sa.String(10),primary_key=True),
                    sa.Column('attempts',sa.BigInteger(),nullable=False))


def downgrade():
    op.drop_table('x_request_days')
    op.drop_table('platform_policies')

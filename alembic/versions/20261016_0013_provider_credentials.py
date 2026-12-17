"""Persist passive provider credential observations without seeded credentials."""
from alembic import op
import sqlalchemy as sa

revision = '20261016_0013'
down_revision = '20261016_0012'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('provider_credential_states',
        sa.Column('provider', sa.String(16), primary_key=True),
        sa.Column('credential_fingerprint', sa.String(64), primary_key=True),
        sa.Column('request_sequence', sa.BigInteger(), nullable=False),
        sa.Column('success_sequence', sa.BigInteger(), nullable=False),
        sa.Column('rejected_sequence', sa.BigInteger(), nullable=False),
        sa.Column('finished_sequence', sa.BigInteger(), nullable=False),
        sa.Column('last_result', sa.String(32)),
        sa.Column('http_status', sa.Integer()),
        sa.Column('observed_at', sa.DateTime(timezone=True)),
        sa.Column('last_success_at', sa.DateTime(timezone=True)),
        sa.Column('rejected_at', sa.DateTime(timezone=True)))


def downgrade():
    op.drop_table('provider_credential_states')

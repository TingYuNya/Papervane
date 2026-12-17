"""Add reusable workspace creation codes without changing existing access."""
from alembic import op
import sqlalchemy as sa

revision = '20261018_0021'
down_revision = '20261017_0020'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('workspace_creation_codes',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('label', sa.String(80), nullable=False),
        sa.Column('token_hash', sa.String(64), nullable=False, unique=True),
        sa.Column('client_request_id', sa.String(36), nullable=False, unique=True),
        sa.Column('created_by_user_id', sa.String(36), sa.ForeignKey('telegram_users.id', ondelete='SET NULL')),
        sa.Column('max_uses', sa.Integer(), nullable=False),
        sa.Column('used_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('expires_in_days', sa.Integer(), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('revoked_at', sa.DateTime(timezone=True)),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint('max_uses >= 1 AND max_uses <= 1000', name='ck_workspace_code_max_uses'),
        sa.CheckConstraint('used_count >= 0 AND used_count <= max_uses', name='ck_workspace_code_used_count'),
        sa.CheckConstraint('expires_in_days >= 1 AND expires_in_days <= 30', name='ck_workspace_code_expiry'))
    op.create_table('workspace_code_redemptions',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('code_id', sa.String(36), sa.ForeignKey('workspace_creation_codes.id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.String(36), sa.ForeignKey('telegram_users.id', ondelete='SET NULL')),
        sa.Column('workspace_id', sa.String(36), sa.ForeignKey('workspaces.id', ondelete='SET NULL')),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint('code_id', 'user_id', name='uq_workspace_code_user'))
    op.create_index('ix_workspace_code_redemptions_code_id', 'workspace_code_redemptions', ['code_id'])


def downgrade():
    op.drop_table('workspace_code_redemptions')
    op.drop_table('workspace_creation_codes')

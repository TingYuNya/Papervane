"""add telegram channel binding

Revision ID: 20260826_0003
Revises: 20260826_0002
Create Date: 2026-08-26 16:54:37.091181
"""
from typing import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "20260826_0003"
down_revision: str | Sequence[str] | None = "20260826_0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('bot_poll_states',
    sa.Column('service_name', sa.String(length=64), nullable=False),
    sa.Column('next_update_id', sa.BigInteger(), server_default='0', nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('service_name')
    )
    op.create_table('channel_binding_requests',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('request_id', sa.BigInteger(), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.Column('requested_by_user_id', sa.String(length=36), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['requested_by_user_id'], ['telegram_users.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('request_id')
    )
    op.create_index(op.f('ix_channel_binding_requests_expires_at'), 'channel_binding_requests', ['expires_at'], unique=False)
    op.create_index('ix_channel_binding_requests_user_expires', 'channel_binding_requests', ['requested_by_user_id', 'expires_at'], unique=False)
    op.create_table('channel_authorizations',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('channel_id', sa.String(length=36), nullable=False),
    sa.Column('telegram_user_id', sa.String(length=36), nullable=False),
    sa.Column('telegram_role', sa.String(length=32), nullable=False),
    sa.Column('verification_status', sa.Enum('verified', 'permission_lost', name='channel_verification_status', native_enum=False, length=24), server_default='verified', nullable=False),
    sa.Column('verified_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('last_checked_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['channel_id'], ['telegram_channels.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['telegram_user_id'], ['telegram_users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('channel_id', 'telegram_user_id', name='uq_channel_authorization_channel_user')
    )
    op.create_index('ix_channel_authorizations_channel_status', 'channel_authorizations', ['channel_id', 'verification_status'], unique=False)
    op.add_column('telegram_channels', sa.Column('last_permission_checked_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('telegram_channels', sa.Column('permission_lost_at', sa.DateTime(timezone=True), nullable=True))
    op.drop_index('uq_telegram_channels_active_chat_id', table_name='telegram_channels')
    op.create_index('uq_telegram_channels_verified_chat_id', 'telegram_channels', ['telegram_chat_id'], unique=True, postgresql_where=sa.text("status IN ('active', 'permission_lost')"), sqlite_where=sa.text("status IN ('active', 'permission_lost')"))


def downgrade() -> None:
    op.drop_index('uq_telegram_channels_verified_chat_id', table_name='telegram_channels')
    op.create_index(
        'uq_telegram_channels_active_chat_id',
        'telegram_channels',
        ['telegram_chat_id'],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
        sqlite_where=sa.text("status = 'active'"),
    )
    op.drop_column('telegram_channels', 'permission_lost_at')
    op.drop_column('telegram_channels', 'last_permission_checked_at')
    op.drop_index('ix_channel_authorizations_channel_status', table_name='channel_authorizations')
    op.drop_table('channel_authorizations')
    op.drop_index('ix_channel_binding_requests_user_expires', table_name='channel_binding_requests')
    op.drop_index(op.f('ix_channel_binding_requests_expires_at'), table_name='channel_binding_requests')
    op.drop_table('channel_binding_requests')
    op.drop_table('bot_poll_states')

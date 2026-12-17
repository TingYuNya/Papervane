"""add relay resources

Revision ID: 20260826_0002
Revises: 20260826_0001
Create Date: 2026-08-26 16:08:50.454993
"""
from typing import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "20260826_0002"
down_revision: str | Sequence[str] | None = "20260826_0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('x_sources',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('x_user_id', sa.String(length=32), nullable=True),
    sa.Column('username', sa.String(length=64), nullable=False),
    sa.Column('display_name', sa.String(length=255), nullable=False),
    sa.Column('stream_rule_id', sa.String(length=64), nullable=True),
    sa.Column('status', sa.Enum('pending_verification', 'active', 'invalid', 'disabled', name='x_source_status', native_enum=False, length=32), server_default='pending_verification', nullable=False),
    sa.Column('last_seen_post_id', sa.String(length=32), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('username'),
    sa.UniqueConstraint('x_user_id')
    )
    op.create_table('telegram_channels',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.Column('telegram_chat_id', sa.BigInteger(), nullable=False),
    sa.Column('username', sa.String(length=64), nullable=True),
    sa.Column('title', sa.String(length=255), nullable=False),
    sa.Column('timezone', sa.String(length=64), server_default='Asia/Shanghai', nullable=False),
    sa.Column('bot_can_post', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('status', sa.Enum('pending_verification', 'active', 'permission_lost', 'disabled', name='channel_status', native_enum=False, length=32), server_default='pending_verification', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('workspace_id', 'telegram_chat_id', name='uq_telegram_channel_workspace_chat')
    )
    op.create_index('ix_telegram_channels_workspace_status', 'telegram_channels', ['workspace_id', 'status'], unique=False)
    op.create_index(
        'uq_telegram_channels_active_chat_id',
        'telegram_channels',
        ['telegram_chat_id'],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
        sqlite_where=sa.text("status = 'active'"),
    )
    op.create_table('workspace_x_sources',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.Column('x_source_id', sa.String(length=36), nullable=False),
    sa.Column('created_by_user_id', sa.String(length=36), nullable=False),
    sa.Column('status', sa.Enum('enabled', 'disabled', name='workspace_source_status', native_enum=False, length=16), server_default='enabled', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['created_by_user_id'], ['telegram_users.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['x_source_id'], ['x_sources.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('workspace_id', 'x_source_id', name='uq_workspace_x_source_workspace_source')
    )
    op.create_index('ix_workspace_x_sources_workspace_status', 'workspace_x_sources', ['workspace_id', 'status'], unique=False)
    op.create_table('subscriptions',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.Column('created_by_user_id', sa.String(length=36), nullable=False),
    sa.Column('channel_id', sa.String(length=36), nullable=False),
    sa.Column('x_source_id', sa.String(length=36), nullable=False),
    sa.Column('include_originals', sa.Boolean(), server_default='true', nullable=False),
    sa.Column('include_quotes', sa.Boolean(), server_default='true', nullable=False),
    sa.Column('include_replies', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('include_reposts', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('include_images', sa.Boolean(), server_default='true', nullable=False),
    sa.Column('status', sa.Enum('paused', 'active', name='subscription_status', native_enum=False, length=16), server_default='paused', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['channel_id'], ['telegram_channels.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['created_by_user_id'], ['telegram_users.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['x_source_id'], ['x_sources.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('channel_id', 'x_source_id', name='uq_subscription_channel_source')
    )
    op.create_index('ix_subscriptions_workspace_status', 'subscriptions', ['workspace_id', 'status'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_subscriptions_workspace_status', table_name='subscriptions')
    op.drop_table('subscriptions')
    op.drop_index('ix_workspace_x_sources_workspace_status', table_name='workspace_x_sources')
    op.drop_table('workspace_x_sources')
    op.drop_index('uq_telegram_channels_active_chat_id', table_name='telegram_channels')
    op.drop_index('ix_telegram_channels_workspace_status', table_name='telegram_channels')
    op.drop_table('telegram_channels')
    op.drop_table('x_sources')

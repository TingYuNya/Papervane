"""add post and delivery pipeline

Revision ID: 20260826_0004
Revises: 20260826_0003
Create Date: 2026-08-26 18:39:33.232548
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "20260826_0004"
down_revision: str | Sequence[str] | None = "20260826_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('x_posts',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('x_post_id', sa.String(length=32), nullable=False),
    sa.Column('x_source_id', sa.String(length=36), nullable=False),
    sa.Column('author_x_user_id', sa.String(length=32), nullable=False),
    sa.Column('conversation_id', sa.String(length=32), nullable=True),
    sa.Column('text', sa.Text(), nullable=False),
    sa.Column('x_created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('is_reply', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('is_quote', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('is_repost', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['x_source_id'], ['x_sources.id'], ondelete='RESTRICT'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('x_post_id')
    )
    op.create_index('ix_x_posts_source_created', 'x_posts', ['x_source_id', 'x_created_at'], unique=False)
    op.create_table('x_post_media',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('post_id', sa.String(length=36), nullable=False),
    sa.Column('media_key', sa.String(length=64), nullable=False),
    sa.Column('media_type', sa.String(length=24), nullable=False),
    sa.Column('url', sa.Text(), nullable=True),
    sa.Column('preview_image_url', sa.Text(), nullable=True),
    sa.Column('width', sa.Integer(), nullable=True),
    sa.Column('height', sa.Integer(), nullable=True),
    sa.Column('alt_text', sa.Text(), nullable=True),
    sa.Column('position', sa.Integer(), server_default='0', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['post_id'], ['x_posts.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('post_id', 'media_key', name='uq_x_post_media_post_key')
    )
    op.create_index('ix_x_post_media_post_position', 'x_post_media', ['post_id', 'position'], unique=False)
    op.create_table('delivery_tasks',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.Column('subscription_id', sa.String(length=36), nullable=True),
    sa.Column('channel_id', sa.String(length=36), nullable=False),
    sa.Column('post_id', sa.String(length=36), nullable=False),
    sa.Column('status', sa.Enum('queued', 'processing', 'sent', 'failed', 'skipped', 'uncertain', name='delivery_task_status', native_enum=False, length=16), server_default='queued', nullable=False),
    sa.Column('attempt_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error_code', sa.String(length=80), nullable=True),
    sa.Column('telegram_message_id', sa.BigInteger(), nullable=True),
    sa.Column('redis_message_id', sa.String(length=64), nullable=True),
    sa.Column('enqueued_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['channel_id'], ['telegram_channels.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['post_id'], ['x_posts.id'], ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['subscription_id'], ['subscriptions.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('post_id', 'channel_id', name='uq_delivery_task_post_channel')
    )
    op.create_index('ix_delivery_tasks_status_next_attempt', 'delivery_tasks', ['status', 'next_attempt_at'], unique=False)
    op.create_index('ix_delivery_tasks_workspace_created', 'delivery_tasks', ['workspace_id', 'created_at'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_delivery_tasks_workspace_created', table_name='delivery_tasks')
    op.drop_index('ix_delivery_tasks_status_next_attempt', table_name='delivery_tasks')
    op.drop_table('delivery_tasks')
    op.drop_index('ix_x_post_media_post_position', table_name='x_post_media')
    op.drop_table('x_post_media')
    op.drop_index('ix_x_posts_source_created', table_name='x_posts')
    op.drop_table('x_posts')

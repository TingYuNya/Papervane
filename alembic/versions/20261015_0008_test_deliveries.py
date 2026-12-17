"""Persist controlled test previews separately from production deliveries."""
from alembic import op
import sqlalchemy as sa

revision = "20261015_0008"
down_revision = "20261015_0007"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "test_deliveries",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by_user_id", sa.String(36), sa.ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("channel_id", sa.String(36), sa.ForeignKey("telegram_channels.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_delivery_id", sa.String(36), sa.ForeignKey("delivery_tasks.id", ondelete="SET NULL")),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(80)),
        sa.Column("telegram_message_id", sa.BigInteger()),
    )
    op.create_index("ix_test_deliveries_creator_created", "test_deliveries", ["workspace_id", "created_by_user_id", "created_at"])
    op.create_index("ix_test_deliveries_channel_started", "test_deliveries", ["channel_id", "started_at"])


def downgrade():
    op.drop_table("test_deliveries")

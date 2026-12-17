"""Store encrypted workspace X credentials and per-workspace collector cursors.

Revision ID: 20261005_0008
Revises: 20261005_0007
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "20261005_0008"
down_revision: str | Sequence[str] | None = "20261005_0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "workspace_x_credentials",
        sa.Column("workspace_id", sa.String(length=36), nullable=False),
        sa.Column("encrypted_token", sa.Text(), nullable=False),
        sa.Column("token_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("workspace_id"),
        sa.UniqueConstraint("token_fingerprint"),
    )
    op.add_column("workspace_x_sources", sa.Column("stream_rule_id", sa.String(length=64), nullable=True))
    op.add_column("workspace_x_sources", sa.Column("last_seen_post_id", sa.String(length=32), nullable=True))
    op.execute("""
        UPDATE workspace_x_sources
        SET last_seen_post_id = (
            SELECT x_sources.last_seen_post_id
            FROM x_sources
            WHERE x_sources.id = workspace_x_sources.x_source_id
        )
    """)
    # The production branch historically demoted operators here. The merged
    # upgrade preserves existing roles; already migrated production roles stay as-is.


def downgrade() -> None:
    op.drop_column("workspace_x_sources", "last_seen_post_id")
    op.drop_column("workspace_x_sources", "stream_rule_id")
    op.drop_table("workspace_x_credentials")

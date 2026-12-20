"""Preserve existing rows and add video filtering, link health and repost identity."""
import sqlalchemy as sa
from alembic import op

revision = "20261217_0022"
down_revision = "20261018_0021"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("subscriptions", sa.Column(
        "require_video", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))
    op.add_column("workspace_x_sources", sa.Column("collection_issue", sa.String(32)))
    op.add_column("workspace_x_sources", sa.Column("collection_issue_since", sa.DateTime(timezone=True)))
    op.add_column("x_posts", sa.Column("repost_original_id", sa.String(32)))
    op.add_column("x_posts", sa.Column("content_restricted", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index("ix_x_posts_source_repost", "x_posts", ["x_source_id", "repost_original_id"])


def downgrade():
    op.drop_index("ix_x_posts_source_repost", table_name="x_posts")
    op.drop_column("x_posts", "content_restricted")
    op.drop_column("x_posts", "repost_original_id")
    op.drop_column("workspace_x_sources", "collection_issue_since")
    op.drop_column("workspace_x_sources", "collection_issue")
    op.drop_column("subscriptions", "require_video")

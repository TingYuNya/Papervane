"""Preserve verified attachment URLs without changing original post text."""
from alembic import op
import sqlalchemy as sa

revision = "20261016_0019"
down_revision = "20261016_0018"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("x_posts", sa.Column("media_short_urls", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("x_posts", "media_short_urls")

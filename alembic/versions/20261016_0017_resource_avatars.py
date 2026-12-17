"""Optional verified upstream avatar references; no network/backfill."""
from alembic import op
import sqlalchemy as sa
revision = "20261016_0017"
down_revision = "20261016_0016"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("telegram_channels", sa.Column("avatar_file_id", sa.String(512), nullable=True))
    op.add_column("x_sources", sa.Column("profile_image_url", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("x_sources", "profile_image_url")
    op.drop_column("telegram_channels", "avatar_file_id")

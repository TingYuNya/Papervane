"""Optional photo requirement for subscription input filtering."""
from alembic import op
import sqlalchemy as sa
revision = "20261016_0016"
down_revision = "20261016_0015"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("subscriptions", sa.Column("require_image", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("subscriptions", "require_image")

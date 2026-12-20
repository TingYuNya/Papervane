"""Keep subscription activation and Telegram retry windows independent of edits."""
from alembic import op
import sqlalchemy as sa

revision = "20261220_0025"
down_revision = "20261220_0024"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("subscriptions", sa.Column("activated_at", sa.DateTime(timezone=True)))
    op.add_column("telegram_channels", sa.Column("publish_retry_at", sa.DateTime(timezone=True)))


def downgrade():
    op.drop_column("telegram_channels", "publish_retry_at")
    op.drop_column("subscriptions", "activated_at")

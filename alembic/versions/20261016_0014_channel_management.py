"""Channel preferences, disconnect fencing and actual successful delivery time."""
from alembic import op
import sqlalchemy as sa

revision = '20261016_0014'
down_revision = '20261016_0013'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('telegram_channels', sa.Column('template_layout', sa.String(16), nullable=True))
    op.add_column('telegram_channels', sa.Column('alert_recipient_user_ids', sa.JSON(), nullable=True))
    op.add_column('telegram_channels', sa.Column('disconnected_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('delivery_tasks', sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column('delivery_tasks', 'sent_at')
    op.drop_column('telegram_channels', 'disconnected_at')
    op.drop_column('telegram_channels', 'alert_recipient_user_ids')
    op.drop_column('telegram_channels', 'template_layout')

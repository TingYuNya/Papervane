"""Add workspace settings and snapshot delivery template layout."""
from alembic import op
import sqlalchemy as sa

revision = "20261015_0007"
down_revision = "20260826_0006"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("workspaces", sa.Column("timezone", sa.String(64), nullable=False, server_default="Asia/Shanghai"))
    op.add_column("workspaces", sa.Column("template_layout", sa.String(16), nullable=False, server_default="auto"))
    op.add_column("delivery_tasks", sa.Column("template_layout", sa.String(16), nullable=False, server_default="auto"))


def downgrade():
    op.drop_column("delivery_tasks", "template_layout")
    op.drop_column("workspaces", "template_layout")
    op.drop_column("workspaces", "timezone")

"""Cache official X usage independently for each read-only endpoint."""
from alembic import op
import sqlalchemy as sa

revision = "20261016_0012"
down_revision = "20261016_0011"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("x_usage_cache",
        sa.Column("kind", sa.String(16), primary_key=True),
        sa.Column("data", sa.JSON()),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("fetched_at", sa.DateTime(timezone=True)),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("claim_token", sa.String(36)),
        sa.Column("lease_until", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(40)))


def downgrade():
    op.drop_table("x_usage_cache")

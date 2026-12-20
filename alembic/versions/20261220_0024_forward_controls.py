"""Add delegated grants, durable forwarding cooldowns and public capture flags."""
import sqlalchemy as sa
from alembic import op

revision = "20261220_0024"
down_revision = "20261217_0023"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "forward_keys",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("client_request_id", sa.String(36), nullable=False, unique=True),
        sa.Column("parent_key_id", sa.String(36)),
        sa.Column("created_by_user_id", sa.String(36), sa.ForeignKey("telegram_users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("duration_days", sa.Integer()),
        sa.Column("redeem_before", sa.DateTime(timezone=True)),
        sa.Column("redeemed_by_user_id", sa.String(36), sa.ForeignKey("telegram_users.id", ondelete="SET NULL")),
        sa.Column("redeemed_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_by_user_id", sa.String(36), sa.ForeignKey("telegram_users.id", ondelete="SET NULL")),
    )
    op.create_index("ix_forward_keys_parent_key_id", "forward_keys", ["parent_key_id"])
    op.create_index("ix_forward_keys_redeemed_by_user_id", "forward_keys", ["redeemed_by_user_id"])
    op.create_table(
        "forward_cooldowns",
        sa.Column("subject", sa.String(48), primary_key=True),
        sa.Column("reserved_by", sa.String(80), nullable=False),
        sa.Column("next_allowed_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.add_column("x_posts", sa.Column("capture_required", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade():
    op.drop_column("x_posts", "capture_required")
    op.drop_table("forward_cooldowns")
    op.drop_table("forward_keys")

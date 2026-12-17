"""Add single-use workspace invitations without changing existing memberships."""
from alembic import op
import sqlalchemy as sa

revision = "20261017_0020"
down_revision = "20261016_0019"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("workspace_invitations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("client_request_id", sa.String(36), nullable=False),
        sa.Column("created_by_user_id", sa.String(36), sa.ForeignKey("telegram_users.id", ondelete="SET NULL")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("accepted_by_user_id", sa.String(36), sa.ForeignKey("telegram_users.id", ondelete="SET NULL")),
        sa.Column("accepted_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("workspace_id", "client_request_id", name="uq_workspace_invitation_request"))
    op.create_index("ix_workspace_invitations_workspace_id", "workspace_invitations", ["workspace_id"])


def downgrade():
    op.drop_table("workspace_invitations")

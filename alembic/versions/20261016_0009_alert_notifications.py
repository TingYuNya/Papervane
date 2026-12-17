"""Persist operational alert episodes and one-shot notification attempts."""
from alembic import op
import sqlalchemy as sa

revision = "20261016_0009"
down_revision = "20261015_0008"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("alert_scan_states",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("last_scan_at", sa.DateTime(timezone=True)),
        sa.Column("last_scan_status", sa.String(16), nullable=False))
    op.execute("INSERT INTO alert_scan_states (id, last_scan_status) VALUES (1, 'never')")
    op.create_table("operational_alerts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("fingerprint", sa.String(255), nullable=False, unique=True),
        sa.Column("code", sa.String(40), nullable=False),
        sa.Column("channel_title", sa.String(255)),
        sa.Column("episode", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("resolution", sa.String(40)),
        sa.Column("first_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True)))
    op.create_table("alert_notifications",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("alert_id", sa.String(36), sa.ForeignKey("operational_alerts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("episode", sa.Integer(), nullable=False),
        sa.Column("phase", sa.String(16), nullable=False),
        sa.Column("recipient_user_id", sa.String(36), sa.ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("resolution", sa.String(40)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(40)),
        sa.Column("telegram_message_id", sa.BigInteger()),
        sa.UniqueConstraint("alert_id", "episode", "phase", "recipient_user_id", name="uq_alert_notification_transition_recipient"))
    op.create_index("ix_alert_notifications_status_created", "alert_notifications", ["status", "created_at"])


def downgrade():
    op.drop_table("alert_notifications")
    op.drop_table("operational_alerts")
    op.drop_table("alert_scan_states")

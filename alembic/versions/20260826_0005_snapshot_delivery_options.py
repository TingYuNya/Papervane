"""snapshot delivery options

Revision ID: 20260826_0005
Revises: 20260826_0004
Create Date: 2026-08-26 19:20:00
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "20260826_0005"
down_revision: str | Sequence[str] | None = "20260826_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "delivery_tasks",
        sa.Column("include_images", sa.Boolean(), server_default="true", nullable=False),
    )
    op.execute(sa.text("""
        UPDATE delivery_tasks
        SET include_images = COALESCE(
            (SELECT subscriptions.include_images
             FROM subscriptions
             WHERE subscriptions.id = delivery_tasks.subscription_id),
            true
        )
    """))


def downgrade() -> None:
    op.drop_column("delivery_tasks", "include_images")

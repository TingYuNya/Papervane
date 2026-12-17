"""add delivery review fields

Revision ID: 20260826_0006
Revises: 20260826_0005
Create Date: 2026-08-26 21:25:00
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "20260826_0006"
down_revision: str | Sequence[str] | None = "20260826_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("delivery_tasks") as batch_op:
        batch_op.add_column(sa.Column("previous_telegram_message_id", sa.BigInteger(), nullable=True))
        batch_op.add_column(sa.Column("reviewed_by_user_id", sa.String(length=36), nullable=True))
        batch_op.add_column(sa.Column("review_action", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.create_foreign_key(
            "fk_delivery_tasks_reviewed_by_user_id_telegram_users",
            "telegram_users",
            ["reviewed_by_user_id"],
            ["id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    with op.batch_alter_table("delivery_tasks") as batch_op:
        batch_op.drop_constraint(
            "fk_delivery_tasks_reviewed_by_user_id_telegram_users",
            type_="foreignkey",
        )
        batch_op.drop_column("reviewed_at")
        batch_op.drop_column("review_action")
        batch_op.drop_column("reviewed_by_user_id")
        batch_op.drop_column("previous_telegram_message_id")

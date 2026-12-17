"""Mark demo login sessions separately from Telegram identity.

Revision ID: 20261005_0007
Revises: 20260826_0006
"""
from collections.abc import Sequence

from alembic import op
import sqlalchemy as sa


revision: str = "20261005_0007"
down_revision: str | Sequence[str] | None = "20260826_0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("web_sessions", sa.Column("is_demo", sa.Boolean(), server_default=sa.false(), nullable=False))


def downgrade() -> None:
    op.drop_column("web_sessions", "is_demo")

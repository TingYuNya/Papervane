"""Allow anonymous historical creators and persist deletion confirmations."""
from alembic import op
import sqlalchemy as sa

revision = "20261016_0010"
down_revision = "20261016_0009"
branch_labels = None
depends_on = None


def change_creator(table, nullable, ondelete):
    foreign_key = next(fk for fk in sa.inspect(op.get_bind()).get_foreign_keys(table)
                       if fk["constrained_columns"] == ["created_by_user_id"])
    name = foreign_key["name"] or f"fk_{table}_created_by_user_id_telegram_users"
    with op.batch_alter_table(table, naming_convention={"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}) as batch:
        batch.drop_constraint(name, type_="foreignkey")
        batch.alter_column("created_by_user_id", existing_type=sa.String(36), nullable=nullable)
        batch.create_foreign_key(name, "telegram_users", ["created_by_user_id"], ["id"], ondelete=ondelete)


def upgrade():
    for table in ("workspace_x_sources", "subscriptions"):
        change_creator(table, True, "SET NULL")
    op.create_table("data_deletion_requests",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("telegram_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("scope_digest", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))
    op.create_index("ix_data_deletion_requests_user_id", "data_deletion_requests", ["user_id"])


def downgrade():
    for table in ("workspace_x_sources", "subscriptions"):
        if op.get_bind().execute(sa.text(f"SELECT 1 FROM {table} WHERE created_by_user_id IS NULL LIMIT 1")).first():
            raise RuntimeError("Cannot downgrade after creator anonymization")
    op.drop_table("data_deletion_requests")
    for table in ("workspace_x_sources", "subscriptions"):
        change_creator(table, False, "RESTRICT")

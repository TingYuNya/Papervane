"""Keep legacy content quarantined. Never infer its provenance from today's credential."""
import sqlalchemy as sa

from alembic import op

revision = "20261221_0026"
down_revision = "20261220_0025"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "public_provider_cooldowns",
        sa.Column("scope", sa.String(64), primary_key=True),
        sa.Column("until_ms", sa.BigInteger(), nullable=False),
        sa.Column("strikes", sa.Integer(), nullable=False),
        sa.Column("probe_until_ms", sa.BigInteger(), nullable=False),
    )
    op.add_column("workspace_x_credentials", sa.Column("epoch", sa.String(36), nullable=False, server_default=""))
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE workspace_x_credentials SET epoch = lower(hex(randomblob(16)))")
    else:
        op.execute("UPDATE workspace_x_credentials SET epoch = gen_random_uuid()::text")
    op.create_table(
        "x_post_variants",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("post_id", sa.String(36), sa.ForeignKey("x_posts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("workspace_id", sa.String(36), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("link_id", sa.String(36), nullable=False),
        sa.Column("epoch", sa.String(36), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("media_data", sa.JSON(), nullable=False),
        sa.Column("media_short_urls", sa.JSON()),
        sa.Column("is_reply", sa.Boolean(), nullable=False),
        sa.Column("is_quote", sa.Boolean(), nullable=False),
        sa.Column("capture_required", sa.Boolean(), nullable=False),
        sa.UniqueConstraint("post_id", "workspace_id", "link_id", "epoch", name="uq_post_variant_scope"),
    )
    # Inline nullable REFERENCES works on SQLite without rebuilding a live queue.
    op.execute("ALTER TABLE delivery_tasks ADD COLUMN variant_id VARCHAR(36) REFERENCES x_post_variants(id)")
    for table in ("delivery_tasks", "test_deliveries"):
        op.add_column(table, sa.Column("receipt_parts", sa.JSON()))
    for table in ("x_posts", "delivery_tasks"):
        op.add_column(table, sa.Column("content_verified", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.execute("""UPDATE delivery_tasks SET status='uncertain', next_attempt_at=NULL,
        last_error_code='delivery_result_uncertain' WHERE status='processing'
        OR (status='queued' AND (telegram_message_id IS NOT NULL OR previous_telegram_message_id IS NOT NULL
                               OR sent_at IS NOT NULL))""")
    op.execute("""UPDATE delivery_tasks SET status='skipped', next_attempt_at=NULL,
        last_error_code='legacy_content_unverified' WHERE status='queued'""")
    op.execute("""UPDATE test_deliveries SET status='expired', error_code='test_delivery_revoked'
        WHERE status='prepared'""")
    op.execute("""UPDATE test_deliveries SET status='uncertain', error_code='test_delivery_interrupted'
        WHERE status='sending'""")


def downgrade():
    # Empty installations can roll back. Old readers cannot interpret scoped
    # content, cooldowns or partial receipts, even on previously queued rows.
    bind = op.get_bind()
    for name in ("delivery_tasks", "test_deliveries", "x_post_variants",
                 "workspace_x_credentials", "public_provider_cooldowns"):
        if bind.scalar(sa.select(sa.literal(1)).select_from(sa.table(name)).limit(1)):
            raise RuntimeError("请停止收发并从升级前备份在隔离库恢复，核对回执后再启用。")
    op.drop_column("delivery_tasks", "variant_id")
    for table in ("delivery_tasks", "test_deliveries"):
        op.drop_column(table, "receipt_parts")
    for table in ("x_posts", "delivery_tasks"):
        op.drop_column(table, "content_verified")
    op.drop_column("workspace_x_credentials", "epoch")
    op.drop_table("x_post_variants")
    op.drop_table("public_provider_cooldowns")

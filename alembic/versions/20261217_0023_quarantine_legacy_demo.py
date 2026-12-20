"""Separate legacy demo identities without assigning their data to either login."""
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "20261217_0023"
down_revision = "20261217_0022"
branch_labels = None
depends_on = None

QUARANTINE_BASE = 2**62


def upgrade():
    db = op.get_bind()
    if db.dialect.name == "postgresql":
        db.execute(sa.text(
            "LOCK TABLE telegram_users, web_sessions, audit_logs IN SHARE ROW EXCLUSIVE MODE"
        ))
    # A revoked demo session is still evidence, as is a login audit record
    # from a branch without the session marker. Never infer identity by name.
    users = db.execute(sa.text("""
        SELECT id, telegram_id, is_platform_admin FROM telegram_users
        WHERE (telegram_id <= 0 AND is_platform_admin IS TRUE)
           OR (telegram_id > 0 AND id IN (
                SELECT user_id FROM web_sessions WHERE is_demo IS TRUE
                UNION SELECT actor_user_id FROM audit_logs WHERE action = 'auth.demo.login'
           ))
    """)).all()
    if any(user.is_platform_admin for user in users):
        raise RuntimeError(
            "演示记录关联平台所有者。请先离线备份并核实真实所有者，"
            "将平台权限移交给独立的真实账号，撤销演示账号的平台权限后再迁移。"
        )
    for user in users:
        if user.telegram_id >= QUARANTINE_BASE or db.scalar(sa.text(
            "SELECT 1 FROM telegram_users WHERE telegram_id = :reserved"
        ), {"reserved": -QUARANTINE_BASE - user.telegram_id}):
            raise RuntimeError("旧演示用户编号超出隔离范围或发生冲突，请先离线备份并核对用户归属后再迁移。")

    # The original ID is recoverable offline. All UUIDs, ownership records,
    # resources and audit history stay linked to the quarantined account.
    now = datetime.now(timezone.utc)
    # Use SQLAlchemy's UTC-aware binding on PostgreSQL, and its native SQLite
    # formatter instead of relying on the deprecated sqlite3 datetime adapter.
    def dated(sql):
        return sa.text(sql).bindparams(sa.bindparam("now", type_=sa.DateTime(timezone=True)))

    for user in users:
        params = {"uid": user.id, "reserved": -QUARANTINE_BASE - user.telegram_id, "now": now}
        db.execute(sa.text(
            "UPDATE telegram_users SET telegram_id = :reserved WHERE id = :uid"
        ), params)
        db.execute(dated(
            "UPDATE web_sessions SET revoked_at = :now WHERE user_id = :uid AND revoked_at IS NULL"
        ), params)
        db.execute(dated("""
            UPDATE channel_binding_requests SET expires_at = :now
            WHERE requested_by_user_id = :uid AND completed_at IS NULL AND expires_at > :now
        """), params)
        db.execute(dated("""
            UPDATE workspace_invitations SET revoked_at = :now
            WHERE created_by_user_id = :uid AND accepted_at IS NULL AND revoked_at IS NULL
        """), params)
        db.execute(dated("""
            UPDATE workspace_creation_codes SET revoked_at = :now
            WHERE created_by_user_id = :uid AND revoked_at IS NULL
        """), params)


def downgrade():
    # Real accounts may now use the original positive IDs. Do not relink
    # users or re-enable revoked credentials when rolling back the schema.
    pass

"""Explicit, local first-owner provisioning. Never called by login or service startup."""
from __future__ import annotations

import sys

from pydantic import Field, ValidationError
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from apps.api.app.auth.service import add_audit_log, ensure_personal_workspace, formal_workspace, is_formal_user
from apps.api.app.config import Settings
from apps.api.app.db import (
    ChannelBindingRequest, Database, TelegramUser, WebSession, Workspace, WorkspaceMember, WorkspaceRole,
)
from apps.api.app.db.models import utc_now
from apps.api.app.privacy import lock_database


class BootstrapSettings(Settings):
    # Do not fall back to the default development database on a typo.
    database_url: str = Field(min_length=1, repr=False)
    papervane_owner_telegram_id: str = Field(default="", repr=False)


class BootstrapError(ValueError):
    pass


def owner_id(settings: BootstrapSettings) -> int:
    raw = settings.papervane_owner_telegram_id
    if (not 1 <= len(raw) <= 16 or not raw.isascii() or not raw.isdecimal()
            or raw.startswith("0") or int(raw) >= 2**52):
        raise BootstrapError("请将 PAPERVANE_OWNER_TELEGRAM_ID 设为本人的 Telegram 数字用户 ID。")
    if settings.demo_auth_enabled or int(raw) == settings.demo_telegram_user_id:
        raise BootstrapError("请关闭演示登录，并使用不同于演示账户的 Telegram 用户 ID。")
    return int(raw)


def bootstrap_owner(db: Session, settings: BootstrapSettings) -> bool:
    """Run inside a fresh transaction. The caller commits all changes together."""
    telegram_id = owner_id(settings)
    lock_database(db)
    if db.scalar(select(TelegramUser.id).where(
        TelegramUser.native_platform_admin.is_(True), TelegramUser.telegram_id != telegram_id,
    ).limit(1)):
        raise BootstrapError("已有其他平台所有者，初始化不能新增或替换所有者。")

    user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == telegram_id))
    if user is None:
        user = TelegramUser(telegram_id=telegram_id, first_name="平台所有者")
        db.add(user)
        db.flush()
    elif not is_formal_user(db, user):
        raise BootstrapError("该用户曾用于演示登录，请使用独立的真实 Telegram 账户。")

    # A previous owner may have intentionally transferred the personal space.
    # An existing platform owner can already access every workspace.
    if user.native_platform_admin and db.scalar(select(Workspace.id).where(formal_workspace()).limit(1)):
        return False
    workspace_id = db.scalar(select(WorkspaceMember.workspace_id).join(Workspace).where(
        WorkspaceMember.user_id == user.id, WorkspaceMember.role == WorkspaceRole.owner,
        formal_workspace(),
    ).limit(1))
    if not workspace_id:
        if db.scalar(select(Workspace.id).where(Workspace.personal_owner_user_id == user.id)):
            raise BootstrapError("个人空间所有权记录不一致，请先核对成员与所有权。")
        workspace_id = ensure_personal_workspace(db, user).id
    if not user.native_platform_admin:
        # No existing login or channel selection should inherit the new privileges.
        now = utc_now()
        db.execute(update(WebSession).where(
            WebSession.user_id == user.id, WebSession.revoked_at.is_(None),
        ).values(revoked_at=now))
        db.execute(update(ChannelBindingRequest).where(
            ChannelBindingRequest.requested_by_user_id == user.id,
            ChannelBindingRequest.completed_at.is_(None), ChannelBindingRequest.expires_at > now,
        ).values(expires_at=now))
        user.is_platform_admin = True
    add_audit_log(db, action="platform.owner_bootstrapped", actor_user_id=None, workspace_id=workspace_id,
                  target_type="telegram_user", target_id=user.id)
    return True


def main(argv: list[str] | None = None) -> int:
    if (sys.argv[1:] if argv is None else argv) != ["--confirm"]:
        print("请核对本地 .env 中的数据库和所有者用户 ID，确认后使用 --confirm 执行初始化。", file=sys.stderr)
        return 2
    try:
        settings = BootstrapSettings()
        owner_id(settings)
        database = Database(settings.database_url)
        try:
            with database.session_factory.begin() as db:
                changed = bootstrap_owner(db, settings)
        finally:
            database.dispose()
    except BootstrapError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except ValidationError:
        print("配置无效，请检查 DATABASE_URL 和服务环境变量。", file=sys.stderr)
        return 1
    except Exception:
        # Driver and validation errors may include a database URL, credentials or SQL parameters.
        print("初始化未完成，请检查数据库连接、迁移状态及写入权限后重试。", file=sys.stderr)
        return 1
    print("平台所有者和工作空间已初始化。" if changed else "平台所有者和工作空间已就绪，未重复创建。")
    print("请清除 PAPERVANE_OWNER_TELEGRAM_ID 并使用 Telegram 重新登录。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

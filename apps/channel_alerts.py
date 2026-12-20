"""Shared channel alert scope and recipient qualification."""
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from apps.api.app.db import (ChannelAuthorization, ChannelStatus, ChannelVerificationStatus, TelegramChannel,
    TelegramUser, WorkspaceMember, WorkspaceRole)
from apps.bot.console_ui import clean

CHANNEL_ALERT_CODES = frozenset({'queue_overdue', 'channel_failures', 'source_invalid', 'channel_permission_lost'})


def channel_recipients(db, channel_id, *, only_user_id=None):
    return db.scalars(select(TelegramUser).join(
        ChannelAuthorization, ChannelAuthorization.telegram_user_id == TelegramUser.id,
    ).join(TelegramChannel, TelegramChannel.id == ChannelAuthorization.channel_id).join(
        WorkspaceMember, (WorkspaceMember.workspace_id == TelegramChannel.workspace_id)
        & (WorkspaceMember.user_id == TelegramUser.id),
    ).where(
        TelegramChannel.id == channel_id,
        *([TelegramUser.id == only_user_id] if only_user_id is not None else []),
        WorkspaceMember.role.in_([WorkspaceRole.owner, WorkspaceRole.admin]),
        ChannelAuthorization.telegram_role.in_(['creator', 'administrator']),
        ChannelAuthorization.verification_status.in_([
            ChannelVerificationStatus.verified, ChannelVerificationStatus.permission_lost]),
    )).all()


def alert_channel_id(alert):
    prefix = alert.code + ':'
    return alert.fingerprint[len(prefix):] if alert.code in CHANNEL_ALERT_CODES and alert.fingerprint.startswith(prefix) else None


def channel_notice_scope(channel):
    """Match the space picker and rule labels, even with duplicate names."""
    return (
        f"空间：{clean(channel.workspace.name, 30)} · {clean(channel.workspace_id[:8], 8)}\n"
        f"频道：{clean(channel.id[:8], 8)} · {clean(channel.title)}"
    )


@dataclass(frozen=True)
class PermissionNotice:
    channel_id: str
    workspace_id: str
    user_id: str
    telegram_id: int
    status: ChannelStatus
    disconnected_at: datetime | None


def permission_notices(db, channel):
    db.flush()
    chosen = channel.alert_recipient_user_ids
    return [
        PermissionNotice(channel.id, channel.workspace_id, user.id, user.telegram_id,
                         channel.status, channel.disconnected_at)
        for user in channel_recipients(db, channel.id)
        if user.telegram_id > 0 and (chosen is None or user.id in chosen)
    ]


def permission_message(db, notice):
    """Check the recipient again after earlier sends, and omit stale channel names."""
    channel = db.get(TelegramChannel, notice.channel_id)
    if (channel is None or channel.workspace_id != notice.workspace_id or channel.status != notice.status
            or channel.disconnected_at != notice.disconnected_at or notice.telegram_id <= 0
            or (channel.alert_recipient_user_ids is not None and notice.user_id not in channel.alert_recipient_user_ids)):
        return None
    recipients = channel_recipients(db, channel.id, only_user_id=notice.user_id)
    if not any(user.telegram_id == notice.telegram_id for user in recipients):
        return None
    if channel.status == ChannelStatus.permission_lost and not channel.bot_can_post:
        return (f"机器人的频道发布权限已丢失，相关规则已暂停。\n{channel_notice_scope(channel)}\n"
                "请在 Telegram 频道管理中重新授予机器人发布消息权限。")
    if channel.status == ChannelStatus.active and channel.bot_can_post:
        return (f"机器人的频道发布权限已恢复，规则不会自动恢复。\n{channel_notice_scope(channel)}\n"
                "请点「工作空间」→「切换空间」，按编号选择上方空间。\n"
                "再点「转发规则」→「按频道」，核对频道编号和规则后再恢复。")
    return None

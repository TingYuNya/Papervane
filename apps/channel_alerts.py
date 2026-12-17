"""Shared channel alert scope and recipient qualification."""
from sqlalchemy import select
from apps.api.app.db import (ChannelAuthorization, ChannelVerificationStatus, TelegramChannel,
    TelegramUser, WorkspaceMember, WorkspaceRole)

CHANNEL_ALERT_CODES = frozenset({'queue_overdue', 'channel_failures', 'source_invalid', 'channel_permission_lost'})


def channel_recipients(db, channel_id):
    return db.scalars(select(TelegramUser).join(
        ChannelAuthorization, ChannelAuthorization.telegram_user_id == TelegramUser.id,
    ).join(TelegramChannel, TelegramChannel.id == ChannelAuthorization.channel_id).join(
        WorkspaceMember, (WorkspaceMember.workspace_id == TelegramChannel.workspace_id)
        & (WorkspaceMember.user_id == TelegramUser.id),
    ).where(
        TelegramChannel.id == channel_id,
        WorkspaceMember.role.in_([WorkspaceRole.owner, WorkspaceRole.admin]),
        ChannelAuthorization.telegram_role.in_(['creator', 'administrator']),
        ChannelAuthorization.verification_status.in_([
            ChannelVerificationStatus.verified, ChannelVerificationStatus.permission_lost]),
    )).all()


def alert_channel_id(alert):
    prefix = alert.code + ':'
    return alert.fingerprint[len(prefix):] if alert.code in CHANNEL_ALERT_CODES and alert.fingerprint.startswith(prefix) else None

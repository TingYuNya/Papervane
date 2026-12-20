"""Account erasure with a lock-protected, freshly evaluated deletion scope."""
import secrets
import hashlib
import json
from datetime import timedelta

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.orm import Session

from apps.channel_alerts import CHANNEL_ALERT_CODES

from .auth.session import hash_session_token, normalized_utc
from .db import Base, ForwardCooldown, ForwardKey
from .db.models import (AlertNotification, AuditLog, ChannelAuthorization, ChannelBindingRequest,
    DataDeletionRequest, DeliveryTask, OperationalAlert, Subscription, TelegramChannel, TelegramUser,
    TestDelivery, WebSession, Workspace, WorkspaceInvitation, WorkspaceCreationCode, WorkspaceCodeRedemption, WorkspaceMember, WorkspaceRole, WorkspaceXSource, WorkspaceXCredential, utc_now)


class DeletionError(ValueError):
    def __init__(self, message, status_code=409):
        super().__init__(message)
        self.status_code = status_code


def lock_database(db: Session):
    # Called before authentication reads: SQLite must not upgrade a stale read snapshot.
    if db.bind.dialect.name == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
    elif db.bind.dialect.name == "postgresql":
        db.execute(text("SET LOCAL lock_timeout = '5s'"))
        names = ", ".join('"' + name + '"' for name in sorted(Base.metadata.tables))
        db.execute(text(f"LOCK TABLE {names} IN ACCESS EXCLUSIVE MODE"))
    else:
        raise DeletionError("当前数据库不支持安全数据删除", 503)


def _private_alerts(workspaces, channels):
    keys = [f"{code}:{channel}" for channel in channels for code in CHANNEL_ALERT_CODES]
    keys.extend(f"x_authentication_rejected:workspace:{workspace_id}" for workspace_id in workspaces)
    return select(OperationalAlert.id).where(OperationalAlert.fingerprint.in_(keys))


def scope(db, user_id):
    memberships = list(db.scalars(select(WorkspaceMember).where(WorkspaceMember.user_id == user_id)))
    owned = set(db.scalars(select(Workspace.id).where(Workspace.personal_owner_user_id == user_id)))
    owned.update(m.workspace_id for m in memberships if m.role == WorkspaceRole.owner)
    shared_owned = set(db.scalars(select(WorkspaceMember.workspace_id).where(
        WorkspaceMember.workspace_id.in_(owned), WorkspaceMember.user_id != user_id)))
    shared_owned.update(db.scalars(select(Workspace.id).where(
        Workspace.id.in_(owned), Workspace.personal_owner_user_id.is_not(None), Workspace.personal_owner_user_id != user_id)))
    private = owned - shared_owned
    shared = {m.workspace_id for m in memberships} - private
    channels = list(db.scalars(select(TelegramChannel.id).where(TelegramChannel.workspace_id.in_(private))))
    tests = or_(TestDelivery.created_by_user_id == user_id, TestDelivery.workspace_id.in_(private))
    def count(model, condition):
        return db.scalar(select(func.count()).select_from(model).where(condition))
    summary = dict(owned_workspaces=len(private), shared_workspaces=len(shared), channels=len(channels),
        subscriptions=count(Subscription, Subscription.workspace_id.in_(private)),
        deliveries=count(DeliveryTask, DeliveryTask.workspace_id.in_(private)),
        test_deliveries=count(TestDelivery, tests), sessions=count(WebSession, WebSession.user_id == user_id))
    blockers = []
    user = db.get(TelegramUser, user_id)
    if user is not None and user.is_platform_admin:
        blockers.append(dict(code="platform_owner", message="平台所有者不能自行注销，请由平台运维处理所有权交接"))
    if shared_owned:
        blockers.append(dict(code="shared_owner", message="你仍是共享工作空间的所有者，请先完成所有权交接"))
    if count(DeliveryTask, (DeliveryTask.workspace_id.in_(private)) & (DeliveryTask.status == "processing")):
        blockers.append(dict(code="delivery_unresolved", message="私有工作空间存在处理中投递，请等待发送结束"))
    if count(TestDelivery, tests & (TestDelivery.status == "sending")):
        blockers.append(dict(code="test_unresolved", message="存在发送中的测试，请等待发送结束"))
    private_alerts = _private_alerts(private, channels)
    notifications = or_(AlertNotification.recipient_user_id == user_id, AlertNotification.alert_id.in_(private_alerts))
    if count(AlertNotification, notifications & (AlertNotification.status == "sending")):
        blockers.append(dict(code="notification_unresolved", message="个人或私有空间告警正在发送，请等待发送结束"))
    uncertain = (count(DeliveryTask, DeliveryTask.workspace_id.in_(private) & (DeliveryTask.status == "uncertain"))
                 + count(TestDelivery, tests & (TestDelivery.status == "uncertain"))
                 + count(AlertNotification, notifications & (AlertNotification.status == "uncertain")))
    warnings = ([dict(code="uncertain_results", message=f"有 {uncertain} 条发送结果未确定。删除后无法在本系统核对，不会重发或撤回消息。")]
                if uncertain else [])
    digest_data = dict(private=sorted(private), channels=sorted(channels), summary=summary, uncertain=uncertain,
                       memberships=sorted((m.workspace_id, m.role.value) for m in memberships))
    digest = hashlib.sha256(json.dumps(digest_data, sort_keys=True).encode()).hexdigest()
    return private, channels, tests, summary, blockers, warnings, digest


def prepare(db, user):
    _, _, _, summary, blockers, warnings, digest = scope(db, user.id)
    token = secrets.token_urlsafe(24)
    expires_at = utc_now() + timedelta(minutes=5)
    db.execute(delete(DataDeletionRequest).where(DataDeletionRequest.user_id == user.id))
    db.add(DataDeletionRequest(user_id=user.id, token_hash=hash_session_token(token), scope_digest=digest, expires_at=expires_at))
    db.flush()
    return dict(token=token, expires_at=expires_at, summary=summary, blockers=blockers, warnings=warnings)


def erase(db, user, token, confirmation, acknowledge_uncertain=False):
    if confirmation != "删除我的数据":
        raise DeletionError("请输入完整确认文字：删除我的数据", 400)
    request = db.scalar(select(DataDeletionRequest).where(DataDeletionRequest.user_id == user.id,
        DataDeletionRequest.token_hash == hash_session_token(token)))
    if request is None or normalized_utc(request.expires_at) <= utc_now():
        raise DeletionError("删除确认已失效，请重新预览", 400)
    private, channels, tests, _, blockers, warnings, digest = scope(db, user.id)
    if blockers:
        raise DeletionError("；".join(item["message"] for item in blockers))
    if request.scope_digest != digest:
        raise DeletionError("删除范围已变化，请重新预览")
    if warnings and acknowledge_uncertain is not True:
        raise DeletionError("请明确确认放弃结果未知记录的核对，再执行删除", 400)
    user_id = user.id
    references = {"telegram_user": [user_id], "user": [user_id], "workspace": list(private)}
    for model, kind, condition in (
        (WebSession, "web_session", WebSession.user_id == user_id),
        (WorkspaceMember, "workspace_member", or_(WorkspaceMember.user_id == user_id, WorkspaceMember.workspace_id.in_(private))),
        (WorkspaceInvitation, "workspace_invitation", or_(WorkspaceInvitation.created_by_user_id == user_id,
            WorkspaceInvitation.accepted_by_user_id == user_id, WorkspaceInvitation.workspace_id.in_(private))),
        (WorkspaceCodeRedemption, "workspace_code_redemption", or_(WorkspaceCodeRedemption.user_id == user_id,
            WorkspaceCodeRedemption.workspace_id.in_(private))),
        (WorkspaceCreationCode, "workspace_creation_code", WorkspaceCreationCode.created_by_user_id == user_id),
        (TestDelivery, "test_delivery", tests),
        (ChannelBindingRequest, "channel_binding_request", or_(ChannelBindingRequest.requested_by_user_id == user_id, ChannelBindingRequest.workspace_id.in_(private))),
        (TelegramChannel, "telegram_channel", TelegramChannel.id.in_(channels)),
        (Subscription, "subscription", Subscription.workspace_id.in_(private)),
        (WorkspaceXSource, "workspace_x_source", WorkspaceXSource.workspace_id.in_(private)),
        (DeliveryTask, "delivery_task", DeliveryTask.workspace_id.in_(private)),
    ):
        references[kind] = list(db.scalars(select(model.id).where(condition)))
    audit_conditions = [AuditLog.actor_user_id == user_id, AuditLog.workspace_id.in_(private)]
    audit_conditions.extend((AuditLog.target_type == kind) & AuditLog.target_id.in_(ids) for kind, ids in references.items())
    db.execute(delete(AuditLog).where(or_(*audit_conditions)))
    db.execute(delete(ForwardCooldown).where(
        ForwardCooldown.subject.in_(["user:" + user_id, "routes:" + user_id, *("workspace:" + wid for wid in private)])))
    # A redeemed key must stay spent after erasure, even on SQLite imports
    # without foreign-key enforcement. Remove only the deleted actor's links.
    for field in (ForwardKey.created_by_user_id, ForwardKey.redeemed_by_user_id, ForwardKey.revoked_by_user_id):
        db.execute(update(ForwardKey).where(field == user_id).values({field: None}))
    alert_ids = list(db.scalars(_private_alerts(private, channels)))
    db.execute(delete(AlertNotification).where(or_(AlertNotification.recipient_user_id == user_id, AlertNotification.alert_id.in_(alert_ids))))
    db.execute(delete(OperationalAlert).where(OperationalAlert.id.in_(alert_ids)))
    db.execute(delete(TestDelivery).where(tests))
    db.execute(update(TestDelivery).where(TestDelivery.source_delivery_id.in_(references["delivery_task"])).values(source_delivery_id=None))
    db.execute(update(DeliveryTask).where(DeliveryTask.reviewed_by_user_id == user_id).values(reviewed_by_user_id=None))
    db.execute(delete(DeliveryTask).where(DeliveryTask.workspace_id.in_(private)))
    for model in (Subscription, WorkspaceXSource):
        db.execute(delete(model).where(model.workspace_id.in_(private)))
        db.execute(update(model).where(model.created_by_user_id == user_id).values(created_by_user_id=None))
    db.execute(delete(ChannelAuthorization).where(or_(ChannelAuthorization.telegram_user_id == user_id, ChannelAuthorization.channel_id.in_(channels))))
    db.execute(delete(ChannelBindingRequest).where(or_(ChannelBindingRequest.requested_by_user_id == user_id, ChannelBindingRequest.workspace_id.in_(private))))
    db.execute(delete(TelegramChannel).where(TelegramChannel.id.in_(channels)))
    for channel in db.scalars(select(TelegramChannel).where(TelegramChannel.alert_recipient_user_ids.is_not(None))):
        if isinstance(channel.alert_recipient_user_ids, list) and user_id in channel.alert_recipient_user_ids:
            channel.alert_recipient_user_ids = [value for value in channel.alert_recipient_user_ids if value != user_id]
    db.flush()
    db.execute(delete(WorkspaceInvitation).where(WorkspaceInvitation.workspace_id.in_(private)))
    db.execute(update(WorkspaceInvitation).where(WorkspaceInvitation.created_by_user_id == user_id).values(created_by_user_id=None))
    db.execute(update(WorkspaceInvitation).where(WorkspaceInvitation.accepted_by_user_id == user_id).values(accepted_by_user_id=None))
    db.execute(delete(WorkspaceMember).where(or_(WorkspaceMember.user_id == user_id, WorkspaceMember.workspace_id.in_(private))))
    db.execute(delete(WorkspaceXCredential).where(WorkspaceXCredential.workspace_id.in_(private)))
    db.execute(update(WorkspaceCodeRedemption).where(WorkspaceCodeRedemption.workspace_id.in_(private)).values(workspace_id=None))
    db.execute(update(WorkspaceCodeRedemption).where(WorkspaceCodeRedemption.user_id == user_id).values(user_id=None))
    db.execute(update(WorkspaceCreationCode).where(WorkspaceCreationCode.created_by_user_id == user_id).values(created_by_user_id=None))
    db.execute(delete(Workspace).where(Workspace.id.in_(private)))
    db.execute(delete(WebSession).where(WebSession.user_id == user_id))
    db.execute(delete(DataDeletionRequest).where(DataDeletionRequest.user_id == user_id))
    db.execute(delete(TelegramUser).where(TelegramUser.id == user_id))

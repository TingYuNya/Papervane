"""One-use platform administrator grants. Mutations own a fresh session's transaction."""
from __future__ import annotations

import re
import secrets
from contextlib import contextmanager
from datetime import timedelta
from uuid import UUID

from sqlalchemy import func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from apps.api.app.auth.service import add_audit_log, is_formal_user
from apps.api.app.auth.session import hash_session_token, normalized_utc
from apps.api.app.db import (
    AuditLog,
    ChannelBindingRequest,
    DeliveryTask,
    DeliveryTaskStatus,
    ForwardKey,
    Subscription,
    TelegramUser,
    WebSession,
    Workspace,
    WorkspaceCreationCode,
    WorkspaceInvitation,
    WorkspaceMember,
    WorkspaceRole,
)
from apps.api.app.db.models import active_admin_grant, utc_now

KEY_PREFIX = "pvadmin_"
_BOUND = KEY_PREFIX + "user."
_KEY = re.compile(KEY_PREFIX + r"(?:user\.)?[A-Za-z0-9_-]{43}")
_FAILED = "platform.key.invalid"
_TARGET = "forward_key"


class ForwardKeyError(ValueError):
    """Safe to show in a private chat. Never include the supplied key."""


@contextmanager
def _mutation(db: Session):
    # Concurrent inserts beneath a branch being revoked must not escape the
    # recursive update. Serialize the rare key writes without blocking readers.
    try:
        dialect = db.get_bind().dialect.name
        if dialect == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        elif dialect == "postgresql":
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("LOCK TABLE forward_keys IN SHARE ROW EXCLUSIVE MODE"))
        else:
            raise ForwardKeyError("当前数据库不支持安全发放私钥。")
        yield
        db.commit()
        db.expire_all()
    except SQLAlchemyError:
        db.rollback()
        raise ForwardKeyError("未能确认私钥操作结果，请先刷新权限和私钥记录。") from None
    except ForwardKeyError:
        db.rollback()
        raise


def _utc(value):
    return normalized_utc(value) if value is not None else None


def _state(key, now):
    if key.revoked_at is not None:
        return "revoked"
    if key.redeemed_at is None:
        return "pending" if key.redeem_before and _utc(key.redeem_before) > now else "expired"
    if key.redeemed_by_user_id and (key.expires_at is None or _utc(key.expires_at) > now):
        return "active"
    return "expired"


def _record(key, now, telegram_id=None):
    return {
        "id": key.id, "created_at": _utc(key.created_at), "created_by_user_id": key.created_by_user_id,
        "duration_days": key.duration_days, "redeem_before": _utc(key.redeem_before),
        "redeemed_at": _utc(key.redeemed_at), "redeemed_by_user_id": key.redeemed_by_user_id,
        "redeemed_by_telegram_id": telegram_id, "expires_at": _utc(key.expires_at),
        "revoked_at": _utc(key.revoked_at), "status": _state(key, now),
    }


def _actor(db, user_id):
    user = db.get(TelegramUser, user_id, populate_existing=True)
    if not is_formal_user(db, user):
        raise ForwardKeyError("请使用正式 Telegram 账号重新登录。")
    return user


def _grant(db, user_id, now):
    return db.scalar(select(ForwardKey).where(active_admin_grant(user_id, now))
                     .execution_options(populate_existing=True))


def _issuer(db, actor_id, now):
    if _actor(db, actor_id).native_platform_admin:
        return None
    grant = _grant(db, actor_id, now)
    if grant is None:
        raise ForwardKeyError("仅当前平台管理员可管理私钥。")
    return grant


def forward_status(db: Session, user_id: str) -> dict:
    user = _actor(db, user_id)
    grant = _grant(db, user.id, utc_now())
    return {"admin": user.native_platform_admin or grant is not None, "native": user.native_platform_admin,
            "expires_at": _utc(grant.expires_at) if grant and not user.native_platform_admin else None}


def _descendants(root_id):
    tree = select(ForwardKey.id).where(ForwardKey.parent_key_id == root_id).cte(recursive=True)
    tree = tree.union(select(ForwardKey.id).join(tree, ForwardKey.parent_key_id == tree.c.id))
    return select(tree.c.id)


def _manageable(grant):
    query = select(ForwardKey, TelegramUser.telegram_id).outerjoin(
        TelegramUser, TelegramUser.id == ForwardKey.redeemed_by_user_id,
    ).execution_options(populate_existing=True)
    if grant is not None:
        query = query.where(ForwardKey.id.in_(_descendants(grant.id)))
    return query


def list_keys(db: Session, actor_id: str, offset: int = 0, limit: int = 6) -> dict:
    if type(offset) is not int or not 0 <= offset < 2**63 or type(limit) is not int or not 1 <= limit <= 100:
        raise ForwardKeyError("分页位置有误，请重新打开私钥列表。")
    now = utc_now()
    query = _manageable(_issuer(db, actor_id, now)).order_by(ForwardKey.created_at.desc(), ForwardKey.id.desc())
    rows = db.execute(query.offset(offset).limit(limit + 1)).all()
    return {"items": [_record(key, now, tid) for key, tid in rows[:limit]], "has_more": len(rows) > limit}


def _digest(raw: str, recipient: int | None) -> str:
    # Domain separation preserves old bearer keys. A targeted digest never
    # stores a pending recipient's ID or embeds it in the copyable secret.
    return hash_session_token(f"{raw}:{recipient}" if raw.startswith(_BOUND) else raw)


def create_key(db: Session, actor_id: str, days: int | None, request_id: str, *,
               recipient: int | None = None, expected_grant: str | None = None) -> dict:
    if recipient is not None and (type(recipient) is not int or not 0 < recipient < 2**52):
        raise ForwardKeyError("请填写领取人的 Telegram 数字 ID。")
    if days is not None and (type(days) is not int or days not in (1, 7, 30, 90)):
        raise ForwardKeyError("请选择 1、7、30、90 天或永久权限。")
    try:
        request_id = str(UUID(str(request_id)))
    except ValueError:
        raise ForwardKeyError("请求编号无效，请重新申请。") from None
    with _mutation(db):
        now = utc_now()
        parent = _issuer(db, actor_id, now)
        if expected_grant is not None and expected_grant != (parent.id if parent else "native"):
            raise ForwardKeyError("管理员授权已变化，请重新打开私钥管理。")
        if recipient is not None and db.get(TelegramUser, actor_id).telegram_id == recipient:
            raise ForwardKeyError("不能给自己发放管理员私钥。")
        deadline = now + timedelta(days=7)
        if parent and parent.expires_at is not None:
            if days is None:
                raise ForwardKeyError("临时管理员不能发放永久私钥。")
            deadline = min(deadline, _utc(parent.expires_at))
        parent_id = parent.id if parent else None
        previous = db.scalar(select(ForwardKey).where(ForwardKey.client_request_id == request_id)
                             .execution_options(populate_existing=True))
        if previous:
            if (previous.created_by_user_id != actor_id or previous.parent_key_id != parent_id
                    or previous.duration_days != days):
                raise ForwardKeyError("请求编号已使用，请重新核对。")
            return {"code": None, "record": _record(previous, now)}
        raw = (_BOUND if recipient is not None else KEY_PREFIX) + secrets.token_urlsafe(32)
        key = ForwardKey(created_by_user_id=actor_id, parent_key_id=parent_id, created_at=now,
                         token_hash=_digest(raw, recipient), duration_days=days, redeem_before=deadline,
                         client_request_id=request_id)
        db.add(key)
        db.flush()
        add_audit_log(db, action="platform.key.created", actor_user_id=actor_id,
                      target_type=_TARGET, target_id=key.id)
        return {"code": raw, "record": _record(key, now)}


def _invalidate(db, user_ids, now):
    db.execute(update(WebSession).where(
        WebSession.user_id.in_(user_ids), WebSession.revoked_at.is_(None),
    ).values(revoked_at=now).execution_options(synchronize_session=False))
    db.execute(update(ChannelBindingRequest).where(
        ChannelBindingRequest.requested_by_user_id.in_(user_ids),
        ChannelBindingRequest.completed_at.is_(None), ChannelBindingRequest.expires_at > now,
    ).values(expires_at=now).execution_options(synchronize_session=False))


def _resume_waiting_posts(db, user_id):
    # Keep the last reservation intact in case the grant is revoked immediately.
    rules = select(Subscription.id).join(Workspace, Workspace.id == Subscription.workspace_id).where(
        func.coalesce(Subscription.created_by_user_id, Workspace.personal_owner_user_id) == user_id,
    )
    db.execute(update(DeliveryTask).where(
        DeliveryTask.subscription_id.in_(rules), DeliveryTask.status == DeliveryTaskStatus.queued,
        DeliveryTask.last_error_code == "forward_cooldown", DeliveryTask.telegram_message_id.is_(None),
    ).values(next_attempt_at=None, last_error_code=None).execution_options(synchronize_session=False))


def _claim(db, user, raw, now):
    if not isinstance(raw, str) or len(raw) > 128 or not _KEY.fullmatch(raw.strip()):
        return None
    # The session factory retains objects across commits. Re-read the locked
    # state even if the caller previously displayed this key as pending.
    key = db.scalar(select(ForwardKey).where(ForwardKey.token_hash == _digest(raw.strip(), user.telegram_id))
                    .execution_options(populate_existing=True))
    if not key or _state(key, now) != "pending" or key.created_by_user_id in (None, user.id):
        return None
    creator = db.get(TelegramUser, key.created_by_user_id, populate_existing=True)
    if not is_formal_user(db, creator):
        return None
    expiry = now + timedelta(days=key.duration_days) if key.duration_days is not None else None
    if key.parent_key_id:
        parent = _grant(db, creator.id, now)
        if not parent or parent.id != key.parent_key_id:
            return None
        if parent.expires_at is not None:
            if expiry is None:
                return None
            expiry = min(expiry, _utc(parent.expires_at))
    elif not creator.native_platform_admin:
        return None
    key.redeemed_by_user_id = user.id
    key.redeemed_at = now
    key.expires_at = expiry
    _invalidate(db, [user.id], now)
    _resume_waiting_posts(db, user.id)
    add_audit_log(db, action="platform.key.redeemed", actor_user_id=user.id, target_type=_TARGET, target_id=key.id)
    return _record(key, now, user.telegram_id)


def redeem_key(db: Session, actor_id: str, raw: str) -> dict:
    with _mutation(db):
        now = utc_now()
        user = _actor(db, actor_id)
        if user.native_platform_admin or _grant(db, actor_id, now):
            raise ForwardKeyError("你已有平台管理员权限，不能重复兑换。")
        if db.scalar(select(AuditLog.id).where(
            AuditLog.actor_user_id == actor_id, AuditLog.action == _FAILED,
            AuditLog.created_at > now - timedelta(minutes=10),
        ).offset(4).limit(1)):
            raise ForwardKeyError("尝试次数过多，请 10 分钟后重试。")
        result = _claim(db, user, raw, now)
        if result is None:
            db.add(AuditLog(actor_user_id=actor_id, action=_FAILED, created_at=now))
    # Commit the attempt before reporting failure, even across bot restarts.
    if result is None:
        raise ForwardKeyError("私钥无效、已使用或已失效，请核对或联系发放人。")
    return result


def revoke_key(db: Session, actor_id: str, key_id: str, expected_status: str | None = None) -> dict:
    with _mutation(db):
        now = utc_now()
        query = _manageable(_issuer(db, actor_id, now)).where(ForwardKey.id == key_id)
        row = db.execute(query).one_or_none()
        if row is None:
            raise ForwardKeyError("私钥不存在或你无权撤销，请刷新列表。")
        key, tid = row
        status = _state(key, now)
        if expected_status is not None and status != expected_status:
            raise ForwardKeyError("私钥状态已变化，请刷新列表并重新确认。")
        if status == "revoked":
            return _record(key, now, tid)
        branch = (ForwardKey.id == key.id) | ForwardKey.id.in_(_descendants(key.id))
        active_users = select(ForwardKey.redeemed_by_user_id).where(
            branch, ForwardKey.revoked_at.is_(None), ForwardKey.redeemed_by_user_id.is_not(None),
            ForwardKey.expires_at.is_(None) | (ForwardKey.expires_at > now),
        )
        _invalidate(db, active_users, now)
        # Invalidate outstanding delegated authority before the active subtree
        # disappears. Preserve invitations backed by an independent workspace role.
        db.execute(update(WorkspaceCreationCode).where(
            WorkspaceCreationCode.created_by_user_id.in_(active_users),
            WorkspaceCreationCode.revoked_at.is_(None), WorkspaceCreationCode.expires_at > now,
            WorkspaceCreationCode.used_count < WorkspaceCreationCode.max_uses,
        ).values(revoked_at=now).execution_options(synchronize_session=False))
        independently_managed = select(WorkspaceMember.id).where(
            WorkspaceMember.workspace_id == WorkspaceInvitation.workspace_id,
            WorkspaceMember.user_id == WorkspaceInvitation.created_by_user_id,
            WorkspaceMember.role.in_([WorkspaceRole.owner, WorkspaceRole.admin]),
        ).exists()
        db.execute(update(WorkspaceInvitation).where(
            WorkspaceInvitation.created_by_user_id.in_(active_users), ~independently_managed,
            WorkspaceInvitation.accepted_at.is_(None), WorkspaceInvitation.revoked_at.is_(None),
            WorkspaceInvitation.expires_at > now,
        ).values(revoked_at=now).execution_options(synchronize_session=False))
        db.execute(update(ForwardKey).where(branch, ForwardKey.revoked_at.is_(None)).values(
            revoked_at=now, revoked_by_user_id=actor_id,
        ).execution_options(synchronize_session=False))
        add_audit_log(db, action="platform.key.revoked", actor_user_id=actor_id, target_type=_TARGET, target_id=key.id)
        db.refresh(key)
        return _record(key, now, tid)

import json
from hashlib import sha256
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from apps.alerts import operational_alerts
from apps.platform_policy import PolicyUnavailable, lock_policy, policy_snapshot

from ..auth.origin import require_allowed_origin
from ..auth.session import get_current_session, get_current_user, normalized_utc
from ..db import (
    AuditLog,
    DeliveryTask,
    DeliveryTaskStatus,
    PlatformPolicy,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    TelegramUser,
    Workspace,
    WorkspaceMember,
    WorkspaceRole,
    XSource,
    get_db,
)
from .deliveries import ERROR_MESSAGES

router = APIRouter(prefix="/api/v1/admin", tags=["platform administration"])


@router.get("/overview")
def overview(user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    if not user.is_platform_admin:
        raise HTTPException(403, "当前账号没有平台运营权限")
    counts = {name: db.scalar(select(func.count()).select_from(model)) for name, model in (
        ("users", TelegramUser), ("workspaces", Workspace), ("channels", TelegramChannel),
        ("subscriptions", Subscription), ("x_sources", XSource))}
    deliveries = {state.value: 0 for state in DeliveryTaskStatus}
    for state, count in db.execute(select(DeliveryTask.status, func.count()).group_by(DeliveryTask.status)):
        deliveries[state.value] = count
    errors = db.execute(select(DeliveryTask, TelegramChannel.title).join(TelegramChannel).where(
        DeliveryTask.status.in_([DeliveryTaskStatus.failed, DeliveryTaskStatus.uncertain])
    ).order_by(DeliveryTask.updated_at.desc(), DeliveryTask.id).limit(20)).all()
    logs = db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc(), AuditLog.id).limit(20)).all()
    return {
        "counts": counts, "deliveries": deliveries,
        "oldest_queued_at": db.scalar(select(func.min(DeliveryTask.created_at)).where(DeliveryTask.status == DeliveryTaskStatus.queued)),
        "recent_errors": [{"id": task.id, "workspace_id": task.workspace_id, "channel_title": title,
                           "status": task.status.value,
                           "error_code": task.last_error_code if task.last_error_code in ERROR_MESSAGES else None,
                           "updated_at": task.updated_at} for task, title in errors],
        "audit_logs": [{"id": item.id, "workspace_id": item.workspace_id, "actor_user_id": item.actor_user_id,
                        "action": item.action, "target_type": item.target_type, "target_id": item.target_id,
                        "created_at": item.created_at} for item in logs],
        "telemetry": {"stream": "not_instrumented", "api_usage": "not_instrumented"},
    }


@router.get("/telemetry")
def telemetry(request: Request, user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    if not user.is_platform_admin:
        raise HTTPException(403, "当前账号没有平台运营权限")
    snapshot = request.app.state.telemetry.snapshot()
    snapshot['alerts'] = operational_alerts(db, snapshot, credential_settings=request.app.state.settings)
    return snapshot


@router.get("/alert-notifications")
def alert_notifications(request: Request, user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    if not user.is_platform_admin:
        raise HTTPException(403, "当前账号没有平台运营权限")
    from apps.api.app.db import AlertNotification, AlertScanState, OperationalAlert
    from apps.notifications.service import configuration_status

    settings = request.app.state.settings
    recipients = settings.alert_recipient_ids
    state = db.get(AlertScanState, 1)
    rows = db.execute(select(AlertNotification, OperationalAlert, TelegramUser).join(
        OperationalAlert, OperationalAlert.id == AlertNotification.alert_id).join(
        TelegramUser, TelegramUser.id == AlertNotification.recipient_user_id).order_by(
        AlertNotification.created_at.desc(), AlertNotification.id).limit(21)).all()
    return {
        "enabled": settings.operational_alerts_enabled,
        "configuration_status": configuration_status(settings),
        "configured_recipient_count": len(recipients),
        "eligible_recipient_count": db.scalar(select(func.count()).select_from(TelegramUser).where(
            TelegramUser.is_platform_admin.is_(True), TelegramUser.telegram_id.in_(recipients))),
        "last_scan_at": normalized_utc(state.last_scan_at) if state and state.last_scan_at else None,
        "last_scan_status": state.last_scan_status if state else "never",
        "active_count": db.scalar(select(func.count()).select_from(OperationalAlert).where(OperationalAlert.active.is_(True))),
        "items": [{"id": item.id, "code": alert.code, "channel_title": alert.channel_title,
            "phase": item.phase, "resolution": item.resolution, "status": item.status,
            "recipient_name": recipient.first_name, "created_at": normalized_utc(item.created_at),
            "finished_at": normalized_utc(item.finished_at) if item.finished_at else None, "error_code": item.error_code} for item, alert, recipient in rows[:20]],
        "truncated": len(rows) > 20,
    }


class PolicyUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_version: int = Field(strict=True, ge=1, le=2147483646)
    active_subscription_limit: int = Field(strict=True, ge=0, le=2147483647)
    x_daily_request_limit: int = Field(strict=True, ge=0, le=2147483647)


class PauseRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    target_type: Literal['channel', 'workspace']
    target_id: str = Field(min_length=1, max_length=36)
    confirmed: StrictBool
    expected_owner_user_id: str | None = Field(default=None, min_length=1, max_length=36)
    expected_active_subscriptions: int | None = Field(default=None, ge=0, le=2147483647)
    expected_pause_version: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')


def platform_user(db, user_id):
    current = db.get(TelegramUser, user_id, populate_existing=True)
    if current is None or not current.is_platform_admin:
        raise HTTPException(403, '当前账号没有平台运营权限')
    return current


@router.get('/policy')
def get_policy(user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    platform_user(db, user.id)
    policy = db.get(PlatformPolicy, 1)
    if policy is None:
        raise HTTPException(503, '平台策略尚未初始化，请完成数据库迁移')
    return policy_snapshot(db, policy)


@router.patch('/policy', dependencies=[Depends(require_allowed_origin)])
def update_policy(payload: PolicyUpdate, request: Request, user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    user_id = user.id
    db.rollback()
    try:
        policy = lock_policy(db)
        context = get_current_session(request, db)
        if context.user.id != user_id:
            raise HTTPException(401, '会话已过期')
        platform_user(db, user_id)
        if policy.version != payload.expected_version:
            raise HTTPException(409, '策略已被其他管理员修改，请刷新后重试')
        policy.active_subscription_limit = payload.active_subscription_limit
        policy.x_daily_request_limit = payload.x_daily_request_limit
        policy.version += 1
        from ..db.models import utc_now
        policy.updated_at = utc_now()
        db.add(AuditLog(actor_user_id=user_id, action=f'platform.policy.update.v{policy.version}.active_{policy.active_subscription_limit}.requests_{policy.x_daily_request_limit}',
                        target_type='platform_policy', target_id='1'))
        db.commit()
        return policy_snapshot(db, policy)
    except (PolicyUnavailable, SQLAlchemyError) as exc:
        db.rollback()
        raise HTTPException(503, '平台策略暂不可用，请刷新后重试') from exc


@router.get('/control-targets')
def control_targets(query: str = Query(default='', max_length=120), limit: int = Query(default=50, ge=1, le=100),
                    user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    platform_user(db, user.id)
    escaped = query.strip().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    pattern = '%' + escaped + '%'
    channel_match = TelegramChannel.id == query.strip()
    space_match = Workspace.id == query.strip()
    channels = db.execute(select(TelegramChannel, Workspace.name).join(Workspace).where(
        channel_match | TelegramChannel.title.ilike(pattern, escape='\\') | Workspace.name.ilike(pattern, escape='\\'))
        .order_by(channel_match.desc(), TelegramChannel.title, TelegramChannel.id).limit(limit + 1)).all()
    workspaces = list(db.scalars(select(Workspace).where(space_match | Workspace.name.ilike(pattern, escape='\\'))
                                 .order_by(space_match.desc(), Workspace.name, Workspace.id).limit(limit + 1)))

    def counts(field, ids):
        return dict(db.execute(select(field, func.count()).where(
            Subscription.status == SubscriptionStatus.active, field.in_(ids)
        ).group_by(field)).all()) if ids else {}

    by_channel = counts(Subscription.channel_id, [c.id for c, _ in channels[:limit]])
    by_space = counts(Subscription.workspace_id, [w.id for w in workspaces[:limit]])
    return dict(channels=[dict(id=c.id, title=c.title, workspace_id=c.workspace_id, workspace_name=name,
                               active_subscriptions=by_channel.get(c.id, 0)) for c, name in channels[:limit]],
                workspaces=[dict(id=w.id, name=w.name, active_subscriptions=by_space.get(w.id, 0))
                            for w in workspaces[:limit]],
                truncated=len(channels) > limit or len(workspaces) > limit)


def _active_rules(target_type, target_id):
    field = Subscription.channel_id if target_type == 'channel' else Subscription.workspace_id
    return (field == target_id) & (Subscription.status == SubscriptionStatus.active)


def _pause_state(db, target_type, target_id, *, lock=False):
    channel = target_type == 'channel'
    target = db.get(TelegramChannel if channel else Workspace, target_id, with_for_update=lock)
    if target is None:
        raise HTTPException(404, '控制目标不存在')
    if channel:
        item = {"id": target.id, "title": target.title, "workspace_id": target.workspace_id,
                "workspace_name": target.workspace.name}
    else:
        owners = select(WorkspaceMember.user_id).where(
            WorkspaceMember.workspace_id == target.id, WorkspaceMember.role == WorkspaceRole.owner
        ).order_by(WorkspaceMember.user_id)
        item = {"id": target.id, "name": target.name, "owner_user_ids": list(db.scalars(owners))}

    # Generate a version only for the selected target. Equal counts can hide swaps or edits.
    version = sha256(json.dumps(item, sort_keys=True).encode())
    rows = select(Subscription.id, Subscription.updated_at).where(
        _active_rules(target_type, target_id)
    ).order_by(Subscription.id)
    if lock:
        rows = rows.with_for_update()
    count = 0
    for rule_id, stamp in db.execute(rows.execution_options(yield_per=500)):
        version.update(json.dumps([rule_id, normalized_utc(stamp).isoformat()]).encode())
        count += 1
    return dict(item, active_subscriptions=count, pause_version=version.hexdigest())


@router.get('/control-targets/{target_type}/{target_id}')
def control_target(target_type: Literal['channel', 'workspace'], target_id: str, response: Response,
                   user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    platform_user(db, user.id)
    response.headers['Cache-Control'] = 'no-store'
    return _pause_state(db, target_type, target_id)


@router.post('/pause-subscriptions', dependencies=[Depends(require_allowed_origin)])
def pause_subscriptions(payload: PauseRequest, request: Request, user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    if not payload.confirmed:
        raise HTTPException(400, '请明确确认暂停目标规则')
    user_id = user.id
    db.rollback()
    try:
        lock_policy(db)
        context = get_current_session(request, db)
        if context.user.id != user_id:
            raise HTTPException(401, '会话已过期')
        platform_user(db, user_id)
        target = _pause_state(db, payload.target_type, payload.target_id, lock=True)
        if payload.expected_owner_user_id:
            if payload.target_type != 'workspace':
                raise HTTPException(422, '所有者确认只适用于工作空间')
            if payload.expected_owner_user_id not in target['owner_user_ids']:
                raise HTTPException(409, '该用户已不是此空间的所有者，请重新查询')
        if (payload.expected_active_subscriptions is not None
                and target['active_subscriptions'] != payload.expected_active_subscriptions):
            raise HTTPException(409, '启用规则数量已变化，请重新核对后再暂停')
        if payload.expected_pause_version is not None and target['pause_version'] != payload.expected_pause_version:
            raise HTTPException(409, '暂停目标或启用规则已变化，请重新核对后再暂停')
        affected = db.execute(update(Subscription).where(_active_rules(payload.target_type, payload.target_id))
                              .values(status=SubscriptionStatus.paused)).rowcount
        if affected != target['active_subscriptions']:
            db.rollback()
            raise HTTPException(409, '启用规则已变化，请重新核对后再暂停')
        db.add(AuditLog(actor_user_id=user_id, workspace_id=target.get('workspace_id', payload.target_id),
                        action=f'platform.subscriptions.pause.count_{affected}',
                        target_type='telegram_channel' if payload.target_type == 'channel' else 'workspace', target_id=payload.target_id))
        db.commit()
        return dict(paused_count=affected,target_type=payload.target_type,target_id=payload.target_id)
    except (PolicyUnavailable, SQLAlchemyError) as exc:
        db.rollback()
        raise HTTPException(503, '平台控制暂不可用，请刷新状态后重试') from exc

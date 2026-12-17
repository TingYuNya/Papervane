from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from apps.alerts import operational_alerts

from ..auth.session import get_current_user, get_current_session, normalized_utc
from ..db import AuditLog, DeliveryTask, DeliveryTaskStatus, Subscription, TelegramChannel, TelegramUser, Workspace, XSource, get_db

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


from typing import Literal
from fastapi import Query
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from ..auth.origin import require_allowed_origin
from ..db import PlatformPolicy, SubscriptionStatus
from apps.platform_policy import PolicyUnavailable, active_count, lock_policy, policy_snapshot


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
    channels = db.execute(select(TelegramChannel, Workspace.name).join(Workspace).where(
        TelegramChannel.title.ilike(pattern, escape='\\') | Workspace.name.ilike(pattern, escape='\\'))
        .order_by(TelegramChannel.title, TelegramChannel.id).limit(limit+1)).all()
    workspaces = list(db.scalars(select(Workspace).where(Workspace.name.ilike(pattern, escape='\\'))
                                .order_by(Workspace.name, Workspace.id).limit(limit+1)))
    def count(condition):
        return db.scalar(select(func.count()).select_from(Subscription).where(Subscription.status == SubscriptionStatus.active, condition))
    return dict(channels=[dict(id=c.id,title=c.title,workspace_id=c.workspace_id,workspace_name=name,
                              active_subscriptions=count(Subscription.channel_id==c.id)) for c,name in channels[:limit]],
                workspaces=[dict(id=w.id,name=w.name,active_subscriptions=count(Subscription.workspace_id==w.id)) for w in workspaces[:limit]],
                truncated=len(channels)>limit or len(workspaces)>limit)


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
        target = db.get(TelegramChannel if payload.target_type == 'channel' else Workspace, payload.target_id)
        if target is None:
            raise HTTPException(404, '控制目标不存在')
        if payload.expected_owner_user_id:
            from ..db import WorkspaceMember, WorkspaceRole
            if payload.target_type != 'workspace':
                raise HTTPException(422, '所有者确认只适用于工作空间')
            owner = db.scalar(select(WorkspaceMember.id).where(WorkspaceMember.workspace_id == target.id,
                WorkspaceMember.user_id == payload.expected_owner_user_id, WorkspaceMember.role == WorkspaceRole.owner))
            if owner is None:
                raise HTTPException(409, '该用户已不是此空间的所有者，请重新查询')
        condition = Subscription.channel_id == target.id if payload.target_type == 'channel' else Subscription.workspace_id == target.id
        affected = db.execute(update(Subscription).where(condition, Subscription.status == SubscriptionStatus.active)
                              .values(status=SubscriptionStatus.paused)).rowcount
        db.add(AuditLog(actor_user_id=user_id, workspace_id=target.workspace_id if payload.target_type == 'channel' else target.id,
                        action=f'platform.subscriptions.pause.count_{affected}',
                        target_type='telegram_channel' if payload.target_type == 'channel' else 'workspace', target_id=target.id))
        db.commit()
        return dict(paused_count=affected,target_type=payload.target_type,target_id=payload.target_id)
    except (PolicyUnavailable, SQLAlchemyError) as exc:
        db.rollback()
        raise HTTPException(503, '平台控制暂不可用，请刷新状态后重试') from exc

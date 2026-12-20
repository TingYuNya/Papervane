from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from ..auth.session import WorkspaceAccess, get_current_session, require_workspace_member
from ..db import DeliveryTask, DeliveryTaskStatus, Workspace, WorkspaceXCredential, get_db
from .deliveries import delivery_query, delivery_response, delivery_scope

router = APIRouter(prefix='/api/v1/workspaces/{workspace_id}/overview', tags=['workspace overview'])


def utc_now():
    return datetime.now(timezone.utc)


@router.get('')
def workspace_overview(request: Request, response: Response,
                       access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db)):
    response.headers['Cache-Control'] = 'no-store'
    workspace_id, user_id = access.membership.workspace_id, access.user.id
    timezone_name = db.scalar(select(Workspace.timezone).where(Workspace.id == workspace_id))
    zone = ZoneInfo(timezone_name)
    day = utc_now().astimezone(zone).date()
    start = datetime.combine(day, time.min, zone).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
    scope = delivery_scope(workspace_id)
    summary = db.execute(
        select(
            *[
                func.coalesce(func.sum(case((DeliveryTask.status == state, 1), else_=0)), 0).label(state.value)
                for state in DeliveryTaskStatus
            ],
            func.coalesce(
                func.sum(
                    case(
                        (
                            (DeliveryTask.status == DeliveryTaskStatus.sent)
                            & (DeliveryTask.sent_at >= start)
                            & (DeliveryTask.sent_at < end),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label('sent_today'),
            func.coalesce(
                func.sum(
                    case(
                        (
                            (DeliveryTask.status == DeliveryTaskStatus.sent)
                            & DeliveryTask.sent_at.is_(None),
                            1,
                        ),
                        else_=0,
                    )
                ),
                0,
            ).label('unknown_sent_time'),
        ).where(scope)
    ).one()
    counts = {state.value: int(getattr(summary, state.value) or 0) for state in DeliveryTaskStatus}
    sent_today = int(summary.sent_today or 0)
    unknown_sent_time = int(summary.unknown_sent_time or 0)
    total_deliveries = sum(counts.values())
    if total_deliveries:
        recent = [delivery_response(task) for task in db.scalars(delivery_query().where(scope)
            .order_by(DeliveryTask.created_at.desc(), DeliveryTask.id.desc()).limit(5))]
    else:
        recent = []
    if counts[DeliveryTaskStatus.failed.value] or counts[DeliveryTaskStatus.uncertain.value]:
        attention = [delivery_response(task) for task in db.scalars(delivery_query().where(scope,
            DeliveryTask.status.in_([DeliveryTaskStatus.failed, DeliveryTaskStatus.uncertain]))
            .order_by(DeliveryTask.updated_at.desc(), DeliveryTask.id.desc()).limit(5))]
    else:
        attention = []
    db.rollback()
    snapshot = request.app.state.telemetry.snapshot()
    session = get_current_session(request, db)
    if session.user.id != user_id:
        raise HTTPException(401, "会话已过期")
    require_workspace_member(workspace_id, session.user, db)
    observed_at = datetime.fromisoformat(snapshot['observed_at'])
    services = {}
    for kind in ('collector', 'worker'):
        observed = snapshot[kind]
        state = observed['availability']
        if kind == 'collector' and state in ('fresh', 'stale'):
            instances = observed['instances']
            if any(item.get('workspace_id') for item in instances):
                provider = request.app.state.settings.x_collector_provider
                private_stream = provider == 'x_api' or (
                    provider == 'auto'
                    and db.scalar(select(WorkspaceXCredential.workspace_id).where(
                        WorkspaceXCredential.workspace_id == workspace_id)) is not None
                )
                instances = [item for item in instances
                             if (item.get('workspace_id') == workspace_id if private_stream
                                 else not item.get('workspace_id'))]
            if instances and all(item.get('phase') == 'stopped' for item in instances):
                services[kind] = 'disconnected'
                continue
            if state != 'fresh':
                services[kind] = state
                continue
            if any(item.get('stream_status') == 'connected' and item.get('phase') != 'stopped' for item in instances):
                state = 'connected'
            elif any(
                item.get('collector_mode') == 'polling'
                and item.get('phase') != 'stopped'
                and (
                    not item.get('last_heartbeat_at')
                    or (observed_at - datetime.fromisoformat(item['last_heartbeat_at'])).total_seconds() <= 45
                )
                for item in instances
            ):
                state = 'polling'
            else:
                state = 'disconnected'
        services[kind] = state
    return dict(timezone=timezone_name, day=day.isoformat(), day_start=start, day_end=end,
        sent_today=sent_today, sent_without_time=unknown_sent_time, delivery_counts=counts,
        recent_deliveries=recent, attention_deliveries=attention,
        services=dict(scope='shared_platform_processes', observed_at=snapshot['observed_at'], **services))

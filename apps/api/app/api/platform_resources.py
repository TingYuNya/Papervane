"""Bounded platform resource lookup with explicit public administrative fields."""
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import String, cast, exists, func, or_, select
from sqlalchemy.orm import Session

from ..auth.session import get_current_user
from ..db import (ChannelStatus, Subscription, SubscriptionStatus, TelegramChannel, TelegramUser,
                  Workspace, WorkspaceMember, WorkspaceRole, WorkspaceXSource, XSource, get_db)
from ..db.models import WorkspaceMetricDay
from .admin import platform_user
from apps.delivery_stats import channel_failure_streaks

router = APIRouter(prefix='/api/v1/admin/resources', tags=['platform resources'])
ResourceKind = Literal['users', 'workspaces', 'channels', 'sources', 'subscriptions']


def owner_spaces(user_id):
    return select(WorkspaceMember.workspace_id).where(WorkspaceMember.user_id == user_id,
                                                      WorkspaceMember.role == WorkspaceRole.owner)


@router.get('/{kind}')
def resources(kind: ResourceKind, response: Response, query: str = Query('', max_length=120),
              cursor: str | None = Query(None, min_length=1, max_length=36),
              limit: int = Query(25, ge=1, le=100),
              owner_user_id: str | None = Query(None, min_length=1, max_length=36),
              workspace_id: str | None = Query(None, min_length=1, max_length=36),
              user: TelegramUser = Depends(get_current_user), db: Session = Depends(get_db)):
    platform_user(db, user.id)
    response.headers["Cache-Control"] = "no-store"
    if owner_user_id and kind != 'workspaces':
        raise HTTPException(422, '所有者筛选只适用于工作空间')
    if workspace_id and kind not in {'channels', 'sources', 'subscriptions'}:
        raise HTTPException(422, '工作空间筛选不适用于该资源')
    models = {'users': TelegramUser, 'workspaces': Workspace, 'channels': TelegramChannel,
              'sources': XSource, 'subscriptions': Subscription}
    model = models[kind]
    statement = select(model)
    if kind == 'users':
        fields = [TelegramUser.id, TelegramUser.first_name, TelegramUser.last_name,
                  TelegramUser.username, cast(TelegramUser.telegram_id, String)]
    elif kind == 'workspaces':
        fields = [Workspace.id, Workspace.name]
        if owner_user_id:
            if db.get(TelegramUser, owner_user_id) is None:
                raise HTTPException(404, '用户不存在')
            statement = statement.where(Workspace.id.in_(owner_spaces(owner_user_id)))
    elif kind == 'channels':
        statement = statement.join(Workspace, Workspace.id == TelegramChannel.workspace_id)
        fields = [TelegramChannel.id, TelegramChannel.title, TelegramChannel.username, Workspace.name]
    elif kind == 'sources':
        fields = [XSource.id, XSource.username, XSource.display_name, XSource.x_user_id]
    else:
        statement = statement.join(TelegramChannel, TelegramChannel.id == Subscription.channel_id).join(
            XSource, XSource.id == Subscription.x_source_id).join(Workspace, Workspace.id == Subscription.workspace_id)
        fields = [Subscription.id, TelegramChannel.title, XSource.username, Workspace.name]
    if workspace_id:
        if db.get(Workspace, workspace_id) is None:
            raise HTTPException(404, '工作空间不存在')
        if kind == 'sources':
            statement = statement.where(exists().where(WorkspaceXSource.workspace_id == workspace_id,
                                                       WorkspaceXSource.x_source_id == XSource.id))
        else:
            statement = statement.where(model.workspace_id == workspace_id)
    escaped = query.strip().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    if escaped:
        statement = statement.where(or_(*(field.ilike('%' + escaped + '%', escape='\\') for field in fields)))
    if cursor:
        if db.scalar(statement.where(model.id == cursor)) is None:
            raise HTTPException(404, '分页位置已失效，请从首页重新查询')
        statement = statement.where(model.id > cursor)
    rows = list(db.scalars(statement.order_by(model.id).limit(limit + 1)))
    streaks = channel_failure_streaks(workspace_id=workspace_id).subquery()
    failures = dict(db.execute(select(streaks.c.channel_id, streaks.c.count).where(
        streaks.c.channel_id.in_([row.id for row in rows[:limit]]))).all()) if kind == 'channels' else {}
    day = datetime.now(timezone.utc).date().isoformat()
    def count(entity, *conditions):
        return db.scalar(select(func.count()).select_from(entity).where(*conditions))
    items = []
    for row in rows[:limit]:
        item = {'id': row.id}
        if kind == 'users':
            item.update(name=' '.join(part for part in [row.first_name, row.last_name] if part),
                        username=row.username, telegram_id=str(row.telegram_id),
                        owned_workspaces=count(WorkspaceMember, WorkspaceMember.user_id == row.id,
                                               WorkspaceMember.role == WorkspaceRole.owner))
        elif kind == 'workspaces':
            metric = db.get(WorkspaceMetricDay, (row.id, day, 'sent'))
            item.update(name=row.name, personal=row.personal_owner_user_id is not None,
                        owner_user_ids=list(db.scalars(select(WorkspaceMember.user_id).where(
                            WorkspaceMember.workspace_id == row.id, WorkspaceMember.role == WorkspaceRole.owner))),
                        active_channels=count(TelegramChannel, TelegramChannel.workspace_id == row.id,
                            TelegramChannel.status == ChannelStatus.active, TelegramChannel.bot_can_post.is_(True)),
                        active_subscriptions=count(Subscription, Subscription.workspace_id == row.id,
                                                   Subscription.status == SubscriptionStatus.active),
                        today_sent=metric.count if metric else None)
        elif kind == 'channels':
            item.update(name=row.title, username=row.username, workspace_id=row.workspace_id,
                        workspace_name=row.workspace.name, status=row.status.value,
                        consecutive_failures=failures.get(row.id, 0),
                        active_subscriptions=count(Subscription, Subscription.channel_id == row.id,
                                                   Subscription.status == SubscriptionStatus.active))
        elif kind == 'sources':
            item.update(name=row.display_name, username=row.username, status=row.status.value,
                        workspace_count=count(WorkspaceXSource, WorkspaceXSource.x_source_id == row.id),
                        active_subscriptions=count(Subscription, Subscription.x_source_id == row.id,
                                                   Subscription.status == SubscriptionStatus.active))
        else:
            item.update(name=f'@{row.source.username} → {row.channel.title}', workspace_id=row.workspace_id,
                        workspace_name=row.workspace.name, channel_id=row.channel_id, source_id=row.x_source_id,
                        status=row.status.value)
        items.append(item)
    return {'kind': kind, 'items': items, 'next_cursor': rows[limit - 1].id if len(rows) > limit else None,
            'day_utc': day, 'owner_user_id': owner_user_id, 'workspace_id': workspace_id}

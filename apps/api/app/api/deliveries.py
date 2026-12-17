from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload

from apps.collector.enqueue import DeliveryTaskEnqueuer

from ..auth.origin import require_allowed_origin
from ..auth.service import add_audit_log
from ..auth.session import WorkspaceAccess, require_workspace_member, normalized_utc
from ..db import (
    ChannelStatus,
    DeliveryTask,
    DeliveryTaskStatus,
    SubscriptionStatus,
    TelegramChannel,
    WorkspaceRole,
    Workspace,
    XPost,
    XSource,
    get_db,
)

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}/deliveries", tags=["deliveries"])
MANAGER_ROLES = {WorkspaceRole.owner, WorkspaceRole.admin}
OPERATOR_ROLES = {*MANAGER_ROLES, WorkspaceRole.operator}


MEDIA_ERROR_MESSAGES = {
    "media_timeout": "媒体准备超时",
    "media_url_invalid": "媒体地址不在允许的 X 媒体域名内",
    "media_network_error": "媒体下载网络异常",
    "media_address_invalid": "媒体域名解析到了不允许的网络地址",
    "media_type_invalid": "媒体内容类型或文件签名不符合要求",
    "media_cache_error": "媒体缓存暂时不可用",
    "media_size_invalid": "媒体为空或超过文件及缓存大小限制",
    "media_redirect_invalid": "媒体重定向不符合要求",
    "media_http_error": "媒体服务器拒绝请求或暂时不可用",
    "media_encoding_invalid": "媒体响应使用了不支持的编码",
    "media_length_invalid": "媒体下载不完整或长度不匹配",
}


ERROR_MESSAGES = {
    **MEDIA_ERROR_MESSAGES,
    **{f"{code}_fallback": f"{text}，已降级为文字消息" for code, text in MEDIA_ERROR_MESSAGES.items()},
    "channel_disconnected": "频道已解除连接，待发送任务已取消",
    "source_unfollowed": "已取消关注该 X 来源，待发送任务已取消",
    "channel_not_publishable": "频道当前不具备发布权限",
    "subscription_not_active": "转发规则已暂停或删除",
    "telegram_media_fallback": "媒体发送失败，已降级为文字消息",
    "telegram_network_uncertain": "网络中断，无法确认 Telegram 是否已收到消息",
    "worker_reclaimed_processing_task": "Worker 中断，无法确认处理中的消息是否已发送",
    "delivery_result_uncertain": "投递过程异常，无法确认 Telegram 远端结果",
    "telegram_400": "Telegram 拒绝了消息内容",
    "telegram_403": "Bot 已失去频道发布权限",
    "telegram_429": "Telegram 限流，任务等待重试",
    "telegram_500": "Telegram 服务异常，远端结果无法确认",
    "telegram_502": "Telegram 网关异常，远端结果无法确认",
    "telegram_503": "Telegram 服务暂时不可用，远端结果无法确认",
}


class DeliveryResponse(BaseModel):
    id: str
    status: DeliveryTaskStatus
    channel_id: str
    channel_title: str
    channel_username: str | None
    x_source_id: str
    x_source_username: str
    x_source_display_name: str
    x_post_id: str
    post_text: str
    x_created_at: datetime
    received_at: datetime
    is_reply: bool
    is_quote: bool
    is_repost: bool
    media_count: int
    media: list[dict]
    include_images: bool
    attempt_count: int
    next_attempt_at: datetime | None
    last_error_code: str | None
    error_message: str | None
    telegram_message_id: int | None
    previous_telegram_message_id: int | None
    x_post_url: str
    telegram_message_url: str | None
    sent_at: datetime | None
    enqueued_at: datetime | None
    created_at: datetime
    updated_at: datetime
    review_action: str | None
    reviewed_by_user_id: str | None
    reviewed_at: datetime | None
    can_confirm_sent: bool
    can_retry: bool


class DeliveryReviewRequest(BaseModel):
    action: Literal["confirm_sent", "retry"]
    confirm_original_not_sent: bool = False


class DeliveryPage(BaseModel):
    items: list[DeliveryResponse]
    next_cursor: str | None


def require_operator(access: WorkspaceAccess) -> None:
    if access.membership.role not in OPERATOR_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="当前角色没有处理投递任务的权限")


def get_delivery_or_404(
    db: Session,
    workspace_id: str,
    delivery_id: str,
    *,
    for_update: bool = False,
) -> DeliveryTask:
    query = delivery_query(for_update=for_update).where(
        DeliveryTask.id == delivery_id,
        DeliveryTask.workspace_id == workspace_id,
    )
    if for_update:
        query = query.with_for_update()
    task = db.scalar(query)
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="投递记录不存在")
    return task


def delivery_query(*, for_update: bool = False):
    if for_update:
        return select(DeliveryTask).options(
            selectinload(DeliveryTask.channel),
            selectinload(DeliveryTask.subscription),
            selectinload(DeliveryTask.post).selectinload(XPost.source),
            selectinload(DeliveryTask.post).selectinload(XPost.media),
        )
    post_load = joinedload(DeliveryTask.post)
    return select(DeliveryTask).options(
        joinedload(DeliveryTask.channel),
        joinedload(DeliveryTask.subscription),
        post_load.joinedload(XPost.source),
        post_load.selectinload(XPost.media),
    )


def telegram_message_url(channel: TelegramChannel, message_id: int | None) -> str | None:
    if message_id is None:
        return None
    if channel.username:
        return f"https://t.me/{channel.username}/{message_id}"
    chat_id = str(channel.telegram_chat_id)
    if chat_id.startswith("-100"):
        return f"https://t.me/c/{chat_id[4:]}/{message_id}"
    return None


def delivery_response(task: DeliveryTask) -> DeliveryResponse:
    post = task.post
    source = post.source
    displayed_message_id = task.telegram_message_id or task.previous_telegram_message_id
    subscription_active = task.subscription is not None and task.subscription.status == SubscriptionStatus.active
    channel_active = task.channel.status == ChannelStatus.active and task.channel.bot_can_post
    can_retry = (
        task.status in {DeliveryTaskStatus.failed, DeliveryTaskStatus.uncertain}
        and task.telegram_message_id is None
        and subscription_active
        and channel_active
    )
    return DeliveryResponse(
        id=task.id,
        status=task.status,
        channel_id=task.channel.id,
        channel_title=task.channel.title,
        channel_username=task.channel.username,
        x_source_id=source.id,
        x_source_username=source.username,
        x_source_display_name=source.display_name,
        x_post_id=post.x_post_id,
        post_text=post.text,
        x_created_at=post.x_created_at,
        received_at=post.created_at,
        is_reply=post.is_reply,
        is_quote=post.is_quote,
        is_repost=post.is_repost,
        media_count=len(post.media),
        media=[{"type": item.media_type, "url": item.url, "preview_url": item.preview_image_url or (item.url if item.media_type == "photo" else None), "alt_text": item.alt_text, "width": item.width, "height": item.height} for item in sorted(post.media, key=lambda item: item.position)],
        include_images=task.include_images,
        attempt_count=task.attempt_count,
        next_attempt_at=task.next_attempt_at,
        last_error_code=task.last_error_code,
        error_message=ERROR_MESSAGES.get(task.last_error_code, "投递失败，请查看错误码" if task.last_error_code else None),
        telegram_message_id=task.telegram_message_id,
        previous_telegram_message_id=task.previous_telegram_message_id,
        x_post_url=f"https://x.com/{source.username}/status/{post.x_post_id}",
        telegram_message_url=telegram_message_url(task.channel, displayed_message_id),
        sent_at=normalized_utc(task.sent_at) if task.sent_at else None,
        enqueued_at=task.enqueued_at,
        created_at=task.created_at,
        updated_at=task.updated_at,
        review_action=task.review_action,
        reviewed_by_user_id=task.reviewed_by_user_id,
        reviewed_at=task.reviewed_at,
        can_confirm_sent=task.status == DeliveryTaskStatus.uncertain,
        can_retry=can_retry,
    )


@router.get("", response_model=list[DeliveryResponse])
def list_deliveries(
    status_filter: DeliveryTaskStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=200),
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> list[DeliveryResponse]:
    query = delivery_query().where(DeliveryTask.workspace_id == access.membership.workspace_id)
    if status_filter is not None:
        query = query.where(DeliveryTask.status == status_filter)
    tasks = db.scalars(query.order_by(DeliveryTask.created_at.desc(), DeliveryTask.id.desc()).limit(limit)).all()
    return [delivery_response(task) for task in tasks]


@router.get("/page", response_model=DeliveryPage)
def page_deliveries(
    status_filter: DeliveryTaskStatus | None = Query(default=None, alias="status"),
    channel_id: str | None = Query(default=None, max_length=36),
    source_id: str | None = Query(default=None, max_length=36),
    delivery_id: str | None = Query(default=None, max_length=36),
    sent_day: date | None = Query(default=None, ge=date(1970, 1, 1), le=date(9998, 12, 31)),
    search: str = Query(default="", max_length=200),
    cursor: str | None = Query(default=None, max_length=36),
    limit: int = Query(default=50, ge=1, le=200),
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> DeliveryPage:
    workspace_id = access.membership.workspace_id
    query = delivery_query().where(DeliveryTask.workspace_id == workspace_id)
    if channel_id is not None:
        query = query.where(DeliveryTask.channel_id == channel_id)
    joined_post = False
    if source_id is not None:
        query = query.join(DeliveryTask.post).where(XPost.x_source_id == source_id)
        joined_post = True
    if delivery_id is not None:
        query = query.where(DeliveryTask.id == delivery_id)
    if sent_day is not None:
        zone = ZoneInfo(db.scalar(select(Workspace.timezone).where(Workspace.id == workspace_id)))
        start = datetime.combine(sent_day, time.min, zone).astimezone(timezone.utc)
        end = datetime.combine(sent_day + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
        query = query.where(DeliveryTask.sent_at >= start, DeliveryTask.sent_at < end)
    if status_filter is not None:
        query = query.where(DeliveryTask.status == status_filter)
    if search.strip():
        term = search.strip()
        query = query.join(DeliveryTask.channel)
        if not joined_post:
            query = query.join(DeliveryTask.post)
        query = query.join(XPost.source).where(or_(
            TelegramChannel.title.icontains(term, autoescape=True),
            XSource.username.icontains(term, autoescape=True),
            XSource.display_name.icontains(term, autoescape=True),
            XPost.text.icontains(term, autoescape=True),
            XPost.x_post_id.icontains(term, autoescape=True),
        ))
    if cursor is not None:
        anchor = db.scalar(select(DeliveryTask).where(DeliveryTask.id == cursor, DeliveryTask.workspace_id == workspace_id))
        if anchor is None:
            raise HTTPException(status_code=404, detail="分页位置不存在，请刷新列表")
        query = query.where(or_(
            DeliveryTask.created_at < anchor.created_at,
            and_(DeliveryTask.created_at == anchor.created_at, DeliveryTask.id < anchor.id),
        ))
    tasks = db.scalars(query.order_by(DeliveryTask.created_at.desc(), DeliveryTask.id.desc()).limit(limit + 1)).all()
    return DeliveryPage(
        items=[delivery_response(task) for task in tasks[:limit]],
        next_cursor=tasks[limit - 1].id if len(tasks) > limit else None,
    )


@router.get("/{delivery_id}", response_model=DeliveryResponse)
def get_delivery(
    delivery_id: str,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> DeliveryResponse:
    return delivery_response(get_delivery_or_404(db, access.membership.workspace_id, delivery_id))


@router.post(
    "/{delivery_id}/review",
    response_model=DeliveryResponse,
    dependencies=[Depends(require_allowed_origin)],
)
def review_delivery(
    delivery_id: str,
    payload: DeliveryReviewRequest,
    request: Request,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> DeliveryResponse:
    require_operator(access)
    task = get_delivery_or_404(db, access.membership.workspace_id, delivery_id, for_update=True)
    now = datetime.now(timezone.utc)
    if payload.action == "confirm_sent":
        if access.membership.role not in MANAGER_ROLES:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="只有所有者或管理员可以确认不确定投递")
        if task.status != DeliveryTaskStatus.uncertain:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="只有待人工确认的投递可以标记为已发送")
        task.status = DeliveryTaskStatus.sent
        task.review_action = "confirm_sent"
        task.reviewed_by_user_id = access.user.id
        task.reviewed_at = now
        task.next_attempt_at = None
        add_audit_log(
            db,
            action="delivery.confirm_sent",
            actor_user_id=access.user.id,
            workspace_id=access.membership.workspace_id,
            target_type="delivery_task",
            target_id=task.id,
        )
        db.commit()
        return delivery_response(task)

    if task.status not in {DeliveryTaskStatus.failed, DeliveryTaskStatus.uncertain}:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="当前投递状态不能重新发送")
    if task.status == DeliveryTaskStatus.uncertain and access.membership.role not in MANAGER_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="只有所有者或管理员可以重试不确定投递")
    if not payload.confirm_original_not_sent:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="必须确认原消息未发送，避免重复投递")
    if task.telegram_message_id is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该任务已记录 Telegram Message ID，不能自动重发")
    if task.subscription is None or task.subscription.status != SubscriptionStatus.active:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="转发规则已暂停或删除，不能重新发送")
    if task.channel.status != ChannelStatus.active or not task.channel.bot_can_post:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="频道发布权限不可用，不能重新发送")

    task.previous_telegram_message_id = task.telegram_message_id or task.previous_telegram_message_id
    task.telegram_message_id = None
    task.status = DeliveryTaskStatus.queued
    task.attempt_count = 0
    task.next_attempt_at = None
    task.last_error_code = None
    task.redis_message_id = None
    task.enqueued_at = None
    task.review_action = "retry"
    task.reviewed_by_user_id = access.user.id
    task.reviewed_at = now
    add_audit_log(
        db,
        action="delivery.retry_requested",
        actor_user_id=access.user.id,
        workspace_id=access.membership.workspace_id,
        target_type="delivery_task",
        target_id=task.id,
    )
    db.commit()

    enqueuer: DeliveryTaskEnqueuer = request.app.state.delivery_enqueuer
    enqueuer.enqueue([task.id])
    db.expire(task)
    task = get_delivery_or_404(db, access.membership.workspace_id, delivery_id)
    return delivery_response(task)

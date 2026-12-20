from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_serializer, field_validator, model_validator
from sqlalchemy import case, select, update, func
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from apps.x_api import XApi, XApiError
from apps.post_content import post_permalink
from apps.platform_policy import XRequestBudget
from ..credentials import CredentialUnavailable, resolve_workspace_x_token
from apps.x_sources import apply_verified_user
from apps.runtime_guard import log_skip, run_bounded
from apps.delivery_stats import channel_failure_streaks
from apps.delivery_content import visible_post
from apps import route_limits

from ..auth.origin import require_allowed_origin
from ..auth.service import add_audit_log
from ..auth.session import WorkspaceAccess, require_workspace_member, get_current_session, normalized_utc
from ..db import (
    ChannelAuthorization,
    ChannelStatus,
    ChannelVerificationStatus,
    DeliveryTask,
    DeliveryTaskStatus,
    TestDelivery,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    WorkspaceRole,
    WorkspaceSourceStatus,
    WorkspaceXSource,
    WorkspaceXCredential,
    XSource,
    XSourceStatus,
    XPost,
    get_db,
)

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}", tags=["workspace resources"])
LOGGER = logging.getLogger("workspace-resources")
MANAGER_ROLES = {WorkspaceRole.owner, WorkspaceRole.admin}
OPERATOR_ROLES = {*MANAGER_ROLES, WorkspaceRole.operator}
X_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
TELEGRAM_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{5,32}$")


def require_role(access: WorkspaceAccess, allowed: set[WorkspaceRole]) -> None:
    if access.membership.role not in allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="当前角色没有执行此操作的权限")


def check_resource_revision(
    db: Session, resource: TelegramChannel | Subscription | WorkspaceXSource, expected_updated_at: datetime | None,
) -> None:
    if expected_updated_at is None:
        return
    # All callers hold the policy write lock (also serializes SQLite writers).
    # Channels are already locked and refreshed by locked_workspace_channel.
    # On PostgreSQL lock the other rows too, including against collector writes.
    current = resource
    if not isinstance(resource, TelegramChannel):
        model = type(resource)
        try:
            current = db.scalar(
                select(model).where(model.id == resource.id, model.workspace_id == resource.workspace_id)
                .with_for_update().execution_options(populate_existing=True)
            )
        except SQLAlchemyError as exc:
            raise HTTPException(503, "暂时无法核对记录，请稍后重试") from exc
    try:
        expected = normalized_utc(expected_updated_at)
    except OverflowError as exc:
        raise HTTPException(422, "更新时间无效，请刷新后重试") from exc
    if current is None or normalized_utc(current.updated_at) != expected:
        raise HTTPException(409, "记录已变化，请刷新后重新确认")


def flush_or_conflict(db: Session, detail: str) -> None:
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail) from exc


def normalize_optional_username(value: str | None, pattern: re.Pattern[str], label: str) -> str | None:
    if value is None:
        return None
    normalized = value.strip().removeprefix("@")
    if not pattern.fullmatch(normalized):
        raise ValueError(f"{label}格式错误")
    return normalized.lower()


class ChannelCreate(BaseModel):
    telegram_chat_id: int
    title: str = Field(min_length=1, max_length=255)
    username: str | None = None
    timezone: str = Field(default="Asia/Shanghai", max_length=64)

    @field_validator("telegram_chat_id")
    @classmethod
    def valid_chat_id(cls, value: int) -> int:
        if not -(2**52) < value < 0:
            raise ValueError("请填写 Telegram 频道的负数 Chat ID")
        return value

    @field_validator("title")
    @classmethod
    def normalize_title(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("频道名称不能为空")
        return normalized

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str | None) -> str | None:
        return normalize_optional_username(value, TELEGRAM_USERNAME_RE, "Telegram 用户名")

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("时区无效") from exc
        return value


class ChannelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    template_layout: Literal["auto", "text_first"] | None = None
    alert_recipient_user_ids: list[str] | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def require_change(self) -> "ChannelUpdate":
        if not self.model_fields_set:
            raise ValueError("至少需要提供一个修改字段")
        if any(field in self.model_fields_set and getattr(self, field) is None for field in ("title", "timezone")):
            raise ValueError("名称和时区不能设为空")
        return self

    title: str | None = Field(default=None, min_length=1, max_length=255)
    username: str | None = None
    timezone: str | None = Field(default=None, max_length=64)

    @field_validator("title")
    @classmethod
    def normalize_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("频道名称不能为空")
        return normalized

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str | None) -> str | None:
        return normalize_optional_username(value, TELEGRAM_USERNAME_RE, "Telegram 用户名")

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("时区无效") from exc
        return value


class ChannelResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    telegram_chat_id: int
    username: str | None
    title: str
    timezone: str
    avatar_url: str | None = None
    subscription_count: int | None = None
    consecutive_failures: int | None = None
    last_sent_at: datetime | None = None
    template_layout: Literal["auto", "text_first"] | None
    alert_recipient_user_ids: list[str] | None
    disconnected_at: datetime | None
    bot_can_post: bool
    status: ChannelStatus
    last_permission_checked_at: datetime | None
    permission_lost_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @field_serializer('last_permission_checked_at', 'permission_lost_at', 'created_at', 'updated_at', 'disconnected_at', 'last_sent_at')
    def serialize_time(self, value):
        return normalized_utc(value).isoformat() if value is not None else None


class XSourceCreate(BaseModel):
    username: str = Field(max_length=2048)
    display_name: str | None = Field(default=None, max_length=255)

    @field_validator("username")
    @classmethod
    def valid_username(cls, value: str) -> str:
        normalized = value.strip()
        if any(ord(c) < 32 for c in normalized) or "\\" in normalized:
            raise ValueError("请提供完整的 X 用户名或账号主页链接")
        hosts = {'x.com', 'www.x.com', 'twitter.com', 'www.twitter.com'}
        if any(normalized.lower().startswith(host + '/') for host in hosts):
            normalized = 'https://' + normalized
        if '://' in normalized:
            parsed = urlsplit(normalized)
            if (parsed.scheme != 'https' or parsed.hostname not in hosts or parsed.username is not None
                    or parsed.password is not None
                    or parsed.port not in (None,443)):
                raise ValueError('请提供 X 公开账号的 HTTPS 主页链接')
            normalized = parsed.path.strip('/')
        normalized = normalized.removeprefix("@").lower()
        if not X_USERNAME_RE.fullmatch(normalized):
            raise ValueError("请输入 X 用户名或账号主页链接，不支持帖子链接")
        return normalized

    @field_validator("display_name")
    @classmethod
    def normalize_display_name(cls, value: str | None) -> str | None:
        normalized = value.strip() if value is not None else None
        return normalized or None


class XSourceUpdate(BaseModel):
    enabled: bool


class XSourceResponse(BaseModel):
    id: str
    avatar_url: str | None = None
    x_user_id: str | None
    username: str
    display_name: str
    source_status: XSourceStatus
    workspace_status: WorkspaceSourceStatus
    collection_issue: str | None = None
    collection_issue_since: datetime | None = None
    created_at: datetime
    updated_at: datetime


class SubscriptionCreate(BaseModel):
    channel_id: str
    x_source_id: str
    include_originals: bool = True
    include_quotes: bool = True
    include_replies: bool = False
    include_reposts: bool = False
    include_images: bool = True
    require_image: bool = False
    require_video: bool = False


class SubscriptionUpdate(BaseModel):
    @model_validator(mode="after")
    def require_change(self) -> "SubscriptionUpdate":
        if not self.model_fields_set:
            raise ValueError("至少需要提供一个修改字段")
        if any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("修改字段不能为 null")
        return self

    include_originals: bool | None = None
    include_quotes: bool | None = None
    include_replies: bool | None = None
    include_reposts: bool | None = None
    include_images: bool | None = None
    require_image: bool | None = None
    require_video: bool | None = None
    status: SubscriptionStatus | None = None


class SubscriptionResponse(BaseModel):
    id: str
    route_limited: bool = False
    channel_id: str
    channel_title: str
    x_source_id: str
    x_source_username: str
    include_originals: bool
    include_quotes: bool
    include_replies: bool
    include_reposts: bool
    include_images: bool
    require_image: bool
    require_video: bool
    status: SubscriptionStatus
    created_at: datetime
    updated_at: datetime


def get_channel_or_404(db: Session, workspace_id: str, channel_id: str) -> TelegramChannel:
    channel = db.scalar(
        select(TelegramChannel).where(TelegramChannel.id == channel_id, TelegramChannel.workspace_id == workspace_id)
    )
    if channel is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="频道不存在")
    return channel


def get_source_link_or_404(db: Session, workspace_id: str, source_id: str) -> tuple[WorkspaceXSource, XSource]:
    row = db.execute(
        select(WorkspaceXSource, XSource)
        .join(XSource, XSource.id == WorkspaceXSource.x_source_id)
        .where(WorkspaceXSource.workspace_id == workspace_id, XSource.id == source_id)
    ).one_or_none()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="X 来源不存在")
    return row[0], row[1]


def get_subscription_or_404(db: Session, workspace_id: str, subscription_id: str) -> Subscription:
    subscription = db.scalar(
        select(Subscription).where(Subscription.id == subscription_id, Subscription.workspace_id == workspace_id)
    )
    if subscription is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="转发规则不存在")
    return subscription


def source_response(link: WorkspaceXSource, source: XSource) -> XSourceResponse:
    return XSourceResponse(
        id=source.id,
        avatar_url=f"/api/v1/workspaces/{link.workspace_id}/x-sources/{source.id}/avatar" if source.profile_image_url else None,
        x_user_id=source.x_user_id,
        username=source.username,
        display_name=source.display_name,
        source_status=source.status,
        workspace_status=link.status,
        collection_issue=link.collection_issue,
        collection_issue_since=normalized_utc(link.collection_issue_since) if link.collection_issue_since else None,
        created_at=link.created_at,
        updated_at=link.updated_at,
    )


def subscription_response(subscription: Subscription, channel: TelegramChannel, source: XSource,
                          *, route_limited: bool = False) -> SubscriptionResponse:
    return SubscriptionResponse(
        id=subscription.id,
        route_limited=route_limited,
        channel_id=channel.id,
        channel_title=channel.title,
        x_source_id=source.id,
        x_source_username=source.username,
        include_originals=subscription.include_originals,
        include_quotes=subscription.include_quotes,
        include_replies=subscription.include_replies,
        include_reposts=subscription.include_reposts,
        include_images=subscription.include_images,
        require_image=subscription.require_image,
        require_video=subscription.require_video,
        status=subscription.status,
        created_at=subscription.created_at,
        updated_at=subscription.updated_at,
    )


@router.get('/channel-connection')
def channel_connection(request: Request, response: Response, access: WorkspaceAccess = Depends(require_workspace_member)):
    response.headers['Cache-Control'] = 'no-store'
    username = request.app.state.settings.telegram_bot_username if access.user.telegram_id > 0 else None
    return {'bot_url': f'https://t.me/{username}' if username else None}


@router.get("/channels", response_model=list[ChannelResponse])
def list_channels(
    access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db)
) -> list[ChannelResponse]:
    workspace_id = access.membership.workspace_id
    channels = list(db.scalars(select(TelegramChannel).where(TelegramChannel.workspace_id == workspace_id)
                              .order_by(TelegramChannel.created_at, TelegramChannel.id)))
    if not channels:
        return []
    counts = dict(db.execute(select(Subscription.channel_id, func.count()).where(
        Subscription.workspace_id == workspace_id).group_by(Subscription.channel_id)).all())
    sent = dict(db.execute(select(DeliveryTask.channel_id, func.max(DeliveryTask.sent_at)).where(
        DeliveryTask.workspace_id == workspace_id, DeliveryTask.status == DeliveryTaskStatus.sent,
        DeliveryTask.sent_at.is_not(None)).group_by(DeliveryTask.channel_id)).all())
    failures = {row.channel_id: row.count for row in db.execute(channel_failure_streaks(workspace_id=workspace_id))}
    return [ChannelResponse.model_validate(channel).model_copy(update={
        'subscription_count': counts.get(channel.id, 0), 'last_sent_at': sent.get(channel.id),
        'consecutive_failures': failures.get(channel.id, 0)}) for channel in channels]


@router.post(
    "/channels",
    response_model=ChannelResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_allowed_origin)],
)
def create_channel(
    payload: ChannelCreate,
    request: Request,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> TelegramChannel:
    access = workspace_manager_locked(db, request, access)
    if access.user.telegram_id <= 0:
        raise HTTPException(403, "演示账号只能使用示例频道")
    channel = TelegramChannel(workspace_id=access.membership.workspace_id, **payload.model_dump())
    db.add(channel)
    flush_or_conflict(db, "该频道已存在于当前工作空间")
    add_audit_log(
        db,
        action="channel.create_pending_verification",
        actor_user_id=access.user.id,
        workspace_id=access.membership.workspace_id,
        target_type="telegram_channel",
        target_id=channel.id,
    )
    db.commit()
    return channel


@router.get("/channels/{channel_id}", response_model=ChannelResponse)
def get_channel(
    channel_id: str,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> TelegramChannel:
    return get_channel_or_404(db, access.membership.workspace_id, channel_id)


def can_manage_channel(db: Session, access: WorkspaceAccess, channel: TelegramChannel) -> bool:
    # Platform owners have a virtual workspace membership. Channel verification
    # is still mandatory and is independent of eligibility for notifications.
    if access.membership.role not in MANAGER_ROLES or channel.workspace_id != access.membership.workspace_id:
        return False
    authorization = db.scalar(select(ChannelAuthorization).where(
        ChannelAuthorization.channel_id == channel.id,
        ChannelAuthorization.telegram_user_id == access.user.id,
        ChannelAuthorization.telegram_role.in_(["creator", "administrator"]),
    ))
    return authorization is not None and (authorization.verification_status == ChannelVerificationStatus.verified
        or channel.status in {ChannelStatus.permission_lost, ChannelStatus.disabled})


def locked_workspace_channel(db, request, access, channel_id):
    from apps.channel_management import lock_channel
    access = workspace_manager_locked(db, request, access)
    workspace_id = access.membership.workspace_id
    get_channel_or_404(db, workspace_id, channel_id)
    try:
        channel = lock_channel(db, channel_id)
    except SQLAlchemyError as exc:
        raise HTTPException(503, "频道状态暂不可用，请稍后重试") from exc
    if channel is None or channel.workspace_id != workspace_id:
        raise HTTPException(404, "频道不存在")
    return channel, access


def channel_manager(db, request, access, channel_id):
    channel, access = locked_workspace_channel(db, request, access, channel_id)
    if not can_manage_channel(db, access, channel):
        raise HTTPException(403, "请先通过 Bot 验证你在该频道的管理员身份")
    return channel, access


@router.get("/channels/{channel_id}/details")
def channel_details(channel_id: str, response: Response, access: WorkspaceAccess = Depends(require_workspace_member),
                    db: Session = Depends(get_db)):
    from apps.channel_alerts import channel_recipients
    from .deliveries import delivery_query, delivery_response
    response.headers['Cache-Control'] = 'no-store'
    workspace_id = access.membership.workspace_id
    channel = get_channel_or_404(db, workspace_id, channel_id)
    can_manage = can_manage_channel(db, access, channel)
    eligible = channel_recipients(db, channel_id) if can_manage else []
    recent = db.scalars(delivery_query().where(DeliveryTask.channel_id == channel_id,
        DeliveryTask.workspace_id == workspace_id)
        .order_by(DeliveryTask.created_at.desc(), DeliveryTask.id.desc()).limit(5)).all()
    if recent:
        last_sent = db.scalar(select(func.max(DeliveryTask.sent_at)).where(
            DeliveryTask.channel_id == channel_id, DeliveryTask.workspace_id == workspace_id,
            DeliveryTask.status == DeliveryTaskStatus.sent))
        failures = channel_failure_streaks(workspace_id=workspace_id, channel_id=channel_id).subquery()
        consecutive = db.scalar(select(failures.c.count).where(failures.c.channel_id == channel_id)) or 0
    else:
        last_sent = None
        consecutive = 0
    # Trial snapshots are private. Only expose the resulting menu permission.
    sub_total, sub_active, has_trials = db.execute(
        select(
            func.count(),
            func.coalesce(func.sum(case((Subscription.status == SubscriptionStatus.active, 1), else_=0)), 0),
            select(TestDelivery.id).where(
                TestDelivery.workspace_id == workspace_id, TestDelivery.channel_id == channel_id,
            ).exists(),
        ).where(Subscription.channel_id == channel_id, Subscription.workspace_id == workspace_id)
    ).one()
    can_remove = (
        access.membership.role in MANAGER_ROLES
        and (channel.status == ChannelStatus.pending_verification
             or (channel.status == ChannelStatus.disabled and can_manage))
        and not (sub_total or recent or has_trials)
    )
    return {
        'channel': ChannelResponse.model_validate(channel), 'can_manage': can_manage,
        'can_remove': can_remove,
        'subscription_count': int(sub_total or 0),
        'active_subscription_count': int(sub_active or 0),
        'last_sent_at': normalized_utc(last_sent) if last_sent else None,
        'consecutive_failures': consecutive,
        'recent_deliveries': [delivery_response(task) for task in recent],
        'alert_recipient_options': [{'user_id': user.id, 'first_name': user.first_name, 'username': user.username} for user in eligible] if can_manage else [],
    }


@router.patch("/channels/{channel_id}", response_model=ChannelResponse, dependencies=[Depends(require_allowed_origin)])
def update_channel(channel_id: str, payload: ChannelUpdate, request: Request,
                   access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db),
                   expected_updated_at: datetime | None = None):
    from apps.channel_alerts import channel_recipients
    channel, access = channel_manager(db, request, access, channel_id)
    check_resource_revision(db, channel, expected_updated_at)
    changes = payload.model_dump(exclude_unset=True)
    chosen = changes.get('alert_recipient_user_ids')
    if chosen is not None:
        eligible = {user.id for user in channel_recipients(db, channel_id)}
        if len(chosen) != len(set(chosen)) or not set(chosen).issubset(eligible):
            raise HTTPException(422, "通知接收人必须是当前已验证的频道管理员，且不能重复")
    for key, value in changes.items():
        setattr(channel, key, value)
    add_audit_log(db, action="channel.update", actor_user_id=access.user.id,
                  workspace_id=access.membership.workspace_id, target_type="telegram_channel", target_id=channel.id)
    db.commit()
    return channel


class ChannelDisconnectRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    confirmed: StrictBool


@router.post("/channels/{channel_id}/disconnect", dependencies=[Depends(require_allowed_origin)])
def disconnect_channel(channel_id: str, payload: ChannelDisconnectRequest, request: Request,
                       access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db),
                       expected_updated_at: datetime | None = None):
    if not payload.confirmed:
        raise HTTPException(422, "请确认解除连接并取消待发送任务")
    channel, access = channel_manager(db, request, access, channel_id)
    check_resource_revision(db, channel, expected_updated_at)
    now = datetime.now(timezone.utc)
    changed = channel.status != ChannelStatus.disabled
    channel.status, channel.bot_can_post = ChannelStatus.disabled, False
    if changed:
        channel.disconnected_at = now
    paused = db.execute(update(Subscription).where(Subscription.channel_id == channel_id,
        Subscription.workspace_id == access.membership.workspace_id, Subscription.status == SubscriptionStatus.active)
        .values(status=SubscriptionStatus.paused)).rowcount
    skipped = db.execute(update(DeliveryTask).where(DeliveryTask.channel_id == channel_id,
        DeliveryTask.workspace_id == access.membership.workspace_id, DeliveryTask.status == DeliveryTaskStatus.queued)
        .values(status=DeliveryTaskStatus.skipped, last_error_code='channel_disconnected', next_attempt_at=None)).rowcount
    if changed or paused or skipped:
        add_audit_log(db, action="channel.disconnect", actor_user_id=access.user.id,
                      workspace_id=access.membership.workspace_id, target_type="telegram_channel", target_id=channel.id)
    db.commit()
    return {'channel': ChannelResponse.model_validate(channel), 'paused_subscriptions': paused, 'skipped_deliveries': skipped}


@router.delete(
    "/channels/{channel_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_allowed_origin)]
)
def delete_channel(
    channel_id: str,
    request: Request,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
    expected_updated_at: datetime | None = None,
) -> Response:
    channel, access = locked_workspace_channel(db, request, access, channel_id)
    if db.scalar(select(Subscription.id).where(Subscription.channel_id == channel.id).limit(1)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="请先删除该频道关联的转发规则")
    if db.scalar(select(DeliveryTask.id).where(DeliveryTask.channel_id == channel.id).limit(1)):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="频道已有投递记录，暂不能删除")
    trials = select(TestDelivery.id).where(TestDelivery.channel_id == channel.id)
    own_trials = trials.where(TestDelivery.created_by_user_id == access.user.id,
                              TestDelivery.workspace_id == channel.workspace_id)
    has_trials, has_own_trials = db.execute(select(trials.exists(), own_trials.exists())).one()
    if has_own_trials:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="频道已有测试发送记录，请保留历史记录")
    if channel.status != ChannelStatus.pending_verification and not can_manage_channel(db, access, channel):
        raise HTTPException(403, "请先通过 Bot 验证你在该频道的管理员身份")
    if has_trials:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="频道有关联记录，暂不能删除")
    check_resource_revision(db, channel, expected_updated_at)
    add_audit_log(
        db,
        action="channel.delete",
        actor_user_id=access.user.id,
        workspace_id=access.membership.workspace_id,
        target_type="telegram_channel",
        target_id=channel.id,
    )
    db.delete(channel)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/x-sources", response_model=list[XSourceResponse])
def list_x_sources(
    access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db)
) -> list[XSourceResponse]:
    rows = db.execute(
        select(WorkspaceXSource, XSource)
        .join(XSource, XSource.id == WorkspaceXSource.x_source_id)
        .where(WorkspaceXSource.workspace_id == access.membership.workspace_id)
        .order_by(WorkspaceXSource.created_at, WorkspaceXSource.id)
    ).all()
    return [source_response(link, source) for link, source in rows]


def workspace_manager_locked(db, request, access):
    from apps.platform_policy import lock_policy, PolicyUnavailable
    user_id, workspace_id = access.user.id, access.membership.workspace_id
    db.rollback()
    try:
        lock_policy(db)
    except (PolicyUnavailable, SQLAlchemyError) as exc:
        raise HTTPException(503, "平台策略暂不可用，请稍后重试") from exc
    current = get_current_session(request, db).user
    if current.id != user_id:
        raise HTTPException(401, "会话已过期")
    access = require_workspace_member(workspace_id, current, db)
    require_role(access, MANAGER_ROLES)
    return access


def build_public_x_provider(settings, *, observer=None, budget=None):
    from apps.x_providers import build_public_x_provider as _build_public_x_provider

    return _build_public_x_provider(settings, observer=observer, budget=budget)


def _resolve_source_lookup_client(db: Session, request: Request, workspace_id: str) -> tuple[object, bool, str | None]:
    settings = request.app.state.settings
    provider = settings.x_collector_provider
    observer = request.app.state.telemetry.observe
    budget = XRequestBudget(request.app.state.database.session_factory)
    if provider == "x_api":
        credential = db.get(WorkspaceXCredential, workspace_id)
        fingerprint = credential.token_fingerprint if credential else None
        try:
            token = resolve_workspace_x_token(db, workspace_id, settings.credential_encryption_key)
        except CredentialUnavailable as exc:
            raise HTTPException(503, str(exc)) from exc
        if token is None:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="请先在工作空间设置中配置 X API 凭证")
        return XApi(token, timeout_seconds=settings.x_api_timeout_seconds, observer=observer, budget=budget), True, fingerprint
    if provider == "auto":
        credential = db.get(WorkspaceXCredential, workspace_id)
        fingerprint = credential.token_fingerprint if credential else None
        token = None
        if credential is not None:
            try:
                token = resolve_workspace_x_token(db, workspace_id, settings.credential_encryption_key)
            except CredentialUnavailable:
                token = None
        if token is not None:
            return XApi(token, timeout_seconds=settings.x_api_timeout_seconds, observer=observer, budget=budget), True, fingerprint
        return build_public_x_provider(settings, observer=observer, budget=budget), False, None
    return build_public_x_provider(settings, observer=observer, budget=budget), False, None


def _lookup_source(api, username: str, request: Request):
    # The caller releases its DB session before this bounded, read-only network operation.
    try:
        result = run_bounded(lambda: api.lookup_user(username), min(request.app.state.settings.x_api_timeout_seconds, 30))
    except XApiError as exc:
        log_skip(LOGGER, "source.lookup", "not_found" if exc.status_code == 404 else "upstream_error",
                 source_id=username)
        raise
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        reason = "timeout" if isinstance(exc, TimeoutError) else "unavailable"
        log_skip(LOGGER, "source.lookup", reason, source_id=username)
        raise XApiError(None, reason, "X 来源查询暂不可用") from None
    if not all(isinstance(getattr(result, key, None), str) for key in ("id", "name", "username")):
        log_skip(LOGGER, "source.lookup", "invalid_response", source_id=username)
        raise XApiError(None, "invalid_response", "无效的 X 用户响应")
    return result


def _apply_verified_source_user(source: XSource, user) -> None:
    if (source.x_user_id and source.x_user_id.isdigit() and user.id.isdigit()
            and source.x_user_id != user.id):
        log_skip(LOGGER, "source.lookup", "account_changed", source_id=source.id)
        raise HTTPException(409, "该用户名对应的 X 账号已变化，已保留原来源。请核对账号后重试。")
    apply_verified_user(source, user)


@router.post(
    "/x-sources",
    response_model=XSourceResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_allowed_origin)],
)
def create_x_source(
    payload: XSourceCreate,
    request: Request,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> XSourceResponse:
    require_role(access, MANAGER_ROLES)
    if access.user.telegram_id <= 0:
        raise HTTPException(403, "演示账号只能使用示例来源，不连接真实 X 账号")
    workspace_id, user_id = access.membership.workspace_id, access.user.id
    previous = db.execute(select(WorkspaceXSource.id, WorkspaceXSource.status).join(
        XSource, XSource.id == WorkspaceXSource.x_source_id).where(
        WorkspaceXSource.workspace_id == workspace_id, XSource.username == payload.username,
    )).first()
    api, used_official_api, fingerprint = _resolve_source_lookup_client(db, request, workspace_id)
    db.rollback()
    try:
        user = _lookup_source(api, payload.username, request)
    except XApiError as exc:
        raise x_lookup_error(exc, official_api=used_official_api) from exc
    from .management import locked_management_access
    access = locked_management_access(workspace_id, request, db)
    if access.user.id != user_id:
        raise HTTPException(401, "会话已过期")
    require_role(access, MANAGER_ROLES)
    if used_official_api:
        credential = db.get(WorkspaceXCredential, workspace_id)
        if (credential.token_fingerprint if credential else None) != fingerprint:
            raise HTTPException(409, "X API 凭证已变化，请重新添加")
    source = db.scalar(select(XSource).where(XSource.username == payload.username))
    if source is None:
        source = XSource(
            username=payload.username,
            display_name=payload.display_name or f"@{payload.username}",
            status=XSourceStatus.pending_verification,
        )
        db.add(source)
        db.flush()
    existing_link = db.scalar(
        select(WorkspaceXSource).where(
            WorkspaceXSource.workspace_id == access.membership.workspace_id,
            WorkspaceXSource.x_source_id == source.id,
        )
    )
    if previous is not None and (existing_link is None or
            (existing_link.id, existing_link.status) != tuple(previous)):
        raise HTTPException(409, "该 X 来源已变化，请刷新后重新添加")
    if source.status == XSourceStatus.disabled:
        raise HTTPException(409, "该 X 来源已被平台停用，请联系平台管理员")
    if existing_link is not None and source.status == XSourceStatus.active:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该 X 来源已存在于当前工作空间")
    try:
        _apply_verified_source_user(source, user)
    except ValueError as exc:
        db.rollback()
        raise x_lookup_error(XApiError(None, "invalid_response", "无效的 X 用户响应"), official_api=used_official_api) from exc
    flush_or_conflict(db, "该 X 用户已作为其他来源存在")
    link = existing_link or WorkspaceXSource(
        workspace_id=access.membership.workspace_id,
        x_source_id=source.id,
        created_by_user_id=access.user.id,
    )
    db.add(link)
    db.flush()
    add_audit_log(
        db,
        action="x_source.add_verified",
        actor_user_id=access.user.id,
        workspace_id=access.membership.workspace_id,
        target_type="x_source",
        target_id=source.id,
    )
    db.commit()
    return source_response(link, source)


@router.get("/x-sources/{source_id}", response_model=XSourceResponse)
def get_x_source(
    source_id: str,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> XSourceResponse:
    link, source = get_source_link_or_404(db, access.membership.workspace_id, source_id)
    return source_response(link, source)


@router.post(
    "/x-sources/{source_id}/verify",
    response_model=XSourceResponse,
    dependencies=[Depends(require_allowed_origin)],
)
def verify_x_source(
    source_id: str,
    request: Request,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> XSourceResponse:
    require_role(access, MANAGER_ROLES)
    if access.user.telegram_id <= 0:
        raise HTTPException(403, "演示账号不能发起真实 X 账号验证")
    link, source = get_source_link_or_404(db, access.membership.workspace_id, source_id)
    if source.status == XSourceStatus.disabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该 X 来源已被平台停用，请联系平台管理员")
    workspace_id, user_id = access.membership.workspace_id, access.user.id
    username, link_id, link_status = source.username, link.id, link.status
    api, used_official_api, fingerprint = _resolve_source_lookup_client(db, request, workspace_id)
    db.rollback()
    failure = None
    try:
        user = _lookup_source(api, username, request)
    except XApiError as exc:
        failure = exc
    if failure is None or failure.status_code == 404:
        from .management import locked_management_access
        access = locked_management_access(workspace_id, request, db)
        if access.user.id != user_id:
            raise HTTPException(401, "会话已过期")
        require_role(access, MANAGER_ROLES)
        link, source = get_source_link_or_404(db, workspace_id, source_id)
        if source.status == XSourceStatus.disabled:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该 X 来源已被平台停用，请联系平台管理员")
        if used_official_api:
            current_credential = db.get(WorkspaceXCredential, workspace_id)
            current_fingerprint = current_credential.token_fingerprint if current_credential else None
            if (source.username != username or link.id != link_id or link.status != link_status
                    or current_fingerprint != fingerprint):
                raise HTTPException(409, "来源或凭证已变化，请重新验证")
        elif source.username != username or link.id != link_id or link.status != link_status:
            raise HTTPException(409, "来源已变化，请重新验证")
    try:
        if failure is not None:
            raise failure
        _apply_verified_source_user(source, user)
        db.flush()
    except ValueError as exc:
        db.rollback()
        raise x_lookup_error(XApiError(None, "invalid_response", "无效的 X 用户响应"), official_api=used_official_api) from exc
    except XApiError as exc:
        if exc.status_code == 404:
            # This result can be transient or scoped to one credential. Never
            # disable a shared source or pause any subscription on a manual read.
            add_audit_log(
                db,
                action="x_source.verification_failed",
                actor_user_id=access.user.id,
                workspace_id=access.membership.workspace_id,
                target_type="x_source",
                target_id=source.id,
            )
            db.commit()
            raise HTTPException(422, "本次未查到该 X 账号，来源及规则未变。请核对用户名或稍后重试。") from exc
        raise x_lookup_error(exc, official_api=used_official_api) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该 X 用户已作为其他来源存在") from exc
    add_audit_log(
        db,
        action="x_source.verify",
        actor_user_id=access.user.id,
        workspace_id=access.membership.workspace_id,
        target_type="x_source",
        target_id=source.id,
    )
    db.commit()
    return source_response(link, source)


def x_lookup_error(exc: XApiError, *, official_api: bool = True) -> HTTPException:
    if exc.status_code == 404:
        return HTTPException(422, "本次未查到该 X 账号，请核对用户名或稍后重试")
    if exc.title == "local_request_limit":
        detail = "本地 UTC 日 X 请求上限已达到，请联系平台管理员"
    elif exc.title == "local_budget_unavailable":
        detail = "本地 X 请求预算暂不可用，请稍后重试"
    elif exc.title == "address_blocked":
        detail = "采集源域名解析到了不允许访问的地址，请联系管理员检查服务器的 DNS 和代理配置"
    elif official_api:
        if exc.status_code in {401, 403}:
            detail = "X API 凭证不可用"
        elif exc.status_code == 429:
            detail = "X API 请求过于频繁，请稍后重试"
        elif exc.status_code is None:
            detail = "暂时无法连接 X API"
        else:
            detail = "X API 验证失败"
    else:
        if exc.status_code in {401, 403}:
            detail = "公开采集上游拒绝访问，请稍后重试或切换采集源"
        elif exc.status_code == 429:
            detail = "公开采集上游请求过于频繁，请稍后重试"
        elif exc.status_code is None:
            detail = "暂时无法连接公开采集服务，请稍后重试"
        else:
            detail = "X 来源验证失败，请稍后重试"
    return HTTPException(503, detail)


@router.patch("/x-sources/{source_id}", response_model=XSourceResponse, dependencies=[Depends(require_allowed_origin)])
def update_x_source(
    source_id: str,
    payload: XSourceUpdate,
    request: Request,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
    expected_updated_at: datetime | None = None,
) -> XSourceResponse:
    access = workspace_manager_locked(db, request, access)
    link, source = get_source_link_or_404(db, access.membership.workspace_id, source_id)
    check_resource_revision(db, link, expected_updated_at)
    link.status = WorkspaceSourceStatus.enabled if payload.enabled else WorkspaceSourceStatus.disabled
    if not payload.enabled:
        for subscription in db.scalars(
            select(Subscription).where(
                Subscription.workspace_id == access.membership.workspace_id,
                Subscription.x_source_id == source.id,
                Subscription.status == SubscriptionStatus.active,
            )
        ):
            subscription.status = SubscriptionStatus.paused
    add_audit_log(
        db,
        action="x_source.update",
        actor_user_id=access.user.id,
        workspace_id=access.membership.workspace_id,
        target_type="x_source",
        target_id=source.id,
    )
    db.commit()
    return source_response(link, source)


class SourceUnfollowRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    confirmed: StrictBool


@router.post("/x-sources/{source_id}/unfollow", dependencies=[Depends(require_allowed_origin)])
def unfollow_x_source(source_id: str, payload: SourceUnfollowRequest, request: Request,
                      access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db),
                      expected_updated_at: datetime | None = None):
    from apps.channel_management import lock_channel
    if not payload.confirmed:
        raise HTTPException(422, "请确认取消关注并取消待发送任务")
    access = workspace_manager_locked(db, request, access)
    workspace_id = access.membership.workspace_id
    link, source = get_source_link_or_404(db, workspace_id, source_id)
    task_condition = (DeliveryTask.workspace_id == workspace_id) & DeliveryTask.post_id.in_(
        select(XPost.id).where(XPost.x_source_id == source_id))
    channels = set(db.scalars(select(Subscription.channel_id).where(
        Subscription.workspace_id == workspace_id, Subscription.x_source_id == source_id)))
    channels.update(db.scalars(select(DeliveryTask.channel_id).where(task_condition)))
    for channel_id in sorted(channels):
        lock_channel(db, channel_id)
    # Keep the same channel-before-link lock order as collector/posts.py.
    check_resource_revision(db, link, expected_updated_at)
    paused = db.execute(update(Subscription).where(Subscription.workspace_id == workspace_id,
        Subscription.x_source_id == source_id, Subscription.status == SubscriptionStatus.active)
        .values(status=SubscriptionStatus.paused)).rowcount
    skipped = db.execute(update(DeliveryTask).where(task_condition, DeliveryTask.status == DeliveryTaskStatus.queued)
        .values(status=DeliveryTaskStatus.skipped, last_error_code='source_unfollowed', next_attempt_at=None)).rowcount
    db.delete(link)
    add_audit_log(db, action='x_source.unfollow', actor_user_id=access.user.id, workspace_id=workspace_id,
                  target_type='x_source', target_id=source.id)
    db.commit()
    return {'source_id': source_id, 'removed': True, 'paused_subscriptions': paused, 'skipped_deliveries': skipped}


@router.delete(
    "/x-sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_allowed_origin)]
)
def delete_x_source(
    source_id: str,
    request: Request,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> Response:
    access = workspace_manager_locked(db, request, access)
    link, source = get_source_link_or_404(db, access.membership.workspace_id, source_id)
    if db.scalar(
        select(Subscription.id)
        .where(Subscription.workspace_id == access.membership.workspace_id, Subscription.x_source_id == source.id)
        .limit(1)
    ):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="请先删除该来源关联的转发规则")
    add_audit_log(
        db,
        action="x_source.remove",
        actor_user_id=access.user.id,
        workspace_id=access.membership.workspace_id,
        target_type="x_source",
        target_id=source.id,
    )
    db.delete(link)
    db.flush()
    other_link = db.scalar(select(WorkspaceXSource.id).where(WorkspaceXSource.x_source_id == source.id).limit(1))
    if (other_link is None and source.x_user_id is None and source.stream_rule_id is None
            and not db.scalar(select(Subscription.id).where(Subscription.x_source_id == source.id).limit(1))
            and not db.scalar(select(XPost.id).where(XPost.x_source_id == source.id).limit(1))):
        db.delete(source)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/subscriptions", response_model=list[SubscriptionResponse])
def list_subscriptions(
    access: WorkspaceAccess = Depends(require_workspace_member), db: Session = Depends(get_db)
) -> list[SubscriptionResponse]:
    rows = db.execute(
        select(Subscription, TelegramChannel, XSource)
        .join(TelegramChannel, TelegramChannel.id == Subscription.channel_id)
        .join(XSource, XSource.id == Subscription.x_source_id)
        .where(Subscription.workspace_id == access.membership.workspace_id)
        .order_by(Subscription.created_at, Subscription.id)
    ).all()
    limited = route_limits.limited_ids(db, (rule.id for rule, _, _ in rows))
    return [subscription_response(rule, channel, source, route_limited=rule.id in limited)
            for rule, channel, source in rows]


@router.post(
    "/subscriptions",
    response_model=SubscriptionResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_allowed_origin)],
)
def create_subscription(
    payload: SubscriptionCreate,
    request: Request,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> SubscriptionResponse:
    access = workspace_manager_locked(db, request, access)
    channel = get_channel_or_404(db, access.membership.workspace_id, payload.channel_id)
    link, source = get_source_link_or_404(db, access.membership.workspace_id, payload.x_source_id)
    if link.status != WorkspaceSourceStatus.enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该 X 来源已在当前工作空间停用")
    if not any((payload.include_originals, payload.include_quotes, payload.include_replies, payload.include_reposts)):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="至少需要选择一种帖子类型")
    from apps.platform_policy import active_count
    from ..db import PlatformPolicy
    policy = db.get(PlatformPolicy, 1)
    if policy.active_subscription_limit and active_count(db) >= policy.active_subscription_limit:
        raise HTTPException(409, "平台活跃规则配额已满，请联系平台管理员")
    ensure_subscription_ready(db, request, access.membership.workspace_id, channel, source, link, require_credential=True)
    try:
        route_limits.reserve(db, access.user)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    subscription = Subscription(
        workspace_id=access.membership.workspace_id,
        created_by_user_id=access.user.id,
        **payload.model_dump(),
        status=SubscriptionStatus.active,
    )
    db.add(subscription)
    flush_or_conflict(db, "该频道与 X 来源的转发规则已存在")
    add_audit_log(
        db,
        action="subscription.create_active",
        actor_user_id=access.user.id,
        workspace_id=access.membership.workspace_id,
        target_type="subscription",
        target_id=subscription.id,
    )
    db.commit()
    return subscription_response(subscription, channel, source)


class SubscriptionPreviewRequest(SubscriptionCreate):
    model_config = ConfigDict(extra="forbid")
    sample_delivery_id: str


class SubscriptionPreviewResponse(BaseModel):
    matched: bool
    reason: Literal["matched", "post_type_filtered", "image_required", "video_required"]
    channel_id: str
    template_layout: Literal["auto", "text_first"]
    post_text: str
    post_url: str
    media_types: list[str]
    media: list[dict]
    messages: list[dict]


@router.post("/subscriptions/preview", response_model=SubscriptionPreviewResponse,
             dependencies=[Depends(require_allowed_origin)])
def preview_subscription(payload: SubscriptionPreviewRequest, request: Request,
                         access: WorkspaceAccess = Depends(require_workspace_member),
                         db: Session = Depends(get_db)) -> SubscriptionPreviewResponse:
    from apps.collector.posts import subscription_matches
    from apps.worker.sender import (
        DeliveryMedia, DeliveryPayload, TELEGRAM_TEXT_LIMIT, delivery_text, preview_messages, publication_time, split_text,
    )
    require_role(access, MANAGER_ROLES)
    workspace_id = access.membership.workspace_id
    channel = get_channel_or_404(db, workspace_id, payload.channel_id)
    _, source = get_source_link_or_404(db, workspace_id, payload.x_source_id)
    sample = db.scalar(select(DeliveryTask).join(XPost, XPost.id == DeliveryTask.post_id).where(
        DeliveryTask.id == payload.sample_delivery_id,
        DeliveryTask.workspace_id == workspace_id, XPost.x_source_id == source.id))
    if sample is None:
        raise HTTPException(404, "样本投递不存在或不属于当前来源")
    post = visible_post(sample)
    if post is None:
        raise HTTPException(409, "样本的来源授权已变化，请选择已核实的新帖子")
    rule = Subscription(**payload.model_dump(exclude={"sample_delivery_id"}))
    types_match = subscription_matches(rule, is_reply=post.is_reply, is_quote=post.is_quote,
                                       is_repost=post.is_repost, has_image=True, has_video=True)
    has_image = any(item.media_type == "photo" for item in post.media)
    has_video = any(item.media_type == "video" for item in post.media)
    matched = subscription_matches(rule, is_reply=post.is_reply, is_quote=post.is_quote,
                                   is_repost=post.is_repost,
                                   has_image=has_image, has_video=has_video)
    if not types_match:
        reason = "post_type_filtered"
    elif rule.require_image and not has_image:
        reason = "image_required"
    elif rule.require_video and not has_video:
        reason = "video_required"
    else:
        reason = "matched"
    post_url = post_permalink(source.username, post.x_post_id)
    if not post_url:
        raise HTTPException(422, "样本的帖子编号无效，请重新选择样本")
    media = tuple(DeliveryMedia(media_type={"video": "video", "animated_gif": "animation"}.get(item.media_type, "photo"), url=item.url,
                                preview_url=item.preview_image_url or (item.url if item.media_type == "photo" else None),
                                alt_text=item.alt_text, width=item.width, height=item.height)
                  for item in sorted(post.media, key=lambda item: item.position)
                  if payload.include_images and item.media_type in {"photo", "video", "animated_gif"} and item.url)
    layout = channel.template_layout or channel.workspace.template_layout
    rendered = DeliveryPayload(chat_id=channel.telegram_chat_id,
        text_chunks=tuple(split_text(delivery_text(post.text, post.media_short_urls), TELEGRAM_TEXT_LIMIT)), post_url=post_url,
        reply_markup={}, published_label=publication_time(post.x_created_at),
        capture_allowed=payload.include_images and not post.content_restricted,
        capture_required=payload.include_images and not post.content_restricted and post.capture_required,
        warning_code="media_url_invalid_fallback" if payload.include_images and post.media and not media else None,
        bot_username=request.app.state.settings.telegram_bot_username,
        media=media, template_layout=layout,
        author_label=f"{source.display_name} · X / {source.username}")
    shown = [{"type": item.media_type, "url": item.url, "preview_url": item.preview_url,
              "alt_text": item.alt_text, "width": item.width, "height": item.height} for item in media]
    if rendered.needs_capture:
        shown = [{"type": "photo", "url": None, "alt_text": "发送时截取 X 公开原帖"}]
    return SubscriptionPreviewResponse(matched=matched, reason=reason, channel_id=channel.id,
        template_layout=layout, post_text=post.text, post_url=post_url,
        media_types=[item["type"] for item in shown], media=shown, messages=preview_messages(rendered) if matched else [])


@router.get("/subscriptions/{subscription_id}", response_model=SubscriptionResponse)
def get_subscription(
    subscription_id: str,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> SubscriptionResponse:
    subscription = get_subscription_or_404(db, access.membership.workspace_id, subscription_id)
    channel = get_channel_or_404(db, access.membership.workspace_id, subscription.channel_id)
    source = db.get(XSource, subscription.x_source_id)
    limited = bool(route_limits.limited_ids(db, [subscription.id]))
    return subscription_response(subscription, channel, source, route_limited=limited)


@router.patch(
    "/subscriptions/{subscription_id}",
    response_model=SubscriptionResponse,
    dependencies=[Depends(require_allowed_origin)],
)
def update_subscription(
    subscription_id: str,
    payload: SubscriptionUpdate,
    request: Request,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
    expected_updated_at: datetime | None = None,
) -> SubscriptionResponse:
    from apps.platform_policy import PolicyUnavailable, active_count, lock_policy
    user_id, workspace_id = access.user.id, access.membership.workspace_id
    db.rollback()
    try:
        policy = lock_policy(db)
    except (PolicyUnavailable, SQLAlchemyError) as exc:
        raise HTTPException(503, "平台策略暂不可用，请稍后重试") from exc
    current_user = get_current_session(request, db).user
    if current_user.id != user_id:
        raise HTTPException(401, "会话已过期")
    access = require_workspace_member(workspace_id, current_user, db)
    require_role(access, OPERATOR_ROLES)
    subscription = get_subscription_or_404(db, workspace_id, subscription_id)
    changes = payload.model_dump(exclude_unset=True)
    if access.membership.role == WorkspaceRole.operator:
        if set(changes) != {"status"} or changes.get("status") != SubscriptionStatus.paused:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="操作员只能暂停转发规则")
    check_resource_revision(db, subscription, expected_updated_at)
    channel = get_channel_or_404(db, access.membership.workspace_id, subscription.channel_id)
    source = db.get(XSource, subscription.x_source_id)
    post_types = {
        "include_originals": subscription.include_originals,
        "include_quotes": subscription.include_quotes,
        "include_replies": subscription.include_replies,
        "include_reposts": subscription.include_reposts,
    }
    post_types.update({key: value for key, value in changes.items() if key in post_types})
    if not any(post_types.values()):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="至少需要选择一种帖子类型")
    if changes.get("status") == SubscriptionStatus.active:
        link = db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.workspace_id == workspace_id, WorkspaceXSource.x_source_id == source.id))
        if link is None:
            raise HTTPException(409, "请先重新添加该 X 来源，再启用规则")
        if (subscription.status != SubscriptionStatus.active and policy.active_subscription_limit
                and active_count(db) >= policy.active_subscription_limit):
            raise HTTPException(409, "平台活跃规则配额已满，请联系平台管理员")
        ensure_subscription_ready(db, request, workspace_id, channel, source, link, require_credential=True)
    if subscription.status != SubscriptionStatus.active and changes.get("status") == SubscriptionStatus.active:
        subscription.activated_at = datetime.now(timezone.utc)
    elif subscription.activated_at is None and any(getattr(subscription, k) != v for k, v in changes.items()):
        # Freeze the legacy effective boundary before onupdate changes it.
        subscription.activated_at = subscription.updated_at
    for key, value in changes.items():
        setattr(subscription, key, value)
    add_audit_log(
        db,
        action="subscription.update",
        actor_user_id=access.user.id,
        workspace_id=access.membership.workspace_id,
        target_type="subscription",
        target_id=subscription.id,
    )
    limited = bool(route_limits.limited_ids(db, [subscription.id]))
    db.commit()
    return subscription_response(subscription, channel, source, route_limited=limited)


def ensure_subscription_ready(db, request, workspace_id, channel, source, link, *, require_credential=False):
    if not channel.bot_can_post or channel.status != ChannelStatus.active:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="频道发布权限尚未验证，不能启用规则")
    if source.status != XSourceStatus.active or link.status != WorkspaceSourceStatus.enabled:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="X 来源尚未验证或已停用，不能启用规则")
    if not require_credential or request.app.state.settings.x_collector_provider != "x_api":
        return
    try:
        token = resolve_workspace_x_token(db, workspace_id, request.app.state.settings.credential_encryption_key)
    except CredentialUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    if token is None:
        raise HTTPException(409, "请先在工作空间设置中配置 X API 凭证")


@router.delete(
    "/subscriptions/{subscription_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_allowed_origin)],
)
def delete_subscription(
    subscription_id: str,
    request: Request,
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
    expected_updated_at: datetime | None = None,
) -> Response:
    access = workspace_manager_locked(db, request, access)
    subscription = get_subscription_or_404(db, access.membership.workspace_id, subscription_id)
    check_resource_revision(db, subscription, expected_updated_at)
    route_limits.release(db, subscription)
    add_audit_log(
        db,
        action="subscription.delete",
        actor_user_id=access.user.id,
        workspace_id=access.membership.workspace_id,
        target_type="subscription",
        target_id=subscription.id,
    )
    db.delete(subscription)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)

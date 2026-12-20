from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from zoneinfo import ZoneInfo
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, or_, select, text, true
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, joinedload, selectinload, with_expression

from apps.channel_management import lock_delivery_channel, pending_test_query, trial_query
from apps.collector.enqueue import DeliveryTaskEnqueuer
from apps.collector.posts import matches_post
from apps.delivery_content import authorized_variant, content_matches, visible_post
from apps.post_content import post_permalink, public_post_id

from ..auth.origin import require_allowed_origin
from ..auth.service import add_audit_log
from ..auth.session import WorkspaceAccess, get_current_session, require_workspace_member, normalized_utc
from ..db import (
    ChannelStatus,
    DeliveryTask,
    DeliveryTaskStatus,
    SubscriptionStatus,
    TelegramChannel,
    TestDelivery,
    WorkspaceRole,
    Workspace,
    WorkspaceSourceStatus,
    WorkspaceXSource,
    XPost,
    XSource,
    XSourceStatus,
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
    "capture_busy": "截图名额已满，尚未开始截图，请稍后重试",
    "legacy_content_unverified": "旧任务的来源无法确认，已暂停，等待同一来源重新采集",
    "content_scope_unavailable": "来源授权已变化，内容不可用",
    "forward_cooldown": "普通用户跨频道每 5 分钟转发一帖，已按顺序排队",
    "post_capture_sent": "已转发 X 公开原网页截图",
    "capture_login_required": "X 要求登录或限制访问，已跳过截图",
    "capture_unavailable": "无法加载或核实 X 公开原网页，已跳过",
    "capture_timeout": "X 原网页截图超时，已跳过",
    **MEDIA_ERROR_MESSAGES,
    **{f"{code}_fallback": f"{text}，已降级为文字消息" for code, text in MEDIA_ERROR_MESSAGES.items()},
    "channel_disconnected": "频道已解除连接，待发送任务已取消",
    "source_unfollowed": "已取消关注该 X 来源，待发送任务已取消",
    "channel_not_publishable": "频道当前不具备发布权限",
    "subscription_not_active": "转发规则已暂停或删除",
    "telegram_media_fallback": "媒体发送失败，已降级为文字消息",
    "media_partial_fallback": "部分附件不可用，已发送其余内容。请打开原帖查看完整媒体",
    "delivery_preflight_timeout": "发送前准备超时，未提交给 Telegram，已跳过",
    "delivery_timeout_uncertain": "发送超时，请先到频道核对已收到的内容",
    "delivery_invalid_payload": "内容无法处理，投递失败",
    "delivery_scope_mismatch": "频道或来源与当前规则不匹配，已跳过",
    "delivery_rule_mismatch": "帖子不再符合当前转发规则，已跳过",
    "delivery_trial_pending": "同一帖子在此频道的试发尚未核对，已跳过以避免重复",
    "telegram_network_uncertain": "网络中断，无法确认 Telegram 是否已收到消息",
    "worker_reclaimed_processing_task": "Worker 中断，无法确认处理中的消息是否已发送",
    "delivery_result_uncertain": "投递过程异常，无法确认 Telegram 远端结果",
    "telegram_400": "Telegram 拒绝了消息内容",
    "telegram_401": "Telegram 身份凭据无效，请检查 Bot 配置",
    "telegram_403": "Bot 已失去频道发布权限",
    "telegram_404": "Telegram 找不到目标，请检查 Bot 配置和频道绑定",
    "telegram_408": "Telegram 请求超时，请先到频道核对",
    "telegram_429": "Telegram 限流，请查看当前状态和下次重试时间",
    "telegram_500": "Telegram 服务异常，远端结果无法确认",
    "telegram_502": "Telegram 网关异常，远端结果无法确认",
    "telegram_503": "Telegram 服务暂时不可用，远端结果无法确认",
    "telegram_504": "Telegram 网关超时，远端结果无法确认",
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
    receipt_parts: list[dict] | None = None
    content_available: bool = True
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
    review_version: str
    can_confirm_sent: bool
    can_retry: bool


class DeliveryReviewRequest(BaseModel):
    action: Literal["confirm_sent", "retry"]
    confirm_original_not_sent: bool = False
    expected_review_version: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class DeliveryPage(BaseModel):
    items: list[DeliveryResponse]
    next_cursor: str | None


def require_operator(access: WorkspaceAccess) -> None:
    if access.membership.role not in OPERATOR_ROLES:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="当前角色没有处理投递任务的权限")


def _review_version(task: DeliveryTask) -> str:
    # A later attempt can return to the same status and attempt count. The
    # review timestamp also distinguishes it from the previous manual decision.
    post = visible_post(task)
    values = (
        task.workspace_id, task.id, task.channel_id, task.status.value, str(task.attempt_count),
        task.latest_sent_trial or "", str(bool(task.trial_pending)),
        repr((task.post_id, task.variant_id, task.receipt_parts)),
        repr((post.x_post_id, post.text, post.is_reply, post.is_quote,
              post.is_repost, post.content_restricted, post.media_short_urls,
              sorted((m.position, m.id, m.media_type, m.url) for m in post.media))) if post else "hidden",
        normalized_utc(task.updated_at).isoformat(), str(task.telegram_message_id),
        normalized_utc(task.reviewed_at).isoformat() if task.reviewed_at else "",
        normalized_utc(task.channel.disconnected_at).isoformat() if task.channel.disconnected_at else "",
    )
    return sha256("|".join(values).encode("utf-8")).hexdigest()


def _check_review_version(task: DeliveryTask, payload: DeliveryReviewRequest) -> None:
    expected = payload.expected_review_version
    if expected is None:
        # Older clients can only make the first decision. They cannot show
        # that a confirmation applies to the result of a subsequent resend.
        if (task.review_action is None and task.reviewed_at is None and task.reviewed_by_user_id is None
                and not task.latest_sent_trial):
            return
    elif expected == _review_version(task):
        return
    raise HTTPException(409, "投递记录已变化，请刷新并重新核对频道中的消息")


def delivery_scope(workspace_id: str):
    return (DeliveryTask.workspace_id == workspace_id) & DeliveryTask.channel.has(
        TelegramChannel.workspace_id == workspace_id
    )


def get_delivery_or_404(
    db: Session,
    workspace_id: str,
    delivery_id: str,
    *,
    for_update: bool = False,
) -> DeliveryTask:
    query = delivery_query(for_update=for_update).where(
        DeliveryTask.id == delivery_id,
        delivery_scope(workspace_id),
    )
    if for_update:
        query = query.with_for_update()
    task = db.scalar(query)
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="投递记录不存在")
    return task


def _retry_checks():
    eligible = DeliveryTask.status.in_((DeliveryTaskStatus.failed, DeliveryTaskStatus.uncertain))
    source_enabled = select(WorkspaceXSource.id).join(XPost, XPost.x_source_id == WorkspaceXSource.x_source_id).where(
        XPost.id == DeliveryTask.post_id, WorkspaceXSource.workspace_id == DeliveryTask.workspace_id,
        WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
    ).correlate(DeliveryTask).exists()
    pending = pending_test_query(
        DeliveryTask.workspace_id, DeliveryTask.post_id, DeliveryTask.channel_id,
    ).correlate(DeliveryTask).exists()
    sent = trial_query(DeliveryTask.workspace_id, DeliveryTask.post_id, DeliveryTask.channel_id).where(
        TestDelivery.status == "sent",
    ).order_by(TestDelivery.finished_at.desc(), TestDelivery.id.desc()).limit(1).correlate(DeliveryTask)
    return (with_expression(DeliveryTask.variant_visible, authorized_variant()),
            selectinload(DeliveryTask.variant),
            with_expression(DeliveryTask.source_enabled, case((eligible, source_enabled))),
            with_expression(DeliveryTask.trial_pending, case((eligible, pending))),
            with_expression(DeliveryTask.latest_sent_trial, case((eligible, sent.scalar_subquery()))))


def delivery_query(*, for_update: bool = False):
    if for_update:
        return select(DeliveryTask).options(
            *_retry_checks(),
            selectinload(DeliveryTask.channel),
            selectinload(DeliveryTask.subscription),
            selectinload(DeliveryTask.post).selectinload(XPost.source),
            selectinload(DeliveryTask.post).selectinload(XPost.media),
        )
    return select(DeliveryTask).options(*_loads())


def _loads():
    post_load = joinedload(DeliveryTask.post)
    return (
        *_retry_checks(),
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


def _retry_blocker(task: DeliveryTask) -> str | None:
    rule = task.subscription
    if rule is None or rule.status != SubscriptionStatus.active:
        return "转发规则已暂停或删除，不能重新发送"
    if task.channel.status != ChannelStatus.active or not task.channel.bot_can_post:
        return "频道发布权限不可用，不能重新发送"
    if task.trial_pending:
        return "同帖试发仍在发送或待核对，请先核对目标频道和试发记录"
    if not task.source_enabled or task.post.source.status != XSourceStatus.active:
        return "来源已停用或取消关注，请先检查 X 账号"
    content = visible_post(task)
    if content is None:
        return "来源授权已变化或无法核实，不能重新发送"
    if (rule.workspace_id != task.workspace_id or rule.channel_id != task.channel_id
            or rule.x_source_id != content.x_source_id or not matches_post(rule, content)):
        return "帖子已不符合当前转发规则，请核对规则和内容"
    return None


def delivery_response(task: DeliveryTask) -> DeliveryResponse:
    content = visible_post(task)
    post = content or task.post
    media = content.media if content is not None else []
    source = post.source
    displayed_message_id = task.telegram_message_id or task.previous_telegram_message_id
    retry_candidate = (
        task.status in {DeliveryTaskStatus.failed, DeliveryTaskStatus.uncertain}
        and task.telegram_message_id is None
        and task.sent_at is None
    )
    blocker = _retry_blocker(task) if retry_candidate else None
    can_retry = retry_candidate and not blocker
    error_message = ERROR_MESSAGES.get(
        task.last_error_code,
        "投递失败，请查看错误码" if task.last_error_code else None,
    )
    if task.status == DeliveryTaskStatus.sent and task.review_action == "confirm_sent":
        error_message = "已人工确认频道完整收到，原记录曾处于待核对状态"
    elif blocker:
        error_message = "。".join(filter(None, (error_message, blocker)))
    elif can_retry and task.latest_sent_trial:
        error_message = "。".join(filter(None, (error_message, "此频道已有同帖试发成功记录，请核对后再操作")))
    return DeliveryResponse(
        id=task.id,
        status=task.status,
        channel_id=task.channel.id,
        channel_title=task.channel.title,
        channel_username=task.channel.username,
        x_source_id=source.id,
        x_source_username=source.username,
        x_source_display_name=source.display_name,
        x_post_id=public_post_id(post.x_post_id),
        post_text=content.text if content else "来源授权已变化或无法核实，已隐藏正文与附件。",
        content_available=content is not None,
        receipt_parts=task.receipt_parts,
        x_created_at=post.x_created_at,
        received_at=post.created_at,
        is_reply=bool(content and content.is_reply),
        is_quote=bool(content and content.is_quote),
        is_repost=bool(content and content.is_repost),
        media_count=len(media),
        media=[{"type": item.media_type, "url": item.url, "preview_url": item.preview_image_url or (item.url if item.media_type == "photo" else None), "alt_text": item.alt_text, "width": item.width, "height": item.height} for item in sorted(media, key=lambda item: item.position)],
        include_images=task.include_images,
        attempt_count=task.attempt_count,
        next_attempt_at=task.next_attempt_at,
        last_error_code=task.last_error_code,
        error_message=error_message,
        telegram_message_id=task.telegram_message_id,
        previous_telegram_message_id=task.previous_telegram_message_id,
        x_post_url=post_permalink(source.username, post.x_post_id),
        telegram_message_url=telegram_message_url(task.channel, displayed_message_id),
        sent_at=normalized_utc(task.sent_at) if task.sent_at else None,
        enqueued_at=task.enqueued_at,
        created_at=task.created_at,
        updated_at=task.updated_at,
        review_action=task.review_action,
        reviewed_by_user_id=task.reviewed_by_user_id,
        reviewed_at=task.reviewed_at,
        review_version=_review_version(task),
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
    workspace_id = access.membership.workspace_id
    query = delivery_query().where(delivery_scope(workspace_id))
    if status_filter is not None:
        query = query.where(DeliveryTask.status == status_filter)
    tasks = db.scalars(query.order_by(DeliveryTask.created_at.desc(), DeliveryTask.id.desc()).limit(limit)).all()
    return [delivery_response(task) for task in tasks]


def _day_bounds(db: Session, workspace_id: str, day: date) -> tuple[datetime, datetime]:
    zone = ZoneInfo(db.scalar(select(Workspace.timezone).where(Workspace.id == workspace_id)))
    return (datetime.combine(day, time.min, zone).astimezone(timezone.utc),
            datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(timezone.utc))


def _history(workspace_id: str, channel_id: str | None, source_id: str | None, search: str):
    query = select(DeliveryTask).where(delivery_scope(workspace_id))
    if channel_id is not None:
        query = query.where(DeliveryTask.channel_id == channel_id)
    joined_post = False
    if source_id is not None:
        query = query.join(DeliveryTask.post).where(XPost.x_source_id == source_id)
        joined_post = True
    if search.strip():
        term = search.strip()
        query = query.join(DeliveryTask.channel)
        if not joined_post:
            query = query.join(DeliveryTask.post)
        query = query.join(XPost.source).where(or_(
            TelegramChannel.title.icontains(term, autoescape=True),
            XSource.username.icontains(term, autoescape=True),
            XSource.display_name.icontains(term, autoescape=True),
            content_matches(term),
            XPost.x_post_id.icontains(term, autoescape=True),
        ))
    return query


class ForwardingLog(DeliveryPage):
    counts: dict[str, int]
    next_before: datetime | None


@router.get("/log", response_model=ForwardingLog)
def forwarding_log(
    status_filter: DeliveryTaskStatus | None = Query(default=None, alias="status"),
    channel_id: str | None = Query(default=None, max_length=36),
    source_id: str | None = Query(default=None, max_length=36),
    updated_day: date | None = Query(default=None, ge=date(1970, 1, 1), le=date(9998, 12, 31)),
    search: str = Query(default="", max_length=200),
    cursor: str | None = Query(default=None, min_length=1, max_length=36),
    before: datetime | None = None,
    limit: int = Query(default=6, ge=1, le=50),
    access: WorkspaceAccess = Depends(require_workspace_member),
    db: Session = Depends(get_db),
) -> ForwardingLog:
    """One current outcome per post and destination, including tasks with no sent_at."""
    workspace_id = access.membership.workspace_id
    query = _history(workspace_id, channel_id, source_id, search)
    if updated_day is not None:
        start, end = _day_bounds(db, workspace_id, updated_day)
        query = query.where(DeliveryTask.updated_at >= start, DeliveryTask.updated_at < end)
    # Count the full filtered result before applying the selected tab or a page boundary.
    totals = query.with_only_columns(*(
        func.count().filter(DeliveryTask.status == state).label(state.value) for state in DeliveryTaskStatus
    )).subquery()
    if status_filter is not None:
        query = query.where(DeliveryTask.status == status_filter)
    if (cursor is None) != (before is None):
        raise HTTPException(422, "分页信息不完整，请刷新日志")
    if cursor is not None:
        if not db.scalar(_history(workspace_id, None, None, "").with_only_columns(DeliveryTask.id)
                         .where(DeliveryTask.id == cursor)):
            raise HTTPException(404, "分页位置已变化，请刷新日志")
        # Use the original page boundary even if that task just completed or was retried.
        try:
            stamp = normalized_utc(before).astimezone(timezone.utc)
        except (OverflowError, ValueError, OSError) as exc:
            raise HTTPException(422, "分页时间无效，请刷新日志") from exc
        query = query.where(or_(
            DeliveryTask.updated_at < stamp,
            and_(DeliveryTask.updated_at == stamp, DeliveryTask.id < cursor),
        ))
    # One SQL snapshot for the counts and rows, including an empty selected tab.
    order = (DeliveryTask.updated_at.desc(), DeliveryTask.id.desc())
    page = query.with_only_columns(DeliveryTask.id).order_by(*order).limit(limit + 1).subquery()
    rows = db.execute(
        select(DeliveryTask, totals).select_from(totals).outerjoin(page, true())
        .outerjoin(DeliveryTask, DeliveryTask.id == page.c.id).options(*_loads()).order_by(*order)
    ).all()
    counts = {state.value: rows[0]._mapping[state.value] for state in DeliveryTaskStatus}
    tasks = [row[0] for row in rows if row[0] is not None]
    anchor = tasks[limit - 1] if len(tasks) > limit else None
    return ForwardingLog(
        counts=counts, items=[delivery_response(task) for task in tasks[:limit]],
        next_cursor=anchor.id if anchor else None,
        next_before=normalized_utc(anchor.updated_at) if anchor else None,
    )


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
    query = _history(workspace_id, channel_id, source_id, search).options(*_loads())
    if delivery_id is not None:
        query = query.where(DeliveryTask.id == delivery_id)
    if sent_day is not None:
        start, end = _day_bounds(db, workspace_id, sent_day)
        query = query.where(DeliveryTask.sent_at >= start, DeliveryTask.sent_at < end)
    if status_filter is not None:
        query = query.where(DeliveryTask.status == status_filter)
    if cursor is not None:
        anchor = db.scalar(select(DeliveryTask).where(DeliveryTask.id == cursor, delivery_scope(workspace_id)))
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
    workspace_id, user_id, member_id = access.membership.workspace_id, access.user.id, access.membership.id
    # Discard the dependency's identity-map snapshot before waiting for the
    # write lock. SQLite ignores SELECT FOR UPDATE and needs a write transaction.
    db.rollback()
    try:
        if db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        else:
            lock_delivery_channel(db, delivery_id, workspace_id=workspace_id)
        task = get_delivery_or_404(db, workspace_id, delivery_id, for_update=True)
    except OperationalError as exc:
        raise HTTPException(409, "投递记录正在变更，请刷新后重新核对") from exc
    user = get_current_session(request, db).user
    if user.id != user_id:
        raise HTTPException(401, "登录身份已变化，请刷新后重试")
    access = require_workspace_member(workspace_id, user, db)
    if not user.is_platform_admin and access.membership.id != member_id:
        raise HTTPException(403, "工作空间授权已变化，请刷新后重新核对")
    require_operator(access)
    if task.status == DeliveryTaskStatus.uncertain and access.membership.role not in MANAGER_ROLES:
        raise HTTPException(403, "只有所有者或管理员可以处理不确定投递")
    _check_review_version(task, payload)
    now = datetime.now(timezone.utc)
    if task.reviewed_at:
        now = max(now, normalized_utc(task.reviewed_at) + timedelta(microseconds=1))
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
    if not payload.confirm_original_not_sent:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="必须确认原消息未发送，避免重复投递")
    if task.telegram_message_id is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="该任务已记录 Telegram Message ID，不能自动重发")
    if task.sent_at is not None:
        raise HTTPException(409, "该任务已记录发送时间，不能自动重发")
    if blocker := _retry_blocker(task):
        raise HTTPException(409, blocker)

    task.previous_telegram_message_id = task.telegram_message_id or task.previous_telegram_message_id
    task.telegram_message_id = None
    task.receipt_parts = None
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

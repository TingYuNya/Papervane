from __future__ import annotations

import logging
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from math import ceil
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, StrictBool, field_validator
from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, aliased, selectinload

from apps.bot.telegram_api import TelegramApiError, TelegramPreflightError, TelegramPreflightTimeout
from apps.channel_management import lock_channel, pending_test_review
from apps.collector.posts import subscription_matches
from apps.delivery_content import authorized_variant, visible_post
from apps.forward_cooldown import defer_channel, release_trial, trial_deadline
from apps.post_content import post_permalink, public_post_id
from apps.runtime_guard import OperationTimeout, deadline, log_skip
from apps.worker.media import MediaPreparationError
from apps.worker.post_capture import CaptureUnavailable
from apps.worker.sender import (
    DeliveryMedia, DeliveryPayload, MessageSender, TELEGRAM_TEXT_LIMIT,
    delivery_text, prepare_media, preview_messages, publication_time, split_text,
)

from ..auth.origin import require_allowed_origin
from ..auth.service import add_audit_log
from ..auth.session import WorkspaceAccess, get_current_session, normalized_utc, require_workspace_member
from ..db import DeliveryTask, DeliveryTaskStatus, XPost
from ..db import ChannelStatus, TelegramChannel, TelegramUser, TestDelivery, Workspace, WorkspaceMember, WorkspaceRole, WorkspaceXSource, WorkspaceSourceStatus, XSource, XSourceStatus, get_db
from .deliveries import ERROR_MESSAGES, get_delivery_or_404, telegram_message_url

LOGGER = logging.getLogger("test-delivery")
router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}/test-deliveries", tags=["test-deliveries"])
REVIEW_REQUIRED = "这条帖子在目标频道的投递仍待核对。请先核对频道和投递记录，或改用其他测试频道。"
TEST_ERRORS = {
    **ERROR_MESSAGES,
    "post_capture_sent": "已发送 X 公开原帖截图",
    "capture_login_required": "原帖要求登录，本次未截图或发送",
    "capture_unavailable": "无法加载公开原帖，本次未发送",
    "capture_timeout": "原帖截图超时，本次未发送",
    "trial_cooldown": "账号转发冷却中，本次未发送。请稍后重新预览",
    "telegram_429": "Telegram 限流，本次测试未自动重试",
    "test_delivery_expired": "预览已过期，请重新生成",
    "test_delivery_interrupted": "测试发送未及时返回，请检查频道消息，勿盲目重发",
    "test_delivery_failed": "测试发送失败",
    "test_delivery_preflight_timeout": "发送准备超时，尚未发送。请重新预览",
    "test_delivery_revoked": "发送条件已变化，请检查频道权限和规则来源",
    "test_delivery_review_required": REVIEW_REQUIRED,
    "test_delivery_active": "这条帖子正在排队或转发到该频道，请等待转发结束后再试。",
    "trial_review_required": "该帖子在目标频道有试发正在发送或待核对，请先核对频道和试发记录，勿重复试发。",
    "trial_confirm_sent": "已人工核对并标记为已发送，未重复发送。",
    "trial_confirm_not_sent": "已人工核对并确认未发出。如需试发，请重新生成预览。",
    "trial_late_receipt": "收到迟到的 Telegram 消息回执，之前的未发送确认已失效",
}


class _TestUnavailable(RuntimeError):
    code = "test_delivery_revoked"


class _ReviewRequired(_TestUnavailable):
    def __init__(self, code: str):
        self.code = code


class _TrialCooldown(HTTPException):
    def __init__(self, until: datetime, now: datetime):
        wait = max(1, ceil((until - now).total_seconds()))
        super().__init__(429, f"账号或频道发送受限，请等待 {wait} 秒后重新预览并确认试发",
                         headers={"Retry-After": str(wait)})


def trial_blocker(db: Session, workspace_id: str, sample_id: str | None, channel_id: str, *,
                  exclude_id: str | None = None) -> str | None:
    # Samples from different channels can represent the same post at this destination.
    sample = aliased(DeliveryTask)
    row = db.execute(select(sample.post_id, DeliveryTask.status).outerjoin(DeliveryTask, and_(
        DeliveryTask.workspace_id == workspace_id, DeliveryTask.channel_id == channel_id,
        DeliveryTask.post_id == sample.post_id,
    )).where(sample.id == sample_id, sample.workspace_id == workspace_id)).one_or_none()
    if row is None:
        return "test_delivery_revoked"
    if row.status == DeliveryTaskStatus.uncertain:
        return "test_delivery_review_required"
    if row.status in {DeliveryTaskStatus.queued, DeliveryTaskStatus.processing}:
        return "test_delivery_active"
    if pending_test_review(db, workspace_id, row.post_id, channel_id, exclude_id=exclude_id):
        return "trial_review_required"
    return None


class RuleDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x_source_id: UUID
    include_originals: StrictBool
    include_quotes: StrictBool
    include_replies: StrictBool
    include_reposts: StrictBool
    include_images: StrictBool
    require_image: StrictBool
    require_video: StrictBool = False


class PrepareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_delivery_id: UUID
    channel_id: UUID
    rule_draft: RuleDraft | None = None


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: Literal[True]

    @field_validator("confirmed", mode="before")
    @classmethod
    def require_explicit_confirmation(cls, value):
        if value is not True:
            raise ValueError("请先确认本次操作")
        return value


class ReviewRequest(ConfirmRequest):
    action: Literal["confirm_sent", "confirm_not_sent"]


class TestDeliveryResponse(BaseModel):
    receipt_parts: list[dict] | None = None
    id: str
    status: Literal["prepared", "sending", "sent", "failed", "uncertain", "expired"]
    channel_id: str
    channel_title: str
    source_delivery_id: str
    post_text: str
    post_url: str
    template_layout: Literal["auto", "text_first"]
    include_images: bool
    rule_draft: RuleDraft | None = None
    media_types: list[str]
    media: list[dict]
    messages: list[dict]
    created_at: datetime
    expires_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    error_code: str | None
    error_message: str | None
    telegram_message_url: str | None
    can_send: bool
    can_confirm_not_sent: bool


def manager(request: Request, access: WorkspaceAccess = Depends(require_workspace_member)) -> WorkspaceAccess:
    if access.user.telegram_id <= 0 and not getattr(request.app.state, "isolated_preview", False):
        raise HTTPException(403, "演示账号不能向真实频道发送测试消息")
    if access.membership.role not in {WorkspaceRole.owner, WorkspaceRole.admin}:
        raise HTTPException(403, "只有所有者或管理员可以测试发送")
    return access


def query(access: WorkspaceAccess):
    return select(TestDelivery).where(
        TestDelivery.workspace_id == access.membership.workspace_id,
        TestDelivery.created_by_user_id == access.user.id,
    ).options(selectinload(TestDelivery.channel))


def lookup(db: Session, access: WorkspaceAccess, delivery_id: str) -> TestDelivery:
    record = db.scalar(query(access).where(TestDelivery.id == delivery_id))
    if record is None:
        raise HTTPException(404, "测试记录不存在")
    return record


def audit(db: Session, record: TestDelivery, action: str) -> None:
    add_audit_log(db, action=f"test_delivery.{action}", actor_user_id=record.created_by_user_id,
                  workspace_id=record.workspace_id, target_type="test_delivery", target_id=record.id)


def payload_from(record: TestDelivery) -> DeliveryPayload:
    data = record.snapshot
    allowed = (data.get("capture_allowed") is True and data.get("include_images") is True
               and data.get("content_restricted") is False and not data.get("snapshot_redacted"))
    return DeliveryPayload(chat_id=data["chat_id"], text_chunks=tuple(data["text_chunks"]),
                           cache_scope=data.get("variant_id"),
                           post_url=data["post_url"], reply_markup={},
                           published_label=data.get("published_label"), bot_username=data.get("bot_username"),
                           media=tuple(DeliveryMedia(**item) for item in data["media"]),
                           template_layout=data["template_layout"], author_label=data.get("author_label"),
                           warning_code=data.get("warning_code"), capture_allowed=allowed,
                           capture_required=allowed and data.get("capture_required") is True)


def publishable(record: TestDelivery) -> bool:
    channel = record.channel
    return (not record.snapshot.get("snapshot_redacted")
            and (not channel.disconnected_at or normalized_utc(channel.disconnected_at) < normalized_utc(record.created_at))
            and channel.workspace_id == record.workspace_id and channel.status == ChannelStatus.active and channel.bot_can_post
            and channel.telegram_chat_id == record.snapshot["chat_id"])


def unchanged_visibility(db: Session, record: TestDelivery, *, for_update: bool = False) -> bool:
    if record.snapshot.get("verified_scope") is not True:
        return False
    statement = select(XPost.content_restricted).join(DeliveryTask, DeliveryTask.post_id == XPost.id).where(
        DeliveryTask.id == record.source_delivery_id, DeliveryTask.workspace_id == record.workspace_id,
        DeliveryTask.content_verified.is_(True), DeliveryTask.variant_id == record.snapshot.get("variant_id"),
        or_(and_(DeliveryTask.variant_id.is_(None), XPost.content_verified.is_(True)), authorized_variant()),
    )
    restricted = db.scalar(statement.with_for_update(of=XPost) if for_update else statement)
    return restricted is not None and restricted == record.snapshot.get("content_restricted", False)


def draft_source_available(db: Session, workspace_id: str, draft: dict | None) -> bool:
    if draft is None:
        return True
    return db.scalar(select(WorkspaceXSource.id).join(XSource, XSource.id == WorkspaceXSource.x_source_id).where(
        WorkspaceXSource.workspace_id == workspace_id, WorkspaceXSource.x_source_id == draft["x_source_id"],
        WorkspaceXSource.status == WorkspaceSourceStatus.enabled, XSource.status == XSourceStatus.active)) is not None


def reconcile(db: Session, record: TestDelivery) -> None:
    now = datetime.now(timezone.utc)
    status, code = None, None
    if record.status == "prepared" and normalized_utc(record.expires_at) <= now:
        status, code = "expired", "test_delivery_expired"
    elif record.status == "sending" and record.started_at and normalized_utc(record.started_at) <= now - timedelta(minutes=15):
        status, code = "uncertain", "test_delivery_interrupted"
    if status:
        result = db.execute(update(TestDelivery).where(TestDelivery.id == record.id, TestDelivery.status == record.status)
                            .values(status=status, error_code=code, finished_at=now))
        if result.rowcount:
            audit(db, record, status)
        db.commit()
        db.refresh(record)


def response(record: TestDelivery, db: Session) -> TestDeliveryResponse:
    data = record.snapshot
    # An old snapshot can predate redaction. Never return its text, media or rendered messages.
    visible = data.get("snapshot_redacted") is True or unchanged_visibility(db, record)
    if not visible:
        data = {**data, "post_text": "原帖已不可用或公开状态发生变化，已隐藏预览。", "post_url": "", "media": []}
    preview = payload_from(record) if visible else None
    if preview and preview.needs_capture:
        data = {**data, "media": [{"media_type": "photo", "alt_text": "发送时截取 X 公开原帖"}]}
    blocked = trial_blocker(db, record.workspace_id, record.source_delivery_id, record.channel_id,
                            exclude_id=record.id) if record.status == "prepared" else None
    error = TEST_ERRORS.get(record.error_code, "测试发送失败" if record.error_code else None)
    if record.status == "uncertain":
        detail = TEST_ERRORS.get(record.error_code)
        error = (f"{detail.rstrip('。')}。请先到频道核对，勿直接重发" if detail
                 else "消息可能已部分或全部发出，请先到频道核对，勿直接重发")
    elif blocked:
        error = TEST_ERRORS[blocked]
    return TestDeliveryResponse(
        receipt_parts=record.receipt_parts,
        id=record.id, status=record.status, channel_id=record.channel_id, channel_title=data["channel_title"],
        source_delivery_id=data["source_delivery_id"], post_text=data["post_text"], post_url=data["post_url"],
        template_layout=data["template_layout"], include_images=data["include_images"], rule_draft=data.get("rule_draft"),
        media_types=[item["media_type"] for item in data["media"]],
        media=[{"type": item["media_type"], "url": item.get("url"),
                "preview_url": item.get("preview_url") or (item.get("url") if item["media_type"] == "photo" else None),
                "alt_text": item.get("alt_text"), "width": item.get("width"), "height": item.get("height")}
               for item in data["media"]],
        messages=preview_messages(preview) if preview else [],
        created_at=normalized_utc(record.created_at), expires_at=normalized_utc(record.expires_at),
        started_at=normalized_utc(record.started_at) if record.started_at else None,
        finished_at=normalized_utc(record.finished_at) if record.finished_at else None,
        error_code=record.error_code, error_message=error,
        telegram_message_url=telegram_message_url(record.channel, record.telegram_message_id),
        can_confirm_not_sent=record.status == "uncertain" and record.telegram_message_id is None,
        can_send=(record.status == "prepared" and not blocked and normalized_utc(record.expires_at) > datetime.now(timezone.utc)
                  and visible and publishable(record)
                  and draft_source_available(db, record.workspace_id, data.get("rule_draft"))),
    )


@router.get("", response_model=list[TestDeliveryResponse])
def list_tests(access: WorkspaceAccess = Depends(manager), db: Session = Depends(get_db),
               offset: int = Query(0, ge=0, le=2**63 - 1), limit: int = Query(10, ge=1, le=10)):
    records = db.scalars(query(access).order_by(TestDelivery.created_at.desc(), TestDelivery.id.desc())
                         .offset(offset).limit(limit)).all()
    for record in records:
        reconcile(db, record)
    return [response(record, db) for record in records]


@router.post("", response_model=TestDeliveryResponse, dependencies=[Depends(require_allowed_origin)])
def prepare_test(payload: PrepareRequest, request: Request, access: WorkspaceAccess = Depends(manager), db: Session = Depends(get_db)):
    if request.app.state.test_delivery_api is None:
        raise HTTPException(503, "尚未配置 Telegram Bot，无法测试发送")
    source = get_delivery_or_404(db, access.membership.workspace_id, str(payload.source_delivery_id))
    channel = db.scalar(select(TelegramChannel).where(TelegramChannel.id == str(payload.channel_id), TelegramChannel.workspace_id == access.membership.workspace_id))
    if channel is None:
        raise HTTPException(404, "频道不存在")
    if channel.status != ChannelStatus.active or not channel.bot_can_post:
        raise HTTPException(409, "频道当前不具备发布权限")
    if blocked := trial_blocker(db, channel.workspace_id, source.id, channel.id):
        raise HTTPException(409, TEST_ERRORS[blocked])
    workspace = db.get(Workspace, access.membership.workspace_id)
    post = visible_post(source)
    if post is None:
        raise HTTPException(409, "来源授权已变化或无法核实，请选择已核实的新帖子")
    draft = payload.rule_draft.model_dump(mode="json") if payload.rule_draft else None
    if draft is not None:
        if post.x_source_id != draft["x_source_id"]:
            raise HTTPException(404, "样本投递不属于当前规则来源")
        if not draft_source_available(db, workspace.id, draft):
            raise HTTPException(409, "规则来源当前未启用关注或已失效")
        if not subscription_matches(payload.rule_draft, is_reply=post.is_reply, is_quote=post.is_quote,
                                    is_repost=post.is_repost, has_image=any(item.media_type == "photo" for item in post.media),
                                    has_video=any(item.media_type == "video" for item in post.media)):
            raise HTTPException(422, "样本不匹配当前规则草稿，无法测试发送")
    include_images = payload.rule_draft.include_images if payload.rule_draft else source.include_images
    if not public_post_id(post.x_post_id):
        raise HTTPException(422, "无法核实原帖链接，请更换样本")
    post_url = post_permalink(post.source.username, post.x_post_id)
    media = [{"media_type": {"video": "video", "animated_gif": "animation"}.get(item.media_type, "photo"), "url": item.url,
              "preview_url": item.preview_image_url or (item.url if item.media_type == "photo" else None),
              "alt_text": item.alt_text, "width": item.width, "height": item.height}
             for item in sorted(post.media, key=lambda item: item.position)
             if include_images and item.media_type in {"photo", "video", "animated_gif"} and item.url]
    capture_allowed = include_images and not post.content_restricted
    capture_required = capture_allowed and bool(post.capture_required)
    if not capture_required and not post.text.strip() and not (include_images and post.media):
        raise HTTPException(422, "这条记录没有可发送的正文或媒体")
    warning = None
    if include_images and len(media) < len(post.media):
        warning = "media_partial_fallback" if media else "media_url_invalid_fallback"
    now = datetime.now(timezone.utc)
    record = TestDelivery(workspace_id=workspace.id, created_by_user_id=access.user.id, channel_id=channel.id,
        source_delivery_id=source.id, created_at=now, expires_at=now + timedelta(minutes=5), status="prepared",
        snapshot={"source_delivery_id": source.id, "channel_title": channel.title, "chat_id": channel.telegram_chat_id,
                  "verified_scope": True, "variant_id": source.variant_id,
                  "post_text": post.text, "warning_code": warning, "content_restricted": post.content_restricted,
                  "capture_allowed": capture_allowed, "capture_required": capture_required,
                  "text_chunks": list(split_text(delivery_text(post.text, post.media_short_urls), TELEGRAM_TEXT_LIMIT)), "post_url": post_url,
                  "author_label": f"{post.source.display_name} · X / {post.source.username}",
                  "published_label": publication_time(post.x_created_at),
                  "bot_username": request.app.state.settings.telegram_bot_username,
                  "media": media, "template_layout": channel.template_layout or workspace.template_layout, "include_images": include_images, "rule_draft": draft})
    db.add(record)
    try:
        db.flush()
        # SQLite now holds the write lock. On PostgreSQL lock the same post as the collector
        # so a concurrent restriction either rolls this preview back or redacts it after commit.
        if not unchanged_visibility(db, record, for_update=True):
            db.rollback()
            raise HTTPException(409, "原帖已不可用或公开状态发生变化，请重新预览")
    except OperationalError as exc:
        db.rollback()
        raise HTTPException(409, "原帖或频道正在变更，请稍后重新预览") from exc
    audit(db, record, "prepared")
    db.commit()
    return response(record, db)


@router.get("/{delivery_id}", response_model=TestDeliveryResponse)
def get_test(delivery_id: str, access: WorkspaceAccess = Depends(manager), db: Session = Depends(get_db)):
    record = lookup(db, access, delivery_id)
    reconcile(db, record)
    return response(record, db)


@router.post("/{delivery_id}/review", response_model=TestDeliveryResponse, dependencies=[Depends(require_allowed_origin)])
def review_test(delivery_id: str, payload: ReviewRequest, request: Request,
                access: WorkspaceAccess = Depends(manager), db: Session = Depends(get_db)):
    workspace_id, user_id, member_id = access.membership.workspace_id, access.user.id, access.membership.id
    # Serialize decisions with delayed receipts, then recheck live authority after the wait.
    db.rollback()
    try:
        if db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        record = db.scalar(select(TestDelivery).where(
            TestDelivery.id == delivery_id, TestDelivery.workspace_id == workspace_id,
            TestDelivery.created_by_user_id == user_id,
        ).with_for_update())
    except OperationalError as exc:
        raise HTTPException(409, "试发记录正在变更，请刷新后重新核对") from exc
    if record is None:
        raise HTTPException(404, "测试记录不存在")
    current = get_current_session(request, db).user
    if current.id != user_id:
        raise HTTPException(401, "登录身份已变化，请刷新后重试")
    access = manager(request, require_workspace_member(workspace_id, current, db))
    if not current.is_platform_admin and access.membership.id != member_id:
        raise HTTPException(403, "工作空间授权已变化，请刷新后重新核对")
    if record.status != "uncertain":
        raise HTTPException(409, "仅可处理待核对的试发，请刷新记录")
    if payload.action == "confirm_not_sent" and record.telegram_message_id is not None:
        raise HTTPException(409, "已收到至少一条消息的回执，不能标记为未发送。请到频道核对。")

    # Keep the frozen preview and original send times intact. Only audit known codes.
    reason = record.error_code if record.error_code in TEST_ERRORS else "unknown"
    audit(db, record, f"review_reason.{reason}")
    audit(db, record, payload.action)
    record.status = "sent" if payload.action == "confirm_sent" else "failed"
    record.error_code = f"trial_{payload.action}"
    if record.status == "failed":
        release_trial(db, record)
    db.commit()
    return response(record, db)


def finish(db: Session, record: TestDelivery, status: str, code: str | None = None) -> None:
    result = db.execute(update(TestDelivery).where(TestDelivery.id == record.id, TestDelivery.status == "sending")
                        .values(status=status, error_code=code, finished_at=datetime.now(timezone.utc)))
    if result.rowcount:
        if status == "failed":
            release_trial(db, record)
        audit(db, record, status)
    db.commit()
    db.refresh(record)


@router.post("/{delivery_id}/send", response_model=TestDeliveryResponse, dependencies=[Depends(require_allowed_origin)])
def send_test(delivery_id: str, payload: ConfirmRequest, request: Request,
              access: WorkspaceAccess = Depends(manager), db: Session = Depends(get_db)):
    record = lookup(db, access, delivery_id)
    reconcile(db, record)
    if record.status != "prepared":
        return response(record, db)
    if request.app.state.test_delivery_api is None:
        raise HTTPException(503, "尚未配置 Telegram Bot，无法测试发送")
    # A database write lock serializes the cooldown check across API processes and SQLite connections.
    lock_channel(db, record.channel_id)
    current_role = db.scalar(select(WorkspaceMember.role).where(
        WorkspaceMember.workspace_id == record.workspace_id, WorkspaceMember.user_id == access.user.id))
    platform_owner = db.scalar(select(TelegramUser.is_platform_admin).where(TelegramUser.id == access.user.id))
    if not platform_owner and current_role not in {WorkspaceRole.owner, WorkspaceRole.admin}:
        raise HTTPException(403, "当前角色已无测试发送权限")
    db.refresh(record)
    db.refresh(record.channel)
    if record.status != "prepared":
        db.rollback()
        return response(record, db)
    now = datetime.now(timezone.utc)
    if normalized_utc(record.expires_at) <= now:
        reconcile(db, record)
        return response(record, db)
    if not draft_source_available(db, record.workspace_id, record.snapshot.get("rule_draft")):
        raise HTTPException(409, "规则来源当前未启用关注或已失效，请重新预览")
    if not publishable(record):
        raise HTTPException(409, "频道发布权限或目标已发生变化，请重新预览")
    if not unchanged_visibility(db, record):
        raise HTTPException(409, "原帖已不可用或公开状态发生变化，请重新预览")
    recent = db.scalar(select(TestDelivery).where(
        TestDelivery.channel_id == record.channel_id,
        or_(and_(not platform_owner, TestDelivery.started_at > now - timedelta(seconds=60)),
            and_(TestDelivery.status == "sending", TestDelivery.started_at > now - timedelta(minutes=15))),
    ).order_by(TestDelivery.started_at.desc()).limit(1))
    if recent and recent.status == "sending":
        raise HTTPException(429, "该频道正在试发，请等待上次试发结束")
    channel_until = normalized_utc(recent.started_at) + timedelta(seconds=60) if recent else None
    if blocked := trial_blocker(db, record.workspace_id, record.source_delivery_id, record.channel_id,
                                exclude_id=record.id):
        raise HTTPException(409, TEST_ERRORS[blocked])
    sending_payload = payload_from(record)
    claimed = db.execute(update(TestDelivery).where(TestDelivery.id == record.id, TestDelivery.status == "prepared")
                          .values(status="sending", started_at=now))
    if not claimed.rowcount:
        db.rollback()
        db.refresh(record)
        return response(record, db)
    until = trial_deadline(db, record, now)
    if until or channel_until:
        db.rollback()
        if until and (not channel_until or until >= channel_until):
            raise _TrialCooldown(until, now)
        wait = ceil((channel_until - now).total_seconds())
        raise HTTPException(429, f"同一频道每 60 秒最多测试发送一次，请等待 {wait} 秒",
                            headers={"Retry-After": str(wait)})
    audit(db, record, "confirmed")
    db.commit()
    sent_any = False

    def before_request(*, reserve: bool = True) -> None:
        # Media preparation and earlier parts can take time. Recheck the claim
        # and live permissions, releasing the read transaction before network I/O.
        # This session uses expire_on_commit=False. Do not trust a cached
        # WebSession or a cached role after another request has logged out.
        db.expire_all()
        db.refresh(record)
        db.refresh(record.channel)
        try:
            current = get_current_session(request, db).user
            manager(request, require_workspace_member(record.workspace_id, current, db))
        except HTTPException:
            db.rollback()
            raise _TestUnavailable() from None
        current_time = datetime.now(timezone.utc)
        available = (
            record.status == "sending" and record.started_at is not None
            and normalized_utc(record.started_at) > current_time - timedelta(minutes=15)
            and current.id == record.created_by_user_id
            and publishable(record)
            and unchanged_visibility(db, record)
            and draft_source_available(db, record.workspace_id, record.snapshot.get("rule_draft"))
        )
        blocked = trial_blocker(db, record.workspace_id, record.source_delivery_id, record.channel_id,
                                exclude_id=record.id)
        if blocked:
            db.rollback()
            raise _ReviewRequired(blocked)
        if not available:
            db.rollback()
            raise _TestUnavailable()
        if reserve and not sent_any:
            # Long downloads and browser loads can outlive a slot or an admin grant.
            if until := trial_deadline(db, record, current_time):
                db.rollback()
                raise _TrialCooldown(until, current_time)
        db.commit()

    def receipts(message_id: int | None, parts: list[dict]) -> None:
        nonlocal sent_any
        sent_any = message_id is not None
        previous = None if len(parts) == 1 else message_id
        stored = db.execute(update(TestDelivery).where(
            TestDelivery.id == record.id, TestDelivery.telegram_message_id == previous,
        ).values(telegram_message_id=message_id, receipt_parts=parts))
        # A receipt can arrive after a stalled send was reconciled and marked absent.
        if sent_any and stored.rowcount:
            reopened = db.execute(update(TestDelivery).where(
                TestDelivery.id == record.id, TestDelivery.status == "failed",
                TestDelivery.error_code == "trial_confirm_not_sent",
            ).values(status="uncertain", error_code="trial_late_receipt"))
            if reopened.rowcount:
                audit(db, record, "late_receipt")
        db.commit()
        if not stored.rowcount:
            raise _TestUnavailable()

    sender = MessageSender(request.app.state.test_delivery_api, before_request=before_request,
                           before_capture=lambda: before_request(reserve=False), on_receipts=receipts)
    try:
        # Leave headroom before an interrupted preview ages into manual review.
        budget = min(request.app.state.settings.delivery_task_timeout_seconds, 14 * 60)
        with deadline(budget), ExitStack() as files:
            try:
                prepared = files.enter_context(prepare_media(
                    sending_payload, request.app.state.test_media_cache, allow_partial_on_transient=True,
                ))
            except MediaPreparationError as exc:
                prepared = replace(sending_payload, media=(), warning_code=f"{exc.code}_fallback",
                                   capture_required=sending_payload.capture_allowed
                                   and not any(chunk.strip() for chunk in sending_payload.text_chunks))
            result = sender.send(prepared)
        finish(db, record, "sent", result.warning_code)
    except _TrialCooldown:
        finish(db, record, "failed", "trial_cooldown")
        raise
    except CaptureUnavailable as exc:
        log_skip(LOGGER, "test.send", exc.code, task_id=delivery_id)
        finish(db, record, "failed", exc.code)
    except _TestUnavailable as exc:
        log_skip(LOGGER, "test.send", "review_required" if isinstance(exc, _ReviewRequired) else "revoked",
                 task_id=delivery_id)
        finish(db, record, "uncertain" if sent_any else "failed", exc.code)
    except TelegramPreflightError:
        log_skip(LOGGER, "test.send", "invalid_request", task_id=delivery_id)
        finish(db, record, "uncertain" if sent_any else "failed", "test_delivery_failed")
    except OperationTimeout as exc:
        db.rollback()
        log_skip(LOGGER, "test.send", "timeout", task_id=delivery_id)
        if not sent_any and isinstance(exc, TelegramPreflightTimeout):
            finish(db, record, "failed", "test_delivery_preflight_timeout")
        else:
            finish(db, record, "uncertain", "test_delivery_interrupted")
    except TelegramApiError as exc:
        log_skip(LOGGER, "test.send", "telegram_error", task_id=delivery_id)
        status = exc.error_code
        if status == 429:
            delay = exc.retry_after
            if type(delay) is not int or not 0 < delay <= 86_400:
                delay = 60
            defer_channel(db, record.channel_id, datetime.now(timezone.utc) + timedelta(seconds=delay))
        unknown = sent_any or type(status) is not int or not 400 <= status < 500
        code = f"telegram_{status}" if type(status) is int and status in {400, 401, 403, 404, 408, 429, 500, 502, 503, 504} else (
            "telegram_network_uncertain" if unknown else "test_delivery_failed"
        )
        finish(db, record, "uncertain" if unknown else "failed", code)
    except Exception:
        db.rollback()
        log_skip(LOGGER, "test.send", "unknown_result", task_id=delivery_id)
        finish(db, record, "uncertain", "delivery_result_uncertain")
    return response(record, db)

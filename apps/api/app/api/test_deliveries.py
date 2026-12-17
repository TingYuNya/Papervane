from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import select, update
from sqlalchemy.orm import Session, selectinload

from apps.bot.telegram_api import TelegramApiError
from apps.collector.posts import subscription_matches
from apps.worker.media import MediaPreparationError
from apps.worker.sender import DeliveryMedia, DeliveryPayload, MessageSender, TELEGRAM_TEXT_LIMIT, delivery_text, is_permission_error, prepare_media, preview_messages, split_text

from ..auth.origin import require_allowed_origin
from ..auth.service import add_audit_log
from ..auth.session import WorkspaceAccess, normalized_utc, require_workspace_member
from ..db import ChannelStatus, TelegramChannel, TelegramUser, TestDelivery, Workspace, WorkspaceMember, WorkspaceRole, WorkspaceXSource, WorkspaceSourceStatus, XSource, XSourceStatus, get_db
from .deliveries import ERROR_MESSAGES, get_delivery_or_404, telegram_message_url

router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}/test-deliveries", tags=["test-deliveries"])
TEST_ERRORS = {
    **ERROR_MESSAGES,
    "telegram_429": "Telegram 限流，本次测试未自动重试",
    "test_delivery_expired": "预览已过期，请重新生成",
    "test_delivery_interrupted": "测试发送未及时返回，请检查频道消息，勿盲目重发",
    "test_delivery_failed": "测试发送失败",
}


class RuleDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x_source_id: UUID
    include_originals: StrictBool
    include_quotes: StrictBool
    include_replies: StrictBool
    include_reposts: StrictBool
    include_images: StrictBool
    require_image: StrictBool


class PrepareRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_delivery_id: UUID
    channel_id: UUID
    rule_draft: RuleDraft | None = None


class ConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: Literal[True]


class TestDeliveryResponse(BaseModel):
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


def manager(access: WorkspaceAccess = Depends(require_workspace_member)) -> WorkspaceAccess:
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
    return DeliveryPayload(chat_id=data["chat_id"], text_chunks=tuple(data["text_chunks"]),
                           post_url=data["post_url"], reply_markup=data["reply_markup"],
                           media=tuple(DeliveryMedia(**item) for item in data["media"]),
                           template_layout=data["template_layout"], author_label=data.get("author_label"))


def publishable(record: TestDelivery) -> bool:
    channel = record.channel
    return (channel.status == ChannelStatus.active and channel.bot_can_post
            and channel.telegram_chat_id == record.snapshot["chat_id"])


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
    return TestDeliveryResponse(
        id=record.id, status=record.status, channel_id=record.channel_id, channel_title=data["channel_title"],
        source_delivery_id=data["source_delivery_id"], post_text=data["post_text"], post_url=data["post_url"],
        template_layout=data["template_layout"], include_images=data["include_images"], rule_draft=data.get("rule_draft"),
        media_types=[item["media_type"] for item in data["media"]],
        media=[{"type": item["media_type"], "url": item.get("url"),
                "preview_url": item.get("preview_url") or (item.get("url") if item["media_type"] == "photo" else None),
                "alt_text": item.get("alt_text"), "width": item.get("width"), "height": item.get("height")}
               for item in data["media"]],
        messages=preview_messages(payload_from(record)),
        created_at=normalized_utc(record.created_at), expires_at=normalized_utc(record.expires_at),
        started_at=normalized_utc(record.started_at) if record.started_at else None,
        finished_at=normalized_utc(record.finished_at) if record.finished_at else None,
        error_code=record.error_code, error_message=TEST_ERRORS.get(record.error_code, "测试发送失败" if record.error_code else None),
        telegram_message_url=telegram_message_url(record.channel, record.telegram_message_id),
        can_send=record.status == "prepared" and normalized_utc(record.expires_at) > datetime.now(timezone.utc) and publishable(record) and draft_source_available(db, record.workspace_id, data.get("rule_draft")),
    )


@router.get("", response_model=list[TestDeliveryResponse])
def list_tests(access: WorkspaceAccess = Depends(manager), db: Session = Depends(get_db)):
    records = db.scalars(query(access).order_by(TestDelivery.created_at.desc(), TestDelivery.id.desc()).limit(10)).all()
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
    workspace = db.get(Workspace, access.membership.workspace_id)
    post = source.post
    draft = payload.rule_draft.model_dump(mode="json") if payload.rule_draft else None
    if draft is not None:
        if post.x_source_id != draft["x_source_id"]:
            raise HTTPException(404, "样本投递不属于当前规则来源")
        if not draft_source_available(db, workspace.id, draft):
            raise HTTPException(409, "规则来源当前未启用关注或已失效")
        if not subscription_matches(payload.rule_draft, is_reply=post.is_reply, is_quote=post.is_quote,
                                    is_repost=post.is_repost, has_image=any(item.media_type == "photo" for item in post.media)):
            raise HTTPException(422, "样本不匹配当前规则草稿，无法测试发送")
    include_images = payload.rule_draft.include_images if payload.rule_draft else source.include_images
    post_url = f"https://x.com/{post.source.username}/status/{post.x_post_id}"
    media = [{"media_type": {"video": "video", "animated_gif": "animation"}.get(item.media_type, "photo"), "url": item.url,
              "preview_url": item.preview_image_url or (item.url if item.media_type == "photo" else None),
              "alt_text": item.alt_text, "width": item.width, "height": item.height}
             for item in sorted(post.media, key=lambda item: item.position)
             if include_images and item.media_type in {"photo", "video", "animated_gif"} and item.url][:10]
    if not post.text and not media:
        raise HTTPException(422, "这条记录没有可发送的正文或媒体")
    now = datetime.now(timezone.utc)
    record = TestDelivery(workspace_id=workspace.id, created_by_user_id=access.user.id, channel_id=channel.id,
        source_delivery_id=source.id, created_at=now, expires_at=now + timedelta(minutes=5), status="prepared",
        snapshot={"source_delivery_id": source.id, "channel_title": channel.title, "chat_id": channel.telegram_chat_id,
                  "post_text": post.text,
                  "text_chunks": list(split_text(delivery_text(post.text, post.media_short_urls), TELEGRAM_TEXT_LIMIT)), "post_url": post_url,
                  "author_label": f"{post.source.display_name} · X / {post.source.username}",
                  "reply_markup": {"inline_keyboard": [[{"text": "在 X 查看原帖", "url": post_url}]]},
                  "media": media, "template_layout": channel.template_layout or workspace.template_layout, "include_images": include_images, "rule_draft": draft})
    db.add(record)
    db.flush()
    audit(db, record, "prepared")
    db.commit()
    return response(record, db)


@router.get("/{delivery_id}", response_model=TestDeliveryResponse)
def get_test(delivery_id: str, access: WorkspaceAccess = Depends(manager), db: Session = Depends(get_db)):
    record = lookup(db, access, delivery_id)
    reconcile(db, record)
    return response(record, db)


def finish(db: Session, record: TestDelivery, status: str, code: str | None = None) -> None:
    result = db.execute(update(TestDelivery).where(TestDelivery.id == record.id, TestDelivery.status == "sending")
                        .values(status=status, error_code=code, finished_at=datetime.now(timezone.utc)))
    if result.rowcount:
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
    db.execute(update(TelegramChannel).where(TelegramChannel.id == record.channel_id)
               .values(updated_at=TelegramChannel.updated_at))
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
    recent = db.scalar(select(TestDelivery.id).where(TestDelivery.channel_id == record.channel_id,
                        TestDelivery.started_at > now - timedelta(seconds=60)).limit(1))
    if recent:
        raise HTTPException(429, "同一频道每 60 秒最多测试发送一次")
    claimed = db.execute(update(TestDelivery).where(TestDelivery.id == record.id, TestDelivery.status == "prepared")
                          .values(status="sending", started_at=now))
    if not claimed.rowcount:
        db.rollback()
        db.refresh(record)
        return response(record, db)
    audit(db, record, "confirmed")
    db.commit()
    db.refresh(record)
    sending_payload = payload_from(record)
    sender = MessageSender(request.app.state.test_delivery_api)

    def primary(message_id: int) -> None:
        db.execute(update(TestDelivery).where(TestDelivery.id == record.id, TestDelivery.telegram_message_id.is_(None))
                   .values(telegram_message_id=message_id))
        db.commit()
        db.refresh(record)

    try:
        try:
            with prepare_media(sending_payload, request.app.state.test_media_cache) as prepared:
                result = sender.send(prepared, on_primary_message=primary)
        except MediaPreparationError as exc:
            if not sending_payload.text_chunks:
                finish(db, record, "failed", exc.code)
                return response(record, db)
            result = sender.send_text_only(replace(sending_payload, media=()), on_primary_message=primary)
            result = replace(result, warning_code=f"{exc.code}_fallback")
        except TelegramApiError as exc:
            permission_error = is_permission_error(exc)
            if exc.error_code != 400 or permission_error or not sending_payload.media or not sending_payload.text_chunks or record.telegram_message_id is not None:
                raise
            result = sender.send_text_only(replace(sending_payload, media=()), on_primary_message=primary)
            result = replace(result, warning_code="telegram_media_fallback")
        finish(db, record, "sent", result.warning_code)
    except TelegramApiError as exc:
        unknown = record.telegram_message_id is not None or exc.error_code is None or exc.error_code >= 500
        code = "telegram_network_uncertain" if exc.error_code is None else f"telegram_{exc.error_code}" if exc.error_code in {400, 403, 429, 500, 502, 503} else "test_delivery_failed"
        finish(db, record, "uncertain" if unknown else "failed", code)
    except Exception:
        db.rollback()
        finish(db, record, "uncertain", "delivery_result_uncertain")
    return response(record, db)

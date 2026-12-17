from __future__ import annotations

import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from apps.api.app.auth.service import add_audit_log, upsert_telegram_user
from apps.api.app.auth.telegram import TelegramMiniAppUser
from apps.api.app.config import Settings
from apps.api.app.db import (
    BotPollState,
    ChannelAuthorization,
    ChannelBindingRequest,
    ChannelStatus,
    ChannelVerificationStatus,
    Database,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    TelegramUser,
    Workspace,
    WorkspaceMember,
    WorkspaceRole,
    WorkspaceSourceStatus,
    WorkspaceXSource,
    XSource,
    XSourceStatus,
)
from apps.api.app.db.models import utc_now
from apps.channel_management import lock_channel
from apps.platform_policy import lock_policy
from apps.api.app.privacy import DeletionError, erase, lock_database, prepare

from .telegram_api import TelegramApi, TelegramApiError

LOGGER = logging.getLogger("telegram-bot")
SERVICE_NAME = "telegram-bot"


def normalized_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def channel_admin_rights(*, can_post_messages: bool) -> dict[str, bool]:
    return {
        "is_anonymous": False,
        "can_manage_chat": True,
        "can_delete_messages": False,
        "can_manage_video_chats": False,
        "can_restrict_members": False,
        "can_promote_members": False,
        "can_change_info": False,
        "can_invite_users": False,
        "can_post_stories": False,
        "can_edit_stories": False,
        "can_delete_stories": False,
        "can_post_messages": can_post_messages,
        "can_edit_messages": False,
        "can_pin_messages": False,
        "can_manage_topics": False,
        "can_manage_direct_messages": False,
    }


class BotService:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        api: TelegramApi,
        *,
        request_id_factory: Callable[[], int] | None = None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.api = api
        self.request_id_factory = request_id_factory or (lambda: secrets.randbelow(2_000_000_000) + 1)
        self.bot_user_id: int | None = None
        self.bot_username: str | None = None
        self._last_permission_check = 0.0

    def initialize(self) -> None:
        me = self.api.call("getMe")
        self.bot_user_id = int(me["id"])
        self.bot_username = str(me.get("username") or "")
        webhook = self.api.call("getWebhookInfo")
        if webhook.get("url"):
            raise RuntimeError("Telegram Bot 已配置 Webhook，不能同时启动长轮询")
        with self.database.session_factory() as db:
            state = db.get(BotPollState, SERVICE_NAME)
            if state is None:
                db.add(BotPollState(service_name=SERVICE_NAME, next_update_id=0))
                db.commit()

    def poll_once(self) -> int:
        if self.bot_user_id is None:
            self.initialize()
        with self.database.session_factory() as db:
            state = db.get(BotPollState, SERVICE_NAME)
            offset = state.next_update_id if state is not None else 0
        updates = self.api.call(
            "getUpdates",
            offset=offset,
            timeout=self.settings.telegram_poll_timeout_seconds,
            allowed_updates=["message", "my_chat_member"],
        )
        processed = 0
        for update in updates:
            self.process_update(update)
            update_id = int(update["update_id"])
            with self.database.session_factory() as db:
                state = db.get(BotPollState, SERVICE_NAME)
                if state is None:
                    state = BotPollState(service_name=SERVICE_NAME)
                    db.add(state)
                state.next_update_id = max(state.next_update_id, update_id + 1)
                db.commit()
            processed += 1
        self.check_permissions_if_due()
        return processed

    def process_update(self, update: dict[str, Any]) -> None:
        message = update.get("message")
        if isinstance(message, dict):
            self._handle_message(message)
        membership = update.get("my_chat_member")
        if isinstance(membership, dict):
            self._handle_my_chat_member(membership)

    def _handle_message(self, message: dict[str, Any]) -> None:
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        if chat.get("type") != "private" or not sender.get("id"):
            return
        chat_shared = message.get("chat_shared")
        if isinstance(chat_shared, dict):
            self._handle_chat_shared(message, chat_shared)
            return
        text = str(message.get("text") or "").strip()
        shortcuts = {"打开面板": "/panel", "连接频道": "/connect", "查看状态": "/status", "待处理问题": "/problems", "使用帮助": "/help", "返回首页": "/start"}
        if text in shortcuts:
            command = shortcuts[text]
        elif text.startswith("/"):
            command = text.split(maxsplit=1)[0].split("@", 1)[0].lower()
        else:
            return
        if command == "/delete_my_data":
            self._handle_delete_my_data(message)
        elif command == "/start":
            self._handle_start(message)
        elif command == "/panel":
            self._send_panel(int(chat["id"]))
        elif command == "/connect":
            self._handle_connect(message)
        elif command == "/status":
            self._handle_status(message)
        elif command == "/problems":
            self._handle_problems(message)
        else:
            self._send_help(int(chat["id"]))

    def _handle_delete_my_data(self, message: dict[str, Any]) -> None:
        chat_id = int(message["chat"]["id"])
        sender_id = int(message["from"]["id"])
        if chat_id != sender_id:
            return
        parts = str(message.get("text") or "").strip().split()
        with self.database.session_factory() as db:
            try:
                lock_database(db)
                user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == sender_id))
                if user is None:
                    reply = "没有找到你的账户资料，无需删除。"
                elif len(parts) == 1:
                    result = prepare(db, user)
                    count = result["summary"]
                    reply = (f"将删除你的账户、全部 {count['sessions']} 个登录会话、{count['owned_workspaces']} 个独占工作空间、"
                             f"{count['channels']} 个频道及 {count['deliveries']} 条投递记录；退出 {count['shared_workspaces']} 个共享空间。\n"
                             "共享资源保留；Telegram 已发送消息不会撤回，既有备份按保留策略过期。重新登录会创建新账户。\n")
                    if result["warnings"]:
                        reply += "；".join(item["message"] for item in result["warnings"]) + "\n"
                    if result["blockers"]:
                        reply += "当前不能删除：" + "；".join(item["message"] for item in result["blockers"])
                    else:
                        reply += "确认不可恢复地删除，请在 5 分钟内发送：\n/delete_my_data " + result["token"]
                        if result["warnings"]:
                            reply += " 确认放弃核对"
                elif len(parts) == 2 or (len(parts) == 3 and parts[2] == "确认放弃核对"):
                    erase(db, user, parts[1], "删除我的数据", acknowledge_uncertain=len(parts) == 3)
                    reply = "你的平台账户资料已删除，所有登录会话已失效。Telegram 已发消息和既有备份不受影响。"
                else:
                    reply = "请先发送 /delete_my_data 获取删除预览和确认码。"
                db.commit()
            except DeletionError as exc:
                db.rollback()
                reply = str(exc)
            except SQLAlchemyError:
                db.rollback()
                reply = "数据状态正在变化，请稍后重新发送 /delete_my_data。"
        self.api.call("sendMessage", chat_id=chat_id, text=reply)

    def _telegram_user(self, db: Session, sender: dict[str, Any]) -> TelegramUser:
        payload = TelegramMiniAppUser.model_validate(
            {
                "id": int(sender["id"]),
                "first_name": str(sender.get("first_name") or "Telegram 用户"),
                "last_name": sender.get("last_name"),
                "username": sender.get("username"),
                "language_code": sender.get("language_code"),
            }
        )
        return upsert_telegram_user(db, payload)

    def _bot_workspace(self, db: Session, user: TelegramUser) -> Workspace | None:
        statement = select(Workspace)
        if not user.is_platform_admin:
            statement = statement.join(WorkspaceMember).where(WorkspaceMember.user_id == user.id)
        return db.scalar(statement.order_by((Workspace.personal_owner_user_id == user.id).desc().nulls_last(),
                                           Workspace.created_at, Workspace.id).limit(1))

    def _send_workspace_unavailable(self, chat_id: int) -> None:
        self.api.call(
            "sendMessage",
            chat_id=chat_id,
            text="你还没有加入工作空间。请向管理员获取邀请码，在面板中接受邀请后使用。",
            reply_markup={"inline_keyboard": [[{"text": "输入邀请码", "web_app": {"url": self.settings.telegram_web_app_url}}]]}
            if self.settings.telegram_web_app_url else {"remove_keyboard": True},
        )

    def _navigation_keyboard(self) -> dict[str, Any]:
        rows = []
        if self.settings.telegram_web_app_url:
            rows.append([{"text": "打开面板"}])
        rows.extend([
            [{"text": "连接频道"}, {"text": "查看状态"}],
            [{"text": "待处理问题"}, {"text": "使用帮助"}],
        ])
        return {"keyboard": rows, "resize_keyboard": True, "is_persistent": True,
                "input_field_placeholder": "选择下方功能，开始使用拾讯"}

    def _send_panel(self, chat_id: int) -> None:
        if not self.settings.telegram_web_app_url:
            self.api.call("sendMessage", chat_id=chat_id, text="管理面板暂未配置，请联系管理员。",
                          reply_markup=self._navigation_keyboard())
            return
        self.api.call(
            "sendMessage", chat_id=chat_id,
            text="点击下方按钮打开拾讯，在 Telegram 内管理来源、频道和转发规则。",
            reply_markup={"inline_keyboard": [[{
                "text": "打开拾讯", "web_app": {"url": self.settings.telegram_web_app_url},
            }]]},
        )

    def _handle_start(self, message: dict[str, Any]) -> None:
        sender = message["from"]
        chat_id = int(message["chat"]["id"])
        with self.database.session_factory() as db:
            user = self._telegram_user(db, sender)
            workspace = self._bot_workspace(db, user)
            if workspace is None:
                db.commit()
                self._send_workspace_unavailable(chat_id)
                return
            channel_count = db.scalar(
                select(func.count()).select_from(TelegramChannel).where(TelegramChannel.workspace_id == workspace.id)
            ) or 0
            active_rules = db.scalar(
                select(func.count())
                .select_from(Subscription)
                .where(Subscription.workspace_id == workspace.id, Subscription.status == SubscriptionStatus.active)
            ) or 0
            issues = db.scalar(
                select(func.count())
                .select_from(TelegramChannel)
                .where(
                    TelegramChannel.workspace_id == workspace.id,
                    TelegramChannel.status.in_([ChannelStatus.pending_verification, ChannelStatus.permission_lost]),
                )
            ) or 0
            db.commit()
        text = (
            "你好，这里是拾讯 · Papervane。\n"
            "把关注的 X 动态，送到你的 Telegram 频道。\n\n"
            f"当前工作空间：{workspace.name}\n"
            f"频道：{channel_count} 个\n"
            f"运行中的规则：{active_rules} 条\n"
            f"频道权限问题：{issues} 个\n\n"
            "先点「连接频道」，再在面板添加来源、创建并启用规则。\n"
            "已有配置？打开面板即可继续管理。"
        )
        self.api.call(
            "sendMessage",
            chat_id=chat_id,
            text=text,
            reply_markup=self._navigation_keyboard(),
        )

    def _new_binding_request(self, db: Session, user: TelegramUser, workspace: Workspace) -> ChannelBindingRequest:
        for _ in range(5):
            request_id = self.request_id_factory()
            if db.scalar(select(ChannelBindingRequest.id).where(ChannelBindingRequest.request_id == request_id)) is None:
                request = ChannelBindingRequest(
                    request_id=request_id,
                    workspace_id=workspace.id,
                    requested_by_user_id=user.id,
                    expires_at=utc_now() + timedelta(seconds=self.settings.telegram_binding_request_ttl_seconds),
                )
                db.add(request)
                db.flush()
                return request
        raise RuntimeError("无法生成唯一的 Telegram 频道绑定请求")

    def _handle_connect(self, message: dict[str, Any]) -> None:
        sender = message["from"]
        chat_id = int(message["chat"]["id"])
        with self.database.session_factory() as db:
            user = self._telegram_user(db, sender)
            workspace = self._bot_workspace(db, user)
            if workspace is None:
                db.commit()
                self._send_workspace_unavailable(chat_id)
                return
            role = db.scalar(select(WorkspaceMember.role).where(
                WorkspaceMember.workspace_id == workspace.id, WorkspaceMember.user_id == user.id))
            if not user.is_platform_admin and role not in {WorkspaceRole.owner, WorkspaceRole.admin}:
                db.commit()
                self._send_binding_error(chat_id, "只有工作空间管理员可以连接频道。")
                return
            request = self._new_binding_request(db, user, workspace)
            add_audit_log(
                db,
                action="channel.binding_requested",
                actor_user_id=user.id,
                workspace_id=workspace.id,
                target_type="channel_binding_request",
                target_id=request.id,
            )
            db.commit()
        self.api.call(
            "sendMessage",
            chat_id=chat_id,
            text="请选择要连接的频道。Telegram 只会列出你有权管理的频道；选择后服务端还会再次核验权限。",
            reply_markup={
                "keyboard": [[{
                    "text": "选择要连接的频道",
                    "request_chat": {
                        "request_id": request.request_id,
                        "chat_is_channel": True,
                        "user_administrator_rights": channel_admin_rights(can_post_messages=True),
                        "bot_administrator_rights": channel_admin_rights(can_post_messages=True),
                        "request_title": True,
                        "request_username": True,
                    },
                }], [{"text": "返回首页"}]],
                "resize_keyboard": True,
                "one_time_keyboard": True,
                "input_field_placeholder": "选择一个 Telegram 频道",
            },
        )

    def _handle_chat_shared(self, message: dict[str, Any], shared: dict[str, Any]) -> None:
        sender_id = int(message["from"]["id"])
        private_chat_id = int(message["chat"]["id"])
        request_id = int(shared.get("request_id", 0))
        telegram_chat_id = int(shared.get("chat_id", 0))
        with self.database.session_factory() as db:
            request = db.scalar(select(ChannelBindingRequest).where(ChannelBindingRequest.request_id == request_id))
            if request is None or request.completed_at is not None or normalized_utc(request.expires_at) <= utc_now():
                db.rollback()
                self._send_binding_error(private_chat_id, "连接请求已失效，请重新发送 /connect。")
                return
            user = db.get(TelegramUser, request.requested_by_user_id)
            if user is None or user.telegram_id != sender_id:
                db.rollback()
                self._send_binding_error(private_chat_id, "该连接请求不属于当前 Telegram 用户。")
                return
            workspace_id = request.workspace_id
            user_id = user.id

        try:
            chat = self.api.call("getChat", chat_id=telegram_chat_id)
            actor_member = self.api.call("getChatMember", chat_id=telegram_chat_id, user_id=sender_id)
            bot_member = self.api.call("getChatMember", chat_id=telegram_chat_id, user_id=self.bot_user_id)
        except TelegramApiError as exc:
            LOGGER.warning("channel verification failed method=%s code=%s", exc.method, exc.error_code)
            self._send_binding_error(private_chat_id, "暂时无法验证频道权限，请稍后重试 /connect。")
            return
        if chat.get("type") != "channel":
            self._send_binding_error(private_chat_id, "只能连接 Telegram 频道。")
            return
        if actor_member.get("status") not in {"creator", "administrator"}:
            self._send_binding_error(private_chat_id, "当前 Telegram 用户不是该频道管理员。")
            return
        if bot_member.get("status") != "administrator" or bot_member.get("can_post_messages") is not True:
            self._send_binding_error(private_chat_id, "Bot 尚未获得频道管理员和发布消息权限。")
            return

        with self.database.session_factory() as db:
            lock_policy(db)
            request = db.scalar(select(ChannelBindingRequest).where(ChannelBindingRequest.request_id == request_id))
            member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id))
            actor = db.get(TelegramUser, user_id)
            if actor is None or (not actor.is_platform_admin and (member is None or member.role not in {WorkspaceRole.owner, WorkspaceRole.admin})):
                db.rollback()
                self._send_binding_error(private_chat_id, "你已无当前工作空间的频道管理权限。")
                return
            if request is None or request.completed_at is not None or normalized_utc(request.expires_at) <= utc_now():
                db.rollback()
                self._send_binding_error(private_chat_id, "该连接请求已经处理。")
                return
            conflicting = db.scalar(
                select(TelegramChannel).where(
                    TelegramChannel.telegram_chat_id == telegram_chat_id,
                    TelegramChannel.workspace_id != workspace_id,
                    TelegramChannel.status.in_([ChannelStatus.active, ChannelStatus.permission_lost]),
                )
            )
            if conflicting is not None:
                db.rollback()
                self._send_binding_error(private_chat_id, "该频道已经绑定到其他工作空间。")
                return
            channel = db.scalar(
                select(TelegramChannel).where(
                    TelegramChannel.workspace_id == workspace_id,
                    TelegramChannel.telegram_chat_id == telegram_chat_id,
                )
            )
            created = channel is None
            if channel is not None:
                channel = lock_channel(db, channel.id)
                if channel.disconnected_at is not None and normalized_utc(request.created_at) <= normalized_utc(channel.disconnected_at):
                    db.rollback()
                    self._send_binding_error(private_chat_id, "频道已解除连接，请重新发送 /connect 后再选择频道。")
                    return
            if channel is None:
                channel = TelegramChannel(
                    workspace_id=workspace_id,
                    telegram_chat_id=telegram_chat_id,
                    title=str(chat.get("title") or shared.get("title") or "Telegram 频道")[:255],
                )
                db.add(channel)
                db.flush()
            channel.title = str(chat.get("title") or shared.get("title") or channel.title)[:255]
            channel.username = (str(chat.get("username") or shared.get("username") or "").lower() or None)
            photo = chat.get("photo")
            file_id = photo.get("small_file_id") if isinstance(photo, dict) else None
            channel.avatar_file_id = file_id if isinstance(file_id, str) and 0 < len(file_id) <= 512 else None
            channel.bot_can_post = True
            channel.status = ChannelStatus.active
            channel.last_permission_checked_at = utc_now()
            channel.permission_lost_at = None
            authorization = db.scalar(
                select(ChannelAuthorization).where(
                    ChannelAuthorization.channel_id == channel.id,
                    ChannelAuthorization.telegram_user_id == user_id,
                )
            )
            if authorization is None:
                authorization = ChannelAuthorization(channel_id=channel.id, telegram_user_id=user_id)
                db.add(authorization)
            authorization.telegram_role = str(actor_member["status"])
            authorization.verification_status = ChannelVerificationStatus.verified
            authorization.verified_at = utc_now()
            authorization.last_checked_at = utc_now()
            request.completed_at = utc_now()
            add_audit_log(
                db,
                action="channel.telegram_bound" if created else "channel.telegram_reverified",
                actor_user_id=user_id,
                workspace_id=workspace_id,
                target_type="telegram_channel",
                target_id=channel.id,
            )
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                self._send_binding_error(private_chat_id, "该频道已经绑定到其他工作空间。")
                return
        self.api.call(
            "sendMessage",
            chat_id=private_chat_id,
            text=f"频道“{channel.title}”已连接，Bot 发布权限验证通过。\n\n下一步：打开面板，添加 X 来源并创建转发规则。新建规则默认暂停，请检查后手动启用。",
            reply_markup=self._navigation_keyboard(),
        )

    def _send_binding_error(self, chat_id: int, text: str) -> None:
        self.api.call("sendMessage", chat_id=chat_id, text=text, reply_markup=self._navigation_keyboard())

    def _handle_status(self, message: dict[str, Any]) -> None:
        sender = message["from"]
        chat_id = int(message["chat"]["id"])
        with self.database.session_factory() as db:
            user = self._telegram_user(db, sender)
            workspace = self._bot_workspace(db, user)
            if workspace is None:
                db.commit()
                self._send_workspace_unavailable(chat_id)
                return
            channels = list(
                db.scalars(select(TelegramChannel).where(TelegramChannel.workspace_id == workspace.id))
            )
            rules = db.scalar(
                select(func.count()).select_from(Subscription).where(Subscription.workspace_id == workspace.id)
            ) or 0
            linked_active_subscriptions = db.scalar(
                select(func.count())
                .select_from(Subscription)
                .join(WorkspaceXSource, and_(
                    WorkspaceXSource.workspace_id == Subscription.workspace_id,
                    WorkspaceXSource.x_source_id == Subscription.x_source_id,
                ))
                .join(XSource, XSource.id == Subscription.x_source_id)
                .where(
                    Subscription.workspace_id == workspace.id,
                    Subscription.status == SubscriptionStatus.active,
                    WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
                    XSource.status == XSourceStatus.active,
                    or_(WorkspaceXSource.stream_rule_id.is_not(None), XSource.stream_rule_id.is_not(None)),
                )
            ) or 0
            db.commit()
        active = sum(channel.status == ChannelStatus.active for channel in channels)
        next_step = "打开面板查看投递记录与采集健康。" if linked_active_subscriptions else "打开面板，检查 X 来源与规则是否已启用。"
        if not channels:
            next_step = "点「连接频道」，完成第一个频道的权限验证。"
        self.api.call(
            "sendMessage",
            chat_id=chat_id,
            text=(f"拾讯 · 工作空间状态\n\n当前工作空间：{workspace.name}\n"
                  f"频道：{len(channels)} 个（正常 {active} 个）\n转发规则：{rules} 条\n"
                  f"已关联采集规则的启用转发规则：{linked_active_subscriptions} 条\n"
                  "以上仅统计当前工作空间；规则已配置不代表实时连接健康。\n\n"
                  f"下一步：{next_step}"),
            reply_markup=self._navigation_keyboard(),
        )

    def _handle_problems(self, message: dict[str, Any]) -> None:
        sender = message["from"]
        chat_id = int(message["chat"]["id"])
        with self.database.session_factory() as db:
            user = self._telegram_user(db, sender)
            workspace = self._bot_workspace(db, user)
            if workspace is None:
                db.commit()
                self._send_workspace_unavailable(chat_id)
                return
            issues = list(
                db.scalars(
                    select(TelegramChannel).where(
                        TelegramChannel.workspace_id == workspace.id,
                        TelegramChannel.status.in_([ChannelStatus.pending_verification, ChannelStatus.permission_lost]),
                    )
                )
            )
            db.commit()
        if not issues:
            text = "当前没有需要处理的频道权限问题。"
        else:
            lines = ["需要处理："]
            for channel in issues[:10]:
                label = "权限已丢失" if channel.status == ChannelStatus.permission_lost else "等待验证"
                lines.append(f"• {channel.title}：{label}")
            text = "\n".join(lines)
        text += "\n\n打开面板可查看投递失败及结果未知的记录；结果未知请先核对频道，避免重复发送。"
        self.api.call("sendMessage", chat_id=chat_id, text=text, reply_markup=self._navigation_keyboard())

    def _send_help(self, chat_id: int) -> None:
        text = (
            "拾讯 · 使用帮助\n\n"
            "三步上手\n"
            "1. 点「连接频道」，选择你管理的频道并授权发布。\n"
            "2. 打开面板，在设置中配置 X 凭证，再添加关注来源。\n"
            "3. 创建转发规则，检查频道与内容设置后手动启用。新建规则默认暂停。\n\n"
            "点左下角「打开拾讯」可直达面板；也可点快捷键「打开面板」，再点消息中的入口。\n"
            "随时点「查看状态」看当前工作空间，点「待处理问题」检查频道权限。\n"
            "暂停或解除连接不会撤回 Telegram 已发送消息；历史记录仍可在面板查看。\n"
            "结果未知的投递请先核对频道，再决定如何处理。\n\n"
            "/start — 工作空间摘要\n"
            "/panel — 打开管理面板\n"
            "/connect — 连接频道\n"
            "/status — 查看状态\n"
            "/problems — 频道权限问题\n"
            "/help — 使用帮助\n"
            "/delete_my_data — 先预览，再确认删除账户数据"
        )
        self.api.call("sendMessage", chat_id=chat_id, text=text, reply_markup=self._navigation_keyboard())

    def _handle_my_chat_member(self, event: dict[str, Any]) -> None:
        chat = event.get("chat") or {}
        if chat.get("type") != "channel":
            return
        member = event.get("new_chat_member") or {}
        can_post = member.get("status") == "administrator" and member.get("can_post_messages") is True
        self._update_channels_for_permission(int(chat["id"]), can_post, source="my_chat_member")

    def check_permissions_if_due(self) -> None:
        now = time.monotonic()
        if now - self._last_permission_check < self.settings.telegram_permission_check_interval_seconds:
            return
        self._last_permission_check = now
        self.check_all_channel_permissions()

    def check_all_channel_permissions(self) -> None:
        if self.bot_user_id is None:
            return
        with self.database.session_factory() as db:
            channel_ids = [
                channel.telegram_chat_id
                for channel in db.scalars(
                    select(TelegramChannel).where(
                        TelegramChannel.status.in_([ChannelStatus.active, ChannelStatus.permission_lost])
                    )
                )
            ]
        for telegram_chat_id in channel_ids:
            try:
                member = self.api.call("getChatMember", chat_id=telegram_chat_id, user_id=self.bot_user_id)
                can_post = member.get("status") == "administrator" and member.get("can_post_messages") is True
            except TelegramApiError as exc:
                if exc.error_code not in {400, 403}:
                    LOGGER.warning("permission check deferred code=%s", exc.error_code)
                    continue
                can_post = False
            self._update_channels_for_permission(telegram_chat_id, can_post, source="periodic_check")

    def _update_channels_for_permission(self, telegram_chat_id: int, can_post: bool, *, source: str) -> None:
        notifications: list[tuple[int, str]] = []
        with self.database.session_factory() as db:
            db.execute(update(TelegramChannel).where(TelegramChannel.telegram_chat_id == telegram_chat_id,
                TelegramChannel.status.in_([ChannelStatus.active, ChannelStatus.permission_lost]))
                .values(updated_at=TelegramChannel.updated_at))
            channels = list(
                db.scalars(
                    select(TelegramChannel).where(
                        TelegramChannel.telegram_chat_id == telegram_chat_id,
                        TelegramChannel.status.in_([ChannelStatus.active, ChannelStatus.permission_lost]),
                    )
                )
            )
            for channel in channels:
                was_active = channel.status == ChannelStatus.active and channel.bot_can_post
                channel.last_permission_checked_at = utc_now()
                if can_post:
                    channel.bot_can_post = True
                    channel.status = ChannelStatus.active
                    channel.permission_lost_at = None
                    for authorization in channel.authorizations:
                        authorization.verification_status = ChannelVerificationStatus.verified
                        authorization.last_checked_at = utc_now()
                    if not was_active:
                        add_audit_log(
                            db,
                            action="channel.permission_restored",
                            actor_user_id=None,
                            workspace_id=channel.workspace_id,
                            target_type="telegram_channel",
                            target_id=channel.id,
                        )
                        notifications.extend(self._notification_targets(db, channel, f"频道“{channel.title}”的发布权限已恢复。规则不会自动恢复，请在面板中确认。"))
                else:
                    channel.bot_can_post = False
                    channel.status = ChannelStatus.permission_lost
                    channel.permission_lost_at = channel.permission_lost_at or utc_now()
                    for authorization in channel.authorizations:
                        authorization.verification_status = ChannelVerificationStatus.permission_lost
                        authorization.last_checked_at = utc_now()
                    for subscription in db.scalars(
                        select(Subscription).where(
                            Subscription.channel_id == channel.id,
                            Subscription.status == SubscriptionStatus.active,
                        )
                    ):
                        subscription.status = SubscriptionStatus.paused
                    if was_active:
                        add_audit_log(
                            db,
                            action="channel.permission_lost",
                            actor_user_id=None,
                            workspace_id=channel.workspace_id,
                            target_type="telegram_channel",
                            target_id=channel.id,
                        )
                        notifications.extend(self._notification_targets(db, channel, f"频道“{channel.title}”的发布权限已丢失，相关规则已暂停。请重新授予 Bot 发布消息权限。"))
            db.commit()
        from apps.notifications.service import configuration_status
        if self.settings.channel_alerts_enabled and configuration_status(self.settings) == "ready":
            return
        for telegram_user_id, text in notifications:
            try:
                self.api.call("sendMessage", chat_id=telegram_user_id, text=text)
            except TelegramApiError as exc:
                LOGGER.warning("permission notification failed code=%s source=%s", exc.error_code, source)

    @staticmethod
    def _notification_targets(db: Session, channel: TelegramChannel, text: str) -> list[tuple[int, str]]:
        rows = db.execute(
            select(TelegramUser.telegram_id)
            .join(ChannelAuthorization, ChannelAuthorization.telegram_user_id == TelegramUser.id)
            .where(ChannelAuthorization.channel_id == channel.id)
        ).all()
        return [(int(row[0]), text) for row in rows]

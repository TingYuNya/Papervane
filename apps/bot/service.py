from __future__ import annotations

import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from apps.api.app.auth.service import add_audit_log, formal_workspace, is_formal_user, upsert_telegram_user
from apps.api.app.auth.session import cap_admin_expiry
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
from apps.channel_alerts import PermissionNotice, permission_message, permission_notices
from apps.channel_management import lock_channel
from apps.platform_policy import lock_policy
from apps.runtime_guard import OperationTimeout, deadline

from .access import CHECK, MembershipGate
from .console import BUSY, PrivateConsole, bounded
from .console_ui import MenuError, Page, btn, clean
from .flood import PREFIX as GUARD_PREFIX, FloodGuard
from .telegram_api import TelegramApi, TelegramApiError, TelegramPreflightTimeout

LOGGER = logging.getLogger("telegram-bot")
SERVICE_NAME = "telegram-bot"
WORKSPACE_PAGE_SIZE = 8
WORKSPACE_ID = re.compile(r"[a-zA-Z0-9_-]{1,36}")
# Telegram sends the visible reply-keyboard label as an ordinary message.
# These can only navigate, never confirm a write or bypass a role check.
NAVIGATION = (
    (("🏠 主菜单", "home"), ("X 账号", "sources"), ("频道管理", "channels")),
    (("工作空间", "workspace"), ("运行检查", "health"), ("更多功能", "more")),
)
SHORTCUTS = {label: action for row in NAVIGATION for label, action in row}
BOT_MENU = (
    (("🏠 主菜单", "home"), ("𝕏 账号", "sources"), ("📡 频道管理", "channels")),
    (("👥 工作空间", "workspace"), ("🩺 运行检查", "health"), ("⚙ 更多功能", "more")),
)
SHORTCUTS.update({label: action for row in BOT_MENU for label, action in row})
# Retain navigation for clients still showing the previous keyboard.
SHORTCUTS.update({"📋 转发日志": "records", "转发规则": "rules", "查看状态": "status",
                  "待处理问题": "problems", "使用帮助": "help"})
SHORTCUTS.update({"控制台": "home", "取消": "home", "打开面板": "home", "连接频道": "connect",
                  "返回首页": "home", "转发日志": "records", "主菜单": "home", "开始": "home"})
# Existing links and old client shortcuts can still open a page. They cannot approve changes.
LEGACY = {"/start": "home", "/panel": "home", "/menu": "home", "/cancel": "home",
          "/channels": "channels", "/rules": "rules", "/records": "records", "/sources": "sources",
          "/privacy": "privacy", "/spaces": "spaces", "/join": "join", "/admin": "platform",
          "/connect": "connect", "/status": "status", "/problems": "problems", "/id": "id",
          "/help": "help", "/delete_my_data": "privacy"}


def workspace_label(workspace: Workspace) -> str:
    # Keep user-supplied newlines and direction overrides out of the action label.
    name = " ".join("".join(c if c.isprintable() else " " for c in workspace.name).split())
    return f"{bounded(name[:32], 46)} · {workspace.id[:8]}"


def actor_can_publish(member: dict[str, Any]) -> bool:
    return member.get("status") == "creator" or (
        member.get("status") == "administrator" and member.get("can_post_messages") is True
    )


def member_matches(member: dict[str, Any], user_id: int | None) -> bool:
    user = member.get("user")
    return (type(user_id) is int and isinstance(user, dict)
            and type(user.get("id")) is int and user["id"] == user_id)


def private_sender(chat: dict[str, Any], sender: dict[str, Any]) -> bool:
    user_id = sender.get("id")
    return (chat.get("type") == "private" and type(user_id) is int and 0 < user_id < 2**52
            and not sender.get("is_bot") and type(chat.get("id")) is int and user_id == chat["id"])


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
        "can_send_welcome_messages": False,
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
        application=None,
        request_id_factory: Callable[[], int] | None = None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.api = api
        self.request_id_factory = request_id_factory or (lambda: secrets.randbelow(2_000_000_000) + 1)
        self.bot_user_id: int | None = None
        self.bot_username: str | None = None
        self._last_permission_check = 0.0
        self._permission_cursor: str | None = None
        self.gate = MembershipGate(settings)
        self.flood = FloodGuard()
        self.console = PrivateConsole(self, application)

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
            allowed_updates=["message", "my_chat_member", "callback_query"],
        )
        received = self.flood.clock()
        surge = self.flood.surge(updates, received)
        processed = 0
        pending = None
        for event in updates:
            if not isinstance(event, dict) or type(event.get("update_id")) is not int:
                LOGGER.warning("bot update skipped reason=invalid_update_id")
                continue
            update_id = event["update_id"]
            if update_id < offset:
                continue
            offset = update_id + 1
            throttle = None
            try:
                if not self.process_update(event, received=received, surge=surge):
                    # Dropped updates cannot execute business writes. Coalesce
                    # their cursor commits, but keep commits after each action.
                    pending = offset
                    processed += 1
                    continue
            except TelegramPreflightTimeout:
                LOGGER.warning("bot update skipped reason=reply_timeout")
            except TelegramApiError as exc:
                # A blocked bot or an uncertain reply must not repeat an action already committed.
                if exc.error_code == 401:
                    raise
                if exc.error_code == 429:
                    throttle = exc
                LOGGER.warning("bot update skipped reason=telegram_error code=%s",
                               exc.error_code if type(exc.error_code) is int else "network")
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError, IntegrityError) as exc:
                LOGGER.warning("bot update skipped type=%s", type(exc).__name__)
            self._checkpoint(offset)
            pending = None
            processed += 1
            if throttle:
                raise throttle
        if pending is not None:
            self._checkpoint(pending)
        self.check_permissions_if_due()
        return processed

    def _checkpoint(self, offset: int) -> None:
        with self.database.session_factory.begin() as db:
            state = db.get(BotPollState, SERVICE_NAME)
            if state is None:
                db.add(BotPollState(service_name=SERVICE_NAME, next_update_id=offset))
            else:
                state.next_update_id = max(state.next_update_id, offset)

    def configure_menu(self) -> None:
        """Remove this application's v0.5 private command list on upgrade."""
        for method, params in (
            ("deleteMyCommands", {"scope": {"type": "all_private_chats"}}),
            ("setChatMenuButton", {"menu_button": {"type": "default"}}),
        ):
            try:
                self.api.call(method, **params)
            except (TelegramApiError, TelegramPreflightTimeout) as exc:
                if getattr(exc, "error_code", None) == 401:
                    raise
                LOGGER.warning("bot menu skipped method=%s reason=telegram_error", method)
                if getattr(exc, "error_code", None) == 429:
                    time.sleep(exc.retry_after or 1)
                    break

    def process_update(self, update: dict[str, Any], *, received: float | None = None, surge=False) -> bool:
        """Return True for work requiring its own durable polling checkpoint."""
        received = self.flood.clock() if received is None else received
        membership = update.get("my_chat_member")
        if isinstance(membership, dict):
            if (membership.get("chat") or {}).get("type") != "channel":
                return False
            self._handle_my_chat_member(membership)
            return True
        callback = update.get("callback_query")
        if callback is not None:
            if not isinstance(callback, dict):
                return False
            data = callback.get("data")
            if (not isinstance(callback.get("id"), str) or not 1 <= len(callback["id"]) <= 128
                    or not isinstance(data, str) or not 1 <= len(data) <= 64 or not data.isascii()):
                return False
            message = callback.get("message") or {}
            if not isinstance(message, dict):
                return False
            if (not message and callback.get("inline_message_id")) or message.get("date") == 0:
                if self.flood.notices.take(received):
                    self.api.call("answerCallbackQuery", callback_query_id=callback["id"],
                                  text="原菜单已不可用，请点下方「主菜单」。")
                return False
            if data != CHECK and not data.startswith((GUARD_PREFIX, "pv.", "notice:", "spaces:", "connect:")):
                return False
            if type(message.get("message_id")) is not int or message["message_id"] <= 0:
                return False
            origin = message.get("from")
            if (not isinstance(origin, dict) or origin.get("is_bot") is not True
                    or type(origin.get("id")) is not int or origin["id"] != self.bot_user_id
                    or any(field in message for field in ("forward_origin", "forward_date", "via_bot", "sender_chat"))):
                return False
        else:
            message = update.get("message")
            if not isinstance(message, dict) or not (message.get("text") or message.get("chat_shared")):
                return False
        sender = (callback or message).get("from")
        chat = message.get("chat")
        if not isinstance(sender, dict) or not isinstance(chat, dict) or not private_sender(chat, sender):
            return False
        event = self.flood.screen(self, update, received, surge)
        if event is None:
            return False
        if "callback_query" in event:
            if self.gate.allow(self, sender, callback) and callback["data"] != CHECK:
                self.console.callback(callback)
        else:
            self._handle_message(event["message"])
        return True

    def _handle_message(self, message: dict[str, Any]) -> None:
        chat = message.get("chat") or {}
        sender = message.get("from") or {}
        if not private_sender(chat, sender):
            return
        if not self.gate.allow(self, sender):
            return
        if self.console.busy(sender["id"]):
            self.api.call("sendMessage", chat_id=sender["id"], text=BUSY)
            return
        chat_shared = message.get("chat_shared")
        if isinstance(chat_shared, dict):
            if any(field in message for field in ("forward_origin", "forward_date", "via_bot", "sender_chat")):
                return
            self._handle_chat_shared(message, chat_shared)
            return
        text = str(message.get("text") or "").strip()
        command, _, argument = text.partition(" ")
        argument = argument.strip() or None
        command_name = command.lower()
        action = SHORTCUTS.get(text)
        if command.startswith("/") and "pvadmin_" in text.lower():
            self.console.input(message, text)
            return
        if command.startswith("/"):
            command, _, target = command.partition("@")
            if target and target.lower() != (self.bot_username or "").lower():
                return
            command_name = command.lower()
            action = LEGACY.get(command_name, "help")
        if not action:
            if text:
                self.console.input(message, text)
            return
        if any(field in message for field in ("forward_origin", "forward_date", "via_bot", "sender_chat")):
            self.console._notice(sender["id"], "请直接点选菜单，不接受转发的操作。")
            return
        if command_name == "/start" and argument and argument.startswith("connect_"):
            action, argument = "connect", argument.removeprefix("connect_")
        if action == "id":
            self.console.dismiss(sender["id"])
            self.console.cancel_selection(sender["id"])
            self.api.call("sendMessage", chat_id=chat["id"], protect_content=True,
                          text=f"你的 Telegram 数字用户 ID 是 {sender['id']}。",
                          reply_markup=self._navigation_keyboard())
            return
        if action == "connect":
            self.console.dismiss(sender["id"])
            self.console.cancel_selection(sender["id"])
            self._handle_connect(message, workspace_id=argument)
            return
        if action in {"status", "problems", "help"}:
            selected = self.console.selected(sender["id"])
            self.console.dismiss(sender["id"])
            self.console.cancel_selection(sender["id"])
            if action == "help":
                self._send_help(sender["id"])
            elif action == "status":
                self._handle_status(message, workspace_id=argument or selected)
            else:
                self._handle_problems(message, workspace_id=argument or selected)
            return
        if command_name == "/delete_my_data":
            # Never accept an old plaintext confirmation or recreate a deleted account.
            if argument:
                self.console.dismiss(sender["id"])
                self.console.cancel_selection(sender["id"])
                self.console._notice(sender["id"], "旧确认方式已停用，请点「更多功能」→「我的资料与隐私」重新核对。")
                return
            with self.database.session_factory() as db:
                if not db.scalar(select(TelegramUser.id).where(TelegramUser.telegram_id == sender["id"])):
                    self.console._notice(sender["id"], "没有找到你的账户资料，无需删除。")
                    return
        # A message can carry either reply keys or inline buttons, never both.
        # A client may still show the last release's keyboard after a restart.
        # Refresh on the first menu visit, even when it isn't the home page.
        should_reset = command_name in {"/start", "/cancel", "/menu", "/panel"} or text in {
            "返回首页", "开始", "打开面板", "取消"
        } or not self.console.has_view(sender["id"])
        if should_reset:
            # Retire the previous view before any Telegram request. A timeout
            # while updating the reply keyboard must never leave a destructive
            # confirmation or a channel picker usable.
            self.console.dismiss(sender["id"])
            self.console.cancel_selection(sender["id"])
            self.api.call("sendMessage", chat_id=chat["id"], protect_content=True,
                          text="首页管理转发，其他功能在输入框下方。",
                          reply_markup=self._navigation_keyboard())
        self.console.open(message, action)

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

    @staticmethod
    def _workspaces(user: TelegramUser, *, manageable: bool = False):
        statement = select(Workspace).where(formal_workspace(), user.telegram_id > 0)
        if not user.is_platform_admin:
            statement = statement.join(WorkspaceMember).where(WorkspaceMember.user_id == user.id)
            if manageable:
                statement = statement.where(WorkspaceMember.role.in_([WorkspaceRole.owner, WorkspaceRole.admin]))
        return statement.order_by((Workspace.personal_owner_user_id == user.id).desc().nulls_last(),
                                  Workspace.created_at, Workspace.id)

    def _bot_workspace(self, db: Session, user: TelegramUser, workspace_id: str | None = None) -> Workspace | None:
        statement = self._workspaces(user)
        if workspace_id is not None:
            if not WORKSPACE_ID.fullmatch(workspace_id):
                return None
            statement = statement.where(Workspace.id == workspace_id)
        return db.scalar(statement.limit(1))

    def _send_workspace_unavailable(self, chat_id: int) -> None:
        self.api.call("sendMessage", chat_id=chat_id, reply_markup=self._navigation_keyboard(),
                      text="请向管理员获取邀请码，或向平台所有者申请开通码。点「工作空间」→「加入或开通空间」。")

    def _navigation_keyboard(self) -> dict[str, Any]:
        menu = BOT_MENU if self.gate.enabled else NAVIGATION
        return {"keyboard": [[{"text": label} for label, _ in row] for row in menu],
                "resize_keyboard": True, "is_persistent": True, "input_field_placeholder": "点选菜单或输入所需内容"}

    def _new_binding_request(self, db: Session, user: TelegramUser, workspace: Workspace) -> ChannelBindingRequest:
        for _ in range(5):
            request_id = self.request_id_factory()
            if db.scalar(select(ChannelBindingRequest.id).where(ChannelBindingRequest.request_id == request_id)) is None:
                request = ChannelBindingRequest(
                    request_id=request_id,
                    workspace_id=workspace.id,
                    requested_by_user_id=user.id,
                    expires_at=cap_admin_expiry(db, user, utc_now() + timedelta(
                        seconds=self.settings.telegram_binding_request_ttl_seconds)),
                )
                db.add(request)
                db.flush()
                return request
        raise RuntimeError("无法生成唯一的 Telegram 频道绑定请求")

    def _send_space_choices(self, sender: dict[str, Any], spaces: list[Workspace], page: int) -> None:
        rows = [[btn(workspace_label(space), "connect", target=space.id)]
                for space in spaces[:WORKSPACE_PAGE_SIZE]]
        pages = []
        if page:
            pages.append(btn("上一页", "connect.page", page=page - 1))
        if len(spaces) > WORKSPACE_PAGE_SIZE:
            pages.append(btn("下一页", "connect.page", page=page + 1))
        if pages:
            rows.append(pages)
        self.console.binding_choices(sender, Page("请选择要连接频道的工作空间。名称后是空间编号的前八位。", rows))

    def _handle_connect(self, message: dict[str, Any], *, workspace_id: str | None = None, page: int = 0) -> None:
        sender = message["from"]
        chat_id = int(message["chat"]["id"])
        with self.database.session_factory() as db:
            lock_policy(db)
            user = self._telegram_user(db, sender)
            statement = self._workspaces(user, manageable=True)
            if workspace_id is not None:
                if not WORKSPACE_ID.fullmatch(workspace_id):
                    db.rollback()
                    self._send_binding_error(chat_id, "空间编号无效，请点「工作空间」→「切换空间」后再绑定频道。")
                    return
                statement = statement.where(Workspace.id == workspace_id)
            spaces = list(db.scalars(statement.offset(page * WORKSPACE_PAGE_SIZE).limit(WORKSPACE_PAGE_SIZE + 1)))
            if not spaces:
                has_workspace = self._bot_workspace(db, user) is not None
                db.commit()
                if workspace_id is not None or page:
                    self._send_binding_error(chat_id, "该空间不可用或你没有管理权限，请点「频道管理」→「绑定频道」重试。")
                elif has_workspace:
                    self._send_binding_error(chat_id, "只有工作空间管理员可以连接频道。")
                else:
                    self._send_workspace_unavailable(chat_id)
                return
            if len(spaces) > 1 or page:
                db.commit()
                self._send_space_choices(sender, spaces, page)
                return
            workspace = spaces[0]
            now = utc_now()
            db.execute(update(ChannelBindingRequest).where(
                ChannelBindingRequest.requested_by_user_id == user.id,
                ChannelBindingRequest.completed_at.is_(None),
                ChannelBindingRequest.expires_at > now,
            ).values(expires_at=now))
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
            protect_content=True,
            link_preview_options={"is_disabled": True},
            text=(f"目标工作空间：{workspace_label(workspace)}\n"
                  "请选择要连接的频道。选择后将核验你和 Bot 的发布权限。如需切换空间，先点「返回首页」，再点「工作空间」→「切换空间」。"),
            reply_markup={
                "keyboard": [[{
                    "text": f"选择频道 · {workspace_label(workspace)}",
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

    def check_publisher(self, sender_id: int, chat_id: int) -> None:
        """Verify both identities again before a private-menu action can cause a post."""
        try:
            with deadline(10):
                actor = self.api.call("getChatMember", chat_id=chat_id, user_id=sender_id)
                bot = self.api.call("getChatMember", chat_id=chat_id, user_id=self.bot_user_id)
        except (TelegramApiError, OperationTimeout):
            raise MenuError("暂时无法核实频道权限，请稍后重试。") from None
        if not isinstance(actor, dict) or not member_matches(actor, sender_id) or not actor_can_publish(actor):
            raise MenuError("请确认你仍是频道所有者或有发布权限的管理员，再重新绑定。")
        if (not isinstance(bot, dict) or not member_matches(bot, self.bot_user_id)
                or bot.get("status") != "administrator" or bot.get("can_post_messages") is not True):
            raise MenuError("请恢复机器人的频道管理员和发布消息权限，再重新绑定。")

    def _handle_chat_shared(self, message: dict[str, Any], shared: dict[str, Any]) -> None:
        sender_id = int(message["from"]["id"])
        private_chat_id = int(message["chat"]["id"])
        if private_chat_id != sender_id:
            return
        request_id = shared.get("request_id")
        telegram_chat_id = shared.get("chat_id")
        if (type(request_id) is not int or not 0 < request_id < 2**31 or type(telegram_chat_id) is not int
                or not -(2**52) < telegram_chat_id < 0):
            self._send_binding_error(private_chat_id, "频道信息无效，请点「频道管理」→「绑定频道」重试。")
            return
        with self.database.session_factory() as db:
            request = db.scalar(select(ChannelBindingRequest).where(ChannelBindingRequest.request_id == request_id))
            if request is None or request.completed_at is not None or normalized_utc(request.expires_at) <= utc_now():
                db.rollback()
                self._send_binding_error(private_chat_id, "连接请求已失效，请点「频道管理」→「绑定频道」重试。")
                return
            user = db.get(TelegramUser, request.requested_by_user_id)
            if user is None or user.telegram_id != sender_id:
                db.rollback()
                self._send_binding_error(private_chat_id, "该连接请求不属于当前 Telegram 用户。")
                return
            workspace_id = request.workspace_id
            original_request_id = request.id
            user_id = user.id

            def reject(reason: str) -> None:
                # A failed picker submission is spent. Never cancel another
                # user's request or a newer selection created in the meantime.
                self.console._cancel_binding(user_id, binding_id=original_request_id)
                self._send_binding_error(private_chat_id, reason)

            if not is_formal_user(db, user) or db.scalar(
                self._workspaces(user, manageable=True).where(Workspace.id == workspace_id)
            ) is None:
                db.rollback()
                reject("你已无当前工作空间的频道管理权限。")
                return

        try:
            chat = self.api.call("getChat", chat_id=telegram_chat_id)
            actor_member = self.api.call("getChatMember", chat_id=telegram_chat_id, user_id=sender_id)
            bot_member = self.api.call("getChatMember", chat_id=telegram_chat_id, user_id=self.bot_user_id)
        except (TelegramApiError, TelegramPreflightTimeout) as exc:
            code = getattr(exc, "error_code", None)
            if code in {401, 429}:
                self.console._cancel_binding(user_id, binding_id=original_request_id)
                raise
            LOGGER.warning("channel verification failed code=%s",
                           code if type(code) is int else "network")
            reject("暂时无法验证频道权限，请稍后再点「绑定频道」。")
            return
        if not isinstance(chat, dict) or chat.get("type") != "channel" or chat.get("id") != telegram_chat_id:
            reject("只能连接 Telegram 频道。")
            return
        if (not isinstance(actor_member, dict) or not member_matches(actor_member, sender_id)
                or not actor_can_publish(actor_member)):
            reject("请确认你是该频道所有者，或拥有发布消息权限的管理员。")
            return
        if (not isinstance(bot_member, dict) or not member_matches(bot_member, self.bot_user_id)
                or bot_member.get("status") != "administrator" or bot_member.get("can_post_messages") is not True):
            reject("Bot 尚未获得频道管理员和发布消息权限。")
            return

        with self.database.session_factory() as db:
            lock_policy(db)
            request = db.scalar(select(ChannelBindingRequest).where(ChannelBindingRequest.request_id == request_id))
            member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id))
            actor = db.get(TelegramUser, user_id)
            workspace = db.scalar(select(Workspace).where(Workspace.id == workspace_id, formal_workspace()))
            if (not is_formal_user(db, actor) or actor.telegram_id != sender_id or workspace is None
                    or (not actor.is_platform_admin and (member is None or member.role not in {WorkspaceRole.owner, WorkspaceRole.admin}))):
                db.rollback()
                reject("你已无当前工作空间的频道管理权限。")
                return
            if (request is None or request.id != original_request_id or request.workspace_id != workspace_id
                    or request.requested_by_user_id != user_id or request.completed_at is not None
                    or normalized_utc(request.expires_at) <= utc_now()):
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
                reject("该频道已经绑定到其他工作空间。")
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
                    reject("频道已解除连接，请点「绑定频道」后重新选择。")
                    return
                if channel.status == ChannelStatus.disabled:
                    # A fresh connection cannot reinstate previous administrators by itself.
                    db.execute(update(ChannelAuthorization).where(
                        ChannelAuthorization.channel_id == channel.id,
                        ChannelAuthorization.telegram_user_id != user_id,
                    ).values(telegram_role="member", verification_status=ChannelVerificationStatus.permission_lost))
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
            guide = self.gate.enabled and created
            if guide:
                available = db.scalars(select(XSource.id).join(WorkspaceXSource.source).where(
                    WorkspaceXSource.workspace_id == workspace_id,
                    WorkspaceXSource.status == WorkspaceSourceStatus.enabled,
                    XSource.status == XSourceStatus.active,
                ).limit(2)).all()
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                reject("该频道已经绑定到其他工作空间。")
                return
            self.console.remember(sender_id, actor, workspace.id, member)
        if guide:
            self.api.call("sendMessage", chat_id=private_chat_id, protect_content=True,
                          text="✅ 频道已绑定。确认转发前不会发帖。", reply_markup=self._navigation_keyboard())
            if available:
                self.console.open(message, "rules.new", from_home=True, channel_id=channel.id,
                                  x_source_id=available[0] if len(available) == 1 else None)
            else:
                self.console.open(message, "sources.add", destination=channel.id, title=channel.title)
            return
        self.api.call(
            "sendMessage",
            chat_id=private_chat_id,
            link_preview_options={"is_disabled": True},
            protect_content=True, text=(f"频道“{clean(channel.title, 100)}”已连接到工作空间“{workspace_label(workspace)}”，Bot 发布权限验证通过。\n\n"
                  "点「主菜单」继续添加账号或新建转发。新规则确认创建后立即启用。已暂停的规则需在「转发规则」中手动恢复。"),
            reply_markup=self._navigation_keyboard(),
        )

    def _send_binding_error(self, chat_id: int, text: str) -> None:
        self.api.call("sendMessage", chat_id=chat_id, text=text, protect_content=True, reply_markup=self._navigation_keyboard())

    def _handle_status(self, message: dict[str, Any], *, workspace_id: str | None = None) -> None:
        sender = message["from"]
        chat_id = int(message["chat"]["id"])
        with self.database.session_factory() as db:
            user = self._telegram_user(db, sender)
            workspace = self._bot_workspace(db, user, workspace_id)
            if workspace is None:
                db.commit()
                if workspace_id is None:
                    self._send_workspace_unavailable(chat_id)
                else:
                    self._send_binding_error(chat_id, "该工作空间不可用，请点「工作空间」→「切换空间」核对。")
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
                    or_(WorkspaceXSource.stream_rule_id.is_not(None), XSource.stream_rule_id.is_not(None))
                    if self.settings.x_collector_provider == "x_api" else True,
                )
            ) or 0
            db.commit()
        active = sum(channel.status == ChannelStatus.active for channel in channels)
        next_step = "点「主菜单」查看转发日志，点「运行检查」查看采集状态。" if linked_active_subscriptions else "点「X 账号」检查来源，再回「主菜单」检查转发规则。"
        if not channels:
            next_step = "点「频道管理」→「绑定频道」，完成第一个频道的权限验证。"
        self.api.call(
            "sendMessage",
            chat_id=chat_id,
            protect_content=True,
            link_preview_options={"is_disabled": True},
            text=(f"Papervane · 工作空间状态\n\n当前工作空间：{workspace_label(workspace)}\n"
                  f"频道：{len(channels)} 个（正常 {active} 个）\n转发规则：{rules} 条\n"
                  f"已关联采集规则的启用转发规则：{linked_active_subscriptions} 条\n"
                  "以上仅统计当前工作空间；规则已配置不代表实时连接健康。\n\n"
                  f"下一步：{next_step}"),
            reply_markup=self._navigation_keyboard(),
        )

    def _handle_problems(self, message: dict[str, Any], *, workspace_id: str | None = None) -> None:
        sender = message["from"]
        chat_id = int(message["chat"]["id"])
        with self.database.session_factory() as db:
            user = self._telegram_user(db, sender)
            workspace = self._bot_workspace(db, user, workspace_id)
            if workspace is None:
                db.commit()
                if workspace_id is None:
                    self._send_workspace_unavailable(chat_id)
                else:
                    self._send_binding_error(chat_id, "该工作空间不可用，请点「工作空间」→「切换空间」核对。")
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
                lines.append(f"• {clean(channel.title, 80)}：{label}")
            text = "\n".join(lines)
        text = f"当前工作空间：{workspace_label(workspace)}\n{text}"
        text += "\n\n点「主菜单」→「转发日志」可查看投递失败及结果未知的记录。结果未知请先核对频道，避免重复发送。"
        self.api.call("sendMessage", chat_id=chat_id, text=text, protect_content=True,
                      link_preview_options={"is_disabled": True}, reply_markup=self._navigation_keyboard())

    def _send_help(self, chat_id: int) -> None:
        if self.gate.enabled:
            self.api.call(
                "sendMessage", chat_id=chat_id, protect_content=True, reply_markup=self._navigation_keyboard(),
                text="📖 开始转发\n\n"
                     "📡 绑定你管理的接收频道，先给机器人发帖权限。\n"
                     "𝕏  输入公开账号的 @用户名 或主页链接。\n"
                     "✅ 核对账号和目标，再点「确认创建并运行」。默认转发原帖与引用，"
                     "需要回复或转帖可点「继续编辑」。\n\n"
                     "📊 转发日志显示成功、失败、跳过等结果。待核对时先检查频道。\n"
                     "🛡 令牌由运营者配置。不要在聊天中发送密码或密钥。",
            )
            return
        source_hint = ("先在「运行检查」→「采集与诊断」载入服务器预设的 X 凭据，切勿私聊发送密钥。"
                       if self.settings.x_credentials_required else "无需 X API 凭证。")
        text = (
            "Papervane · 使用帮助\n\n"
            "三步上手\n"
            "1. 在「频道管理」点「绑定频道」，核对空间，选择你管理的频道并授权发布。\n"
            f"2. 在「X 账号」点「添加 X 账号」，输入有权转发的公开账号。{source_hint}\n"
            "3. 回「主菜单」点「＋ 新建转发」，核对账号、频道和内容。确认创建后立即启用。\n\n"
            "「转发日志」查看结果。遇到待核对，先检查频道，避免重复发送。\n"
            "「运行检查」查看状态和频道权限问题。\n"
            "「工作空间」切换团队，「更多功能」查看我的资料与隐私。\n"
            "点「主菜单」退出当前操作。暂停或解除连接不会撤回已发送的消息。"
        )
        self.api.call("sendMessage", chat_id=chat_id, text=text, protect_content=True, reply_markup=self._navigation_keyboard())

    def _handle_my_chat_member(self, event: dict[str, Any]) -> None:
        chat = event.get("chat") or {}
        if chat.get("type") != "channel":
            return
        member = event.get("new_chat_member") or {}
        if not member_matches(member, self.bot_user_id) or not member.get("status"):
            return
        can_post = member.get("status") == "administrator" and member.get("can_post_messages") is True
        self._update_channels_for_permission(int(chat["id"]), can_post, source="my_chat_member")

    def check_permissions_if_due(self) -> None:
        now = time.monotonic()
        if (self._permission_cursor is None
                and now - self._last_permission_check < self.settings.telegram_permission_check_interval_seconds):
            return
        self._last_permission_check = now
        self.check_all_channel_permissions()

    def check_all_channel_permissions(self) -> None:
        if self.bot_user_id is None:
            return
        # Yield between batches so a slow channel cannot monopolise the long-poll thread.
        deadline = time.monotonic() + 10
        statement = select(TelegramChannel.id, TelegramChannel.telegram_chat_id).where(
            TelegramChannel.status.in_([ChannelStatus.active, ChannelStatus.permission_lost]))
        if self._permission_cursor:
            statement = statement.where(TelegramChannel.id > self._permission_cursor)
        with self.database.session_factory() as db:
            channels = db.execute(statement.order_by(TelegramChannel.id).limit(33)).all()
        for index, (channel_id, telegram_chat_id) in enumerate(channels):
            if index >= 32 or (index and time.monotonic() >= deadline):
                return
            self._permission_cursor = channel_id
            inspected_at = utc_now()
            try:
                member = self.api.call("getChatMember", chat_id=telegram_chat_id, user_id=self.bot_user_id)
                if (not isinstance(member, dict) or not member_matches(member, self.bot_user_id)
                        or not member.get("status")):
                    LOGGER.warning("permission check deferred reason=invalid_response")
                    continue
                can_post = member.get("status") == "administrator" and member.get("can_post_messages") is True
            except TelegramApiError as exc:
                if exc.error_code in {401, 429}:
                    raise
                if exc.error_code not in {400, 403}:
                    LOGGER.warning("permission check deferred code=%s",
                                   exc.error_code if type(exc.error_code) is int else "network")
                    continue
                can_post = False
            publishers = self._channel_publishers(telegram_chat_id) if can_post else None
            self._update_channels_for_permission(telegram_chat_id, can_post, source="periodic_check",
                                                 inspected_at=inspected_at, publishers=publishers)
        self._permission_cursor = None

    def _channel_publishers(self, telegram_chat_id: int) -> dict[int, str] | None:
        try:
            members = self.api.call("getChatAdministrators", chat_id=telegram_chat_id)
        except TelegramApiError as exc:
            if exc.error_code in {401, 429}:
                raise
            LOGGER.warning("channel administrator check deferred reason=telegram_error")
            return None
        if not isinstance(members, list) or not members or not all(
            isinstance(item, dict) and isinstance(item.get("user"), dict)
            and type(item["user"].get("id")) is int and item.get("status") in {"creator", "administrator"}
            for item in members
        ):
            LOGGER.warning("channel administrator check deferred reason=invalid_response")
            return None
        return {item["user"]["id"]: item["status"] for item in members if actor_can_publish(item)}

    def _update_channels_for_permission(self, telegram_chat_id: int, can_post: bool, *, source: str,
                                        inspected_at: datetime | None = None,
                                        publishers: dict[int, str] | None = None) -> None:
        notifications: list[PermissionNotice] = []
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
                if (inspected_at is not None and channel.last_permission_checked_at is not None
                        and normalized_utc(channel.last_permission_checked_at) > inspected_at):
                    continue
                was_active = channel.status == ChannelStatus.active and channel.bot_can_post
                channel.last_permission_checked_at = utc_now()
                if can_post:
                    channel.bot_can_post = True
                    channel.status = ChannelStatus.active
                    channel.permission_lost_at = None
                    # Restoring bot rights alone proves nothing about former human administrators.
                    if publishers is not None:
                        rows = db.execute(select(ChannelAuthorization, TelegramUser.telegram_id)
                            .join(TelegramUser, TelegramUser.id == ChannelAuthorization.telegram_user_id)
                            .where(ChannelAuthorization.channel_id == channel.id))
                        for authorization, telegram_id in rows:
                            if authorization.telegram_role not in {"creator", "administrator"}:
                                continue  # Reconnect to re-authorise a revoked administrator.
                            authorization.last_checked_at = utc_now()
                            if telegram_id in publishers:
                                authorization.telegram_role = publishers[telegram_id]
                                authorization.verification_status = ChannelVerificationStatus.verified
                            else:
                                authorization.telegram_role = "member"
                                authorization.verification_status = ChannelVerificationStatus.permission_lost
                    if not was_active:
                        add_audit_log(
                            db,
                            action="channel.permission_restored",
                            actor_user_id=None,
                            workspace_id=channel.workspace_id,
                            target_type="telegram_channel",
                            target_id=channel.id,
                        )
                        notifications.extend(permission_notices(db, channel))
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
                        notifications.extend(permission_notices(db, channel))
            db.commit()
        from apps.notifications.service import configuration_status
        if self.settings.channel_alerts_enabled and configuration_status(self.settings) == "ready":
            return
        for notice in notifications:
            try:
                with self.database.session_factory() as db:
                    text = permission_message(db, notice)
                if text:
                    self.api.call("sendMessage", chat_id=notice.telegram_id, text=text, protect_content=True,
                                  link_preview_options={"is_disabled": True},
                                  reply_markup=self._navigation_keyboard())
            except (TelegramPreflightTimeout, SQLAlchemyError):
                LOGGER.warning("permission notification skipped reason=preflight_error")
            except TelegramApiError as exc:
                if exc.error_code in {401, 429}:
                    raise
                LOGGER.warning("permission notification failed code=%s source=%s",
                               exc.error_code if type(exc.error_code) is int else "network", source)

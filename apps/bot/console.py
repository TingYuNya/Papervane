"""Telegram private menu for a single long-poller.

A new page retires all previous buttons. Never take action names, workspace
IDs or arguments from callback data. Alerts are read-only and re-authorized.
"""
from __future__ import annotations

import logging
import re
import secrets
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import RLock
from typing import TYPE_CHECKING

from sqlalchemy import func, select, update

from apps.api.app.api.auth import auth_response
from apps.api.app.auth.service import is_formal_user
from apps.api.app.auth.session import current_authority
from apps.api.app.db import (
    AlertNotification, ChannelAuthorization, ChannelBindingRequest, ChannelStatus, ChannelVerificationStatus,
    OperationalAlert, Subscription, SubscriptionStatus,
    TelegramChannel, TelegramUser, WorkspaceSourceStatus, WorkspaceXSource, XSource, XSourceStatus,
)
from apps.api.app.db.models import utc_now
from apps.channel_alerts import alert_channel_id, channel_recipients
from apps.forward_keys import KEY_PREFIX
from apps.runtime_guard import log_skip
from infra.deploy.validate_ip_env import parse_workspace_tokens

from . import forward_keys, operations, platform, records, rules, sources, team
from .console_api import LocalAPI, UNCONFIRMED
from .console_ui import Button, Console, MenuError, Page, btn, clean, paginate
from .telegram_api import TelegramApiError, TelegramPreflightTimeout

if TYPE_CHECKING:
    from .service import BotService

LOGGER = logging.getLogger("telegram-bot")
ROUTES = {
    "sources": sources, "channels": sources, "rules": rules, "records": records, "trial": records,
    "join": team, "team": team, "settings": team, "platform": platform, "ops": operations,
    "diagnostics": operations,
}
ROLE = {"owner": "所有者", "admin": "管理员", "operator": "操作员", "viewer": "只读"}
ICONS = {
    "绑定频道": "📡", "添加 X 账号": "➕", "检查 X 账号": "🔎", "转发规则": "📋", "转发日志": "📊",
    "切换空间": "🔄", "空间设置": "⚙", "成员与邀请": "👥", "加入或开通空间": "🔑", "开通空间": "🔑",
    "查看状态": "📈", "频道权限问题": "🔐", "采集与诊断": "🩺", "运行与告警": "🔔",
    "预览与试发": "👁", "我的资料与隐私": "🛡", "使用帮助": "❓", "平台管理": "🛠",
    "返回首页": "🏠", "确认创建并运行": "✅", "继续编辑": "✏", "取消": "↩", "确认添加": "✅",
}
TTL = 600
LIMIT = 2048
STALE = "这页已失效，请使用最新菜单或点下方「主菜单」。"
CODES = {"join.redeem", "join.accept", "keys.redeem"}
SLOW = {"trial.send", "sources.create", "ops.usage.refresh", "rules.save", "rules.apply"}
BUSY = "你的上一项操作仍在处理，结束后会更新菜单。请勿重复提交。"


@dataclass
class View:
    actor: str
    space_id: str | None
    role: str | None
    platform: bool
    expires: float
    message_id: int
    choices: dict[str, Button]
    prompt: Button | None
    copyable: bool = False
    authority: str | None = None


def bounded(value: str, units=4000) -> str:
    """Telegram counts supplementary characters as two UTF-16 code units."""
    raw = value.encode("utf-16-le", "replace")
    if len(raw) <= units * 2:
        return value
    return raw[: (units - 1) * 2].decode("utf-16-le", "ignore") + "…"


def label(space):
    # Reserve all eight identifying characters even when names contain emoji.
    return f"{bounded(clean(space['name'], 30), 53)} · {space['id'][:8]}"


def privacy(c: Console, action: str, data: dict) -> Page:
    if action == "privacy":
        return Page(
            f"我的 Telegram 数字 ID 为 {c.user['telegram_id']}。\n"
            "机器人私聊与频道消息保存在 Telegram 云端。服务端保存身份、设置、帖子与转发日志。"
            "请勿发送机器人令牌、密码或 X 密钥。清空聊天不会删除服务端数据。",
            [[btn("预览删除范围", "privacy.prepare")]],
        )
    if action == "privacy.prepare":
        result = c.api("POST", "/privacy/prepare")
        count = result["summary"]
        text = (f"将永久删除你的账户、{count['owned_workspaces']} 个独占空间、{count['channels']} 个频道配置、"
                f"{count['deliveries']} 条转发日志，并退出 {count['shared_workspaces']} 个共享空间。\n"
                "已发出的 Telegram 消息和现有备份不会自动删除。\n")
        text += "\n".join(x["message"] for x in result["warnings"] + result["blockers"])
        rows = []
        if not result["blockers"]:
            text += "\n请在 5 分钟内确认。此操作无法撤销。"
            warning = bool(result["warnings"])
            rows.append([btn("放弃核对并永久删除" if warning else "确认永久删除", "privacy.erase",
                             token=result["token"], warning=warning)])
        return Page(text, rows + [[btn("取消删除", "home")]])
    if action == "privacy.erase":
        c.api("DELETE", "/privacy", {"confirmation": "删除我的数据", "token": data["token"],
                                     "acknowledge_uncertain": data["warning"]})
        return Page("账户已删除。已发消息和现有备份不受影响。再次点「主菜单」会建立新账户。")
    raise MenuError(STALE)


class PrivateConsole:
    def __init__(self, bot: BotService, application=None):
        self.bot = bot
        self.views: OrderedDict[int, View] = OrderedDict()
        self.application = application
        self.tokens = parse_workspace_tokens(bot.settings.papervane_workspace_tokens)
        self._lock = RLock()
        self._busy = set()
        self._executor = None

    def start(self):
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bot-operations")

    def close(self):
        if self._executor:
            self._executor.shutdown(wait=True)

    def busy(self, sender_id):
        with self._lock:
            return sender_id in self._busy

    def _background(self, message, choice, edit):
        try:
            self._run(message, choice, edit=edit)
        except Exception:
            # The write may already be committed. Never replay the button.
            log_skip(LOGGER, "bot", "reply_unconfirmed")
        finally:
            with self._lock:
                self._busy.discard(message["from"]["id"])

    def _request(self, *args, **kwargs):
        raise RuntimeError("Unbound console")

    def _prune(self):
        now = time.monotonic()
        with self._lock:
            while self.views and next(iter(self.views.values())).expires <= now:
                self.views.popitem(last=False)

    def has_view(self, sender_id):
        self._prune()
        return sender_id in self.views

    def selected(self, sender_id):
        self._prune()
        view = self.views.get(sender_id)
        return view.space_id if view else None

    def dismiss(self, sender_id):
        view = self.views.get(sender_id)
        if view:
            view.choices.clear()
            view.prompt = None

    def remember(self, sender_id, user, space_id, member):
        platform = user.is_platform_admin
        if not platform and member is None:
            self.dismiss(sender_id)
            return
        role = "owner" if platform else member.role.value
        self._save(sender_id, View(user.id, space_id, role, platform, 0, 0, {}, None))

    def _save(self, sender_id, view):
        with self._lock:
            self.views.pop(sender_id, None)
            view.expires = time.monotonic() + TTL
            self.views[sender_id] = view
            while len(self.views) > LIMIT:
                self.views.popitem(last=False)

    def _identity(self, sender, view, *, allow_new):
        with self.bot.database.session_factory() as db:
            if allow_new:
                user = self.bot._telegram_user(db, sender)
            else:
                user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == sender["id"]))
                if not is_formal_user(db, user) or (view and user.id != view.actor):
                    raise MenuError(STALE)
            auth = auth_response(db, user).model_dump(mode="json")
            authority = current_authority(db, user) if auth["user"]["is_platform_admin"] else None
            if auth["user"]["is_platform_admin"] and not authority:
                raise MenuError(STALE)
            spaces = auth["workspaces"]
            space = next((s for s in spaces if s["id"] == getattr(view, "space_id", None)), None)
            if view and not allow_new and (view.platform != user.is_platform_admin
                    or (view.message_id and view.authority != authority)
                    or (view.space_id and (not space or space["role"] != view.role))):
                raise MenuError("你的权限或工作空间已改变，请点下方「主菜单」。")
            if not space and spaces:
                own = self.bot._bot_workspace(db, user)
                space = next((s for s in spaces if own and s["id"] == own.id), spaces[0])
            c = Console(auth["user"], spaces, space, self._request, guided=self.bot.gate.enabled,
                        authority=authority)
            if c.guided:
                c.destinations = dict(db.execute(
                    select(TelegramChannel.id, TelegramChannel.telegram_chat_id)
                    .join(ChannelAuthorization, ChannelAuthorization.channel_id == TelegramChannel.id)
                    .where(ChannelAuthorization.telegram_user_id == user.id,
                           ChannelAuthorization.verification_status == ChannelVerificationStatus.verified,
                           ChannelAuthorization.telegram_role.in_(("creator", "administrator")),
                           TelegramChannel.status == ChannelStatus.active, TelegramChannel.bot_can_post.is_(True))
                ).all())
                c.publisher_check = self.bot.check_publisher
            if allow_new:
                db.commit()
            return c

    def _home(self, c: Console):
        lines = ["✈ Papervane · 自动转发" if c.guided else "Papervane · 自动转发"]
        if not c.space:
            lines.append("还没有工作空间。请向管理员获取邀请码，或向平台所有者申请开通码。" if not c.admin
                         else "还没有工作空间。请用开通码创建空间，或从「更多功能」进入平台管理。")
            return Page("\n".join(lines), [[btn("加入或开通空间" if not c.admin else "开通空间", "join")]])

        wid = c.space["id"]
        lines.append(f"{label(c.space)} · {ROLE[c.space['role']]}")
        with self.bot.database.session_factory() as db:
            totals = dict(db.execute(select(Subscription.status, func.count()).where(
                Subscription.workspace_id == wid,
            ).group_by(Subscription.status)).all())
            active = totals.get(SubscriptionStatus.active, 0)
            paused = totals.get(SubscriptionStatus.paused, 0)
            rows = []
            if c.manager:
                ready_channel, linked = db.execute(select(func.count().filter(
                    TelegramChannel.status == ChannelStatus.active,
                    TelegramChannel.bot_can_post.is_(True),
                ), func.count()).where(TelegramChannel.workspace_id == wid,
                                       TelegramChannel.status != ChannelStatus.disabled,
                                       TelegramChannel.id.in_(c.destinations) if c.guided else True)).one()
                if not ready_channel:
                    lines.append("频道暂时无法发帖，请恢复机器人的发布权限后重新绑定。" if linked else
                                 "请先绑定频道。把机器人设为频道管理员，并授予发帖权限。")
                    rows.append([btn("绑定频道", "connect")])
                else:
                    ready, total = db.execute(select(func.count().filter(
                        WorkspaceXSource.status == WorkspaceSourceStatus.enabled, XSource.status == XSourceStatus.active,
                    ), func.count()).select_from(WorkspaceXSource).join(WorkspaceXSource.source).where(
                        WorkspaceXSource.workspace_id == wid,
                    )).one()
                    if not total:
                        lines.append("频道已就绪。添加一个公开 X 账号，选择要转发的帖子。")
                        rows.append([btn("添加 X 账号", "sources.add")])
                    elif not ready:
                        lines.append("暂无可用的 X 账号，请检查验证状态或重新启用。")
                        rows.append([btn("检查 X 账号", "sources")])
                    else:
                        if not totals:
                            lines.append("频道和账号已就绪。选好转发内容，确认后才会启用。")
                        rows.append([btn("➕ 新建转发" if c.guided else "＋ 新建转发", "rules.new", from_home=True)])
        if totals:
            lines.insert(2, f"已启用 {active} 条　已暂停 {paused} 条")
        elif not c.manager:
            lines.append("暂无转发规则。请联系空间管理员配置。")
        rows.append([btn("转发规则", "rules"), btn("转发日志", "records")])
        return Page("\n".join(lines), rows)

    @staticmethod
    def _tools(c: Console, action: str) -> Page:
        if action == "workspace":
            rows = []
            if c.space:
                rows.extend([[btn("切换空间", "spaces"), btn("空间设置", "settings")],
                             [btn("成员与邀请", "team")]])
            else:
                rows.append([btn("个人设置 · 管理员私钥", "keys.settings")])
            rows.append([btn("开通空间" if c.admin else "加入或开通空间", "join")])
            return Page("工作空间", rows)
        if action == "health":
            rows = []
            if c.space:
                rows.extend([[btn("查看状态", "status"), btn("频道权限问题", "problems")],
                             [btn("采集与诊断", "diagnostics")]])
            if c.admin:
                rows.append([btn("运行与告警", "ops")])
            return Page("运行检查", rows)
        rows = []
        if c.manager:
            rows.append([btn("预览与试发", "trial")])
        rows.append([btn("我的资料与隐私", "privacy"), btn("使用帮助", "help")])
        if c.admin:
            rows.append([btn("平台管理", "platform")])
        return Page("更多功能", rows)

    def _alert(self, c, notice_id):
        with self.bot.database.session_factory() as db:
            item = db.get(AlertNotification, notice_id)
            if not item or item.recipient_user_id != c.user["id"] or item.status not in {"sent", "uncertain", "sending"}:
                raise MenuError("告警已不可用，请重新查看当前状态。")
            event = db.get(OperationalAlert, item.alert_id)
            channel_id = alert_channel_id(event) if event else None
            if channel_id and channel_recipients(db, channel_id, only_user_id=c.user["id"]):
                channel = db.get(TelegramChannel, channel_id)
                c.select(channel.workspace_id)
                return btn("", "diagnostics.alert", channel_id=channel.id, event_id=event.id)
            if c.admin:
                return btn("", "ops.alerts")
        raise MenuError("当前没有查看该告警的权限。")

    def _import(self, c, action, data):
        if not c.manager:
            raise MenuError("只有空间管理员能管理采集凭据。")
        key = self.tokens.get(c.space["id"])
        if not key:
            return Page(f"请让部署者在服务器为本空间配置 X 凭据并重启机器人。\n空间编号 {c.space['id']}\n"
                        "不要把密钥发到 Telegram。", [[btn("返回诊断", "diagnostics.key")]])
        if action == "import_key":
            current = c.ws("GET", "/x-credential")
            return Page(f"确认将服务器预设凭据载入「{label(c.space)}」？如有旧凭据将被替换。"
                        "使用官方接口可能产生费用。",
                        [[btn("确认载入", "import_key.confirm", version=current["updated_at"])],
                         [btn("取消", "diagnostics.key")]])
        c.ws("PUT", "/x-credential", {"bearer_token": key},
             params={"expected_updated_at": data["version"]} if data["version"] else {"expect_empty": True})
        return Page("已加密保存本空间的 X 凭据。", [[btn("返回诊断", "diagnostics.key")]])

    def _page(self, c: Console, choice: Button, text):
        action, data = choice.action, choice.data
        root = action.partition(".")[0]
        if action == "spaces":
            spaces, nav = paginate(c.spaces, data.get("page", 0), "spaces")
            return Page("选择后，本次私聊的操作会切换到对应空间。名称后为编号前八位。",
                        [[btn(label(s), "switch", target=s["id"])] for s in spaces] + nav)
        if action == "switch":
            c.select(data["target"])
            return self._home(c)
        if action == "home":
            return self._home(c)
        if action in {"workspace", "health", "more"}:
            return self._tools(c, action)
        if root == "privacy":
            return privacy(c, action, data)
        if root == "keys":
            with self.bot.database.session_factory() as db:
                return forward_keys.render(db, c, action, data, text)
        if root == "import_key":
            return self._import(c, action, data)
        if root in {"ops", "platform"} and not c.admin:
            raise MenuError("仅平台所有者可操作。")
        if root not in {"ops", "platform", "join"} and not c.space:
            raise MenuError("请先加入或开通工作空间。")
        if root in ROUTES:
            return ROUTES[root].render(c, action, data, text)
        raise MenuError(STALE)

    def _publish(self, c, page, *, edit=None, terminal=False, home=False):
        sender_id = c.user["telegram_id"]
        rows = list(page.rows)
        if not terminal and not home:
            rows.append([btn("取消" if page.prompt else "返回首页", "home")])
        keys = {}
        keyboard = []
        private_key = bool(page.copy_text and page.copy_text.startswith(KEY_PREFIX))
        if page.copy_text:
            # Keep administrator keys out of previews. Editing this page retires the copy button.
            caption = "复制管理员私钥" if private_key else "复制这串码"
            keyboard.append([{"text": caption, "copy_text": {"text": page.copy_text}}])
            edit = None
        for row in rows:
            buttons = []
            for button in row:
                key = "pv." + secrets.token_urlsafe(12)
                keys[key] = button
                title = clean(button.label, 100) or "查看"
                if c.guided and title in ICONS:
                    title = ICONS[title] + " " + title
                buttons.append({"text": bounded(title, 64), "callback_data": key})
            if buttons:
                keyboard.append(buttons)
        title = f"〔{label(c.space)}〕\n" if c.space and not (home or terminal) else ""
        params = dict(chat_id=sender_id, text=bounded(title + page.text),
                      link_preview_options={"is_disabled": True}, reply_markup={"inline_keyboard": keyboard})
        if edit is not None:
            try:
                self.bot.api.call("editMessageText", message_id=edit, **params)
            except TelegramApiError as exc:
                if exc.error_code != 400:
                    raise
                edit = None
        if edit is None:
            result = self.bot.api.call("sendMessage", protect_content=private_key or not page.copy_text, **params)
            edit = result["message_id"]
        if terminal:
            self.views.pop(sender_id, None)
            return
        self._save(sender_id, View(c.user["id"], c.space and c.space["id"], c.space and c.space["role"],
                                   c.admin, 0, edit, keys, page.prompt, bool(page.copy_text) and not private_key,
                                   c.authority))

    def _cancel_binding(self, user_id, *, binding_id=None):
        with self.bot.database.session_factory.begin() as db:
            now = utc_now()
            pending = update(ChannelBindingRequest).where(
                ChannelBindingRequest.requested_by_user_id == user_id,
                ChannelBindingRequest.completed_at.is_(None), ChannelBindingRequest.expires_at > now,
            )
            if binding_id is not None:
                pending = pending.where(ChannelBindingRequest.id == binding_id)
            db.execute(pending.values(expires_at=now))

    def cancel_selection(self, sender_id):
        with self.bot.database.session_factory() as db:
            uid = db.scalar(select(TelegramUser.id).where(TelegramUser.telegram_id == sender_id))
        if uid is not None:
            self._cancel_binding(uid)

    def _run(self, message, choice, *, start=False, text=None, edit=None):
        sender = message["from"]
        view = self.views.get(sender["id"])
        self.dismiss(sender["id"])
        action = choice.action
        try:
            if not start and action != "alert" and (not view or view.expires <= time.monotonic()):
                raise MenuError(STALE)
            c = self._identity(sender, view, allow_new=start)
            if start and not c.space and (action in {"records", "sources", "channels", "rules", "spaces"}
                                         or (action == "health" and not c.admin)):
                choice = btn("", "home")
                action = choice.action
            if action == "alert":
                choice = self._alert(c, choice.data["notice"])
            if action == "connect.page":
                self.bot._handle_connect(message, page=choice.data["page"])
                return
            if action == "connect":
                if "target" in choice.data:
                    c.select(choice.data["target"])
                if not c.manager:
                    raise MenuError("请联系空间管理员绑定频道。")
                self.bot._handle_connect(message, workspace_id=c.space["id"])
                return
            if action == "help":
                self.bot._send_help(sender["id"])
                return
            if action in {"status", "problems"} and c.space:
                show = self.bot._handle_status if action == "status" else self.bot._handle_problems
                show(message, workspace_id=c.space["id"])
                return
            if start or action in {"home", "switch", "alert"}:
                self._cancel_binding(c.user["id"])
            if self.application is None:
                from apps.api.app.main import create_app
                self.application = create_app(self.bot.settings, database=self.bot.database)
                self.application.state.test_delivery_api = self.bot.api
            with LocalAPI(self.application).as_user(c.user, authority=c.authority) as c.request:
                page = self._page(c, choice, text)
            self._publish(c, page, edit=edit, terminal=action in {"privacy.erase", "keys.redeem"},
                          home=action in {"home", "switch"})
        except MenuError as exc:
            self._notice(sender["id"], str(exc))
        except (TelegramApiError, TelegramPreflightTimeout):
            raise
        except Exception:
            log_skip(LOGGER, "bot", "menu_error")
            self._notice(sender["id"], UNCONFIRMED)

    def _notice(self, sender_id, text):
        self.bot.api.call("sendMessage", chat_id=sender_id, text=text + "\n点下方「主菜单」返回首页。",
                          protect_content=True, link_preview_options={"is_disabled": True},
                          reply_markup=self.bot._navigation_keyboard())

    def open(self, message, action="home", **data):
        self._prune()
        self._run(message, btn("", action, **data), start=True)

    def binding_choices(self, sender, page):
        self._prune()
        try:
            c = self._identity(sender, self.views.get(sender["id"]), allow_new=False)
        except MenuError as exc:
            self._notice(sender["id"], str(exc))
            return
        self._cancel_binding(c.user["id"])
        self._publish(c, page, home=True)

    def input(self, message, text):
        sender_id = message["from"]["id"]
        view = self.views.get(sender_id)
        self._prune()
        code = bool(view and view.prompt and view.prompt.action in CODES)
        private_key = KEY_PREFIX in text.lower()
        secret = re.search(r"(?i)\bbearer\s+|[0-9]{5,}:[\w-]{20,}|[A-Za-z0-9_%-]{43,}", text)
        msg_id = message.get("message_id")
        if (code or secret or private_key) and type(msg_id) is int:
            try:
                self.bot.api.call("deleteMessage", chat_id=sender_id, message_id=msg_id)
            except (TelegramApiError, TelegramPreflightTimeout):
                log_skip(LOGGER, "bot", "input_cleanup_failed")
        if private_key and not (code and view.prompt.action == "keys.redeem"):
            self.dismiss(sender_id)
            self._notice(sender_id, "已取消操作，请检查并删除含私钥的消息。"
                         "仅在「工作空间」的设置中点「管理员私钥」后，单独发送私钥。")
            return
        if secret and not code:
            self.dismiss(sender_id)
            self._notice(sender_id, "疑似误发凭据或邀请码，已取消操作。如是有效密钥，请立即更换。")
            return
        if not view or not view.prompt:
            return
        if view.expires <= time.monotonic():
            self._notice(sender_id, STALE)
            return
        replied = message.get("reply_to_message")
        if type(msg_id) is not int or msg_id <= view.message_id or (
            replied and replied.get("message_id") != view.message_id
        ) or any(field in message for field in ("forward_origin", "forward_date", "via_bot", "sender_chat")):
            self._notice(sender_id, "请直接回复最新提示，勿使用转发消息。")
            return
        self._run(message, view.prompt, text=text)

    def callback(self, callback):
        self._prune()
        message = callback["message"]
        sender = callback["from"]
        key = callback["data"]
        view = self.views.get(sender["id"])
        alert = re.fullmatch(r"notice:([0-9a-f-]{36})", key)
        choice = view.choices.get(key) if view and view.message_id == message.get("message_id") else None
        slow = choice and self._executor and (
            choice.action in SLOW or choice.action == "sources.verify" and choice.data.get("confirmed")
        )
        busy = self.busy(sender["id"])
        full = slow and len(self._busy) >= 4
        ack = (BUSY if busy else "操作较多，暂未执行，请稍后再点。" if full else
               "正在处理，请等待结果。" if slow else "" if choice or alert else STALE)
        # Only consume accepted work. A full pool tells the user to try again.
        # Retire accepted buttons before the acknowledgement can time out.
        if choice and not (busy or full):
            self.dismiss(sender["id"])
        try:
            self.bot.api.call("answerCallbackQuery", callback_query_id=callback["id"],
                              **({"text": ack} if ack else {}))
        except TelegramApiError as exc:
            if exc.error_code != 400:
                raise
            if choice and not (busy or full):
                # An expired Telegram query must not approve a pending write.
                self._notice(sender["id"], "本次点击已失效，操作未执行。")
                return
        event = {"from": sender, "chat": message["chat"]}
        if busy or full:
            return
        if not view and not alert:
            # A pre-upgrade or expired message may be the only visible navigation.
            self._notice(sender["id"], "菜单已失效，操作未执行。")
            return
        if alert:
            self._run(event, btn("", "alert", notice=alert[1]))
        elif slow:
            # Only the poller submits work. Bound the pool without queuing stale confirmations.
            with self._lock:
                self._busy.add(sender["id"])
                self.dismiss(sender["id"])
            self._executor.submit(self._background, event, choice, view.message_id)
        elif choice:
            self._run(event, choice, edit=None if view.copyable else view.message_id)

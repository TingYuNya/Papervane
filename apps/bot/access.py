"""First-use Telegram membership verification, scoped to this Bot and chat pair."""
from __future__ import annotations

import logging
import re
from hashlib import sha256

from sqlalchemy import select

from apps.api.app.auth.service import add_audit_log, ensure_personal_workspace, is_formal_user
from apps.api.app.db import AuditLog, TelegramUser, WorkspaceMember
from apps.runtime_guard import OperationTimeout, deadline
from infra.deploy.validate_ip_env import JOIN_KEYS, validate_join

from .telegram_api import TelegramApiError

LOG = logging.getLogger("telegram-bot")
CHECK = "membership.check"
ACTION = "auth.telegram.joined"


def is_member(result, expected_id: int) -> bool:
    user = result.get("user") if isinstance(result, dict) else None
    if not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] != expected_id:
        raise ValueError("成员身份未核实")
    state = result.get("status")
    if state in ("creator", "administrator", "member"):
        return True
    if state in ("left", "kicked"):
        return False
    if state == "restricted" and type(result.get("is_member")) is bool:
        return result["is_member"]
    raise ValueError("无法识别成员状态")


class MembershipGate:
    def __init__(self, settings):
        config = {k: getattr(settings, k.lower()) for k in JOIN_KEYS}
        validate_join(config, required=not settings.demo_auth_available)
        self.enabled = bool(config[JOIN_KEYS[0]])
        self.targets = [(int(config[k]), config[u]) for k, u in zip(JOIN_KEYS[:2], JOIN_KEYS[2:], strict=True)
                        if config[k]]

    def _scope(self, bot_id):
        pair = [str(bot_id), *(str(key) for key, _ in self.targets)]
        return sha256("/".join(pair).encode()).hexdigest()

    def _verified(self, db, uid, scope):
        return db.scalar(select(AuditLog.id).join(TelegramUser, TelegramUser.id == AuditLog.actor_user_id)
                         .where(TelegramUser.telegram_id == uid, AuditLog.action == ACTION,
                                AuditLog.target_id == scope).limit(1)) is not None

    def _save(self, bot, sender, scope):
        with bot.database.session_factory.begin() as db:
            user = bot._telegram_user(db, sender)
            if not is_formal_user(db, user):
                raise ValueError("此账号不能用于正式转发")
            # The upsert serializes first contact for this user. Never change a
            # team member's role, nor grant platform privileges on registration.
            if self._verified(db, sender["id"], scope):
                return
            if not user.is_platform_admin and not db.scalar(
                select(WorkspaceMember.id).where(WorkspaceMember.user_id == user.id).limit(1)
            ):
                ensure_personal_workspace(db, user)
            add_audit_log(db, action=ACTION, actor_user_id=user.id,
                          target_type="membership_check", target_id=scope)

    def _check(self, bot, sender_id):
        missing = []
        for (chat_id, invite), label, types in zip(
            self.targets, ("📢 加入频道", "💬 加入群聊"), (("channel",), ("group", "supergroup")), strict=True
        ):
            chat = bot.api.call("getChat", chat_id=chat_id)
            if not isinstance(chat, dict) or chat.get("id") != chat_id or chat.get("type") not in types:
                raise ValueError("目标类型不符")
            admin = bot.api.call("getChatMember", chat_id=chat_id, user_id=bot.bot_user_id)
            if not is_member(admin, bot.bot_user_id) or admin["status"] != "administrator":
                raise ValueError("Bot 缺少管理员权限")
            member = bot.api.call("getChatMember", chat_id=chat_id, user_id=sender_id)
            if is_member(member, sender_id):
                continue
            name = chat.get("username")
            if isinstance(name, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", name):
                url = "https://t.me/" + name
            elif invite:
                url = invite
            else:
                raise ValueError("私有会话缺少邀请链接")
            missing.append({"text": label, "url": url})
        return missing

    def allow(self, bot, sender, callback=None):
        if not self.enabled:
            # Isolated demo sessions have no Telegram membership lookup.
            bot.flood.member(sender["id"])
            return True
        uid = sender["id"]
        scope = self._scope(bot.bot_user_id)
        retry = bool(callback and callback["data"] == CHECK)
        with bot.database.session_factory() as db:
            passed = self._verified(db, uid, scope)
        if passed:
            bot.flood.member(uid)
        if passed and not retry:
            return True
        if callback:
            bot.api.call("answerCallbackQuery", callback_query_id=callback["id"],
                         text="已通过验证，请使用最新菜单。" if passed else "正在核验加入状态…")
        if passed:
            return False
        bot.console.dismiss(uid)
        rows = []
        try:
            if not bot.bot_user_id:
                raise ValueError("Bot 身份未确认")
            with deadline(10):
                missing = self._check(bot, uid)
            if not missing:
                self._save(bot, sender, scope)
                bot.flood.member(uid)
        except (TelegramApiError, OperationTimeout, ValueError) as exc:
            if getattr(exc, "error_code", None) in (401, 429):
                raise
            LOG.warning("membership check unavailable type=%s", type(exc).__name__)
            text = "⚠️ 暂时无法核验，请稍后重试。若持续失败，请联系运营者检查群聊、频道和机器人管理员权限。"
        else:
            if not missing:
                # The original update may be an old confirmation or a native
                # picker response. Start a fresh interaction after verification.
                bot.api.call("sendMessage", chat_id=uid, text="✅ 验证通过。转发在首页，其他功能在输入框下方。",
                             protect_content=True, reply_markup=bot._navigation_keyboard())
                bot.console.open({"from": sender})
                return False
            rows.append(missing)
            text = ("👋 欢迎使用 Papervane\n首次使用需同时加入指定频道和群聊。\n"
                    "请完成下方剩余步骤，回到这里点「验证加入」。需审批时请等待通过。")
        rows.append([{"text": "✅ 验证加入", "callback_data": CHECK}])
        bot.api.call("sendMessage", chat_id=uid, text=text, protect_content=True,
                     reply_markup={"inline_keyboard": rows})
        return False

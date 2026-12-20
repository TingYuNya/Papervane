"""Offline onboarding in the same update handler used by the long poller."""
import secrets

import pytest
from sqlalchemy import func, select

from apps.api.app.db import (
    AuditLog, ChannelAuthorization, ChannelBindingRequest, Subscription, TelegramChannel, TelegramUser, Workspace,
    WorkspaceMember, WorkspaceRole,
)
from apps.api.tests.test_bot_service import seed_workspace_owner
from apps.api.tests.test_buttons_binding import _request_id, _shared_update
from apps.api.tests.test_buttons_log import click, labels
from apps.api.tests.test_post_pipeline import activate_pipeline
from apps.api.tests.test_private_console import Chat
from apps.bot.access import ACTION, CHECK, is_member
from apps.bot.service import BOT_MENU
from apps.bot.telegram_api import TelegramApiError, TelegramPreflightTimeout
from apps.x_api import XUser
from infra.deploy.validate_ip_env import JOIN_KEYS, validate_join


class GateChat(Chat):
    def __init__(self, app, settings, uid=501, group=-100202):
        options = settings.model_copy(update={
            "telegram_required_channel_id": "-100201", "telegram_required_group_id": str(group),
            "demo_auth_enabled": False,
        })
        super().__init__(app, options, uid)
        self.targets = {-100201: "channel", group: "supergroup"}
        self.members = {}
        self.checked = []
        self.admin = True
        self.failure = None
        self.hidden = False

    def call(self, method, **params):
        if method in ("getChat", "getChatMember") and params["chat_id"] in self.targets:
            key = params["chat_id"]
            self.checked.append((method, key))
            if self.failure:
                raise self.failure
            if method == "getChat":
                return {"type": self.targets[key], "id": key,
                        "username": None if self.hidden else "demo_" + self.targets[key]}
            uid = params["user_id"]
            if uid == self.bot.bot_user_id:
                return {"user": {"id": uid}, "status": "administrator" if self.admin else "member"}
            return {"user": {"id": uid}, "status": self.members.get(key, "left")}
        if method == "sendMessage" and any(
            "url" in b for row in params.get("reply_markup", {}).get("inline_keyboard", []) for b in row
        ):
            assert params["protect_content"]
            self.calls.append((method, params))
            self.serial += 1
            return {"message_id": self.serial}
        return super().call(method, **params)

    def join(self):
        self.members = dict.fromkeys(self.targets, "member")

    def verify(self):
        assert self.last["reply_markup"]["inline_keyboard"][-1][0]["callback_data"] == CHECK
        self.callback(CHECK, self.serial)


@pytest.mark.parametrize("status,flag,passed", [
    ("creator", None, True), ("administrator", None, True), ("member", None, True),
    ("restricted", True, True), ("restricted", False, False), ("left", None, False), ("kicked", None, False),
])
def test_member_states(status, flag, passed):
    assert is_member({"user": {"id": 501}, "status": status, "is_member": flag}, 501) is passed


@pytest.mark.parametrize("bad", [None, {}, {"user": {"id": 502}, "status": "creator"},
                                 {"user": {"id": 501}, "status": "restricted", "is_member": 1},
                                 {"user": {"id": 501}, "status": "pending"}])
def test_unknown_membership_is_never_a_pass(bad):
    with pytest.raises(ValueError):
        is_member(bad, 501)


def test_recheck_and_restart_do_not_grant_platform_ownership(app, settings):
    chat = GateChat(app, settings)
    chat.say("开始")
    assert labels(chat) == ["📢 加入频道", "💬 加入群聊", "✅ 验证加入"]
    assert [b["url"] for b in chat.last["reply_markup"]["inline_keyboard"][0]] == [
        "https://t.me/demo_channel", "https://t.me/demo_supergroup"]
    chat.members[-100201] = "member"
    chat.verify()
    assert labels(chat) == ["💬 加入群聊", "✅ 验证加入"]
    chat.members = {-100202: "member"}
    chat.verify()
    assert labels(chat) == ["📢 加入频道", "✅ 验证加入"]
    with app.state.database.session_factory() as db:
        assert not db.scalar(select(TelegramUser))
    chat.join()
    chat.verify()
    assert labels(chat) == ["📡 绑定频道", "📋 转发规则", "📊 转发日志"]
    chat.callback(CHECK, chat.serial)
    assert "已通过" in chat.calls[-1][1]["text"]
    second = GateChat(app, settings)
    second.say("开始")
    assert not second.checked and "自动转发" in second.last["text"]
    other = GateChat(app, settings, group=-100203)
    other.say("开始")
    assert "验证加入" in str(labels(other))
    other.join()
    other.verify()
    with app.state.database.session_factory() as db:
        assert not db.scalars(select(TelegramUser)).one().is_platform_admin
        assert db.scalars(select(WorkspaceMember)).one().role == WorkspaceRole.owner
        assert db.scalar(select(func.count(Workspace.id))) == 1
        assert db.scalar(select(func.count(AuditLog.id).filter(AuditLog.action == ACTION))) == 2


def test_blocked_entries_do_not_bind_or_expose_content(app, settings):
    seed_workspace_owner(app)
    chat = GateChat(app, settings)
    for action in ("/start connect_x", "转发规则", "📊 转发日志", "👥 工作空间", "/privacy", "/status", "/id"):
        chat.say(action)
        assert labels(chat)[-1] == "✅ 验证加入" and not chat.bot.console.has_view(501)
    for key in ("pv.stale", "notice:old", "connect:old"):
        chat.callback(key, chat.serial)
        assert "验证加入" in str(labels(chat))
    chat.bot.process_update(_shared_update(chat.uid, 14))
    assert "验证加入" in str(labels(chat))
    with app.state.database.session_factory() as db:
        assert not db.scalar(select(ChannelBindingRequest))
        assert not db.scalar(select(TelegramChannel))
    chat.join()
    chat.callback("pv.stale", chat.serial)
    assert "自动转发" in chat.last["text"]


@pytest.mark.parametrize("problem", ["timeout", "forbidden", "missing_admin", "wrong_type", "private"])
def test_failed_checks_offer_retry_without_secrets(app, settings, problem, caplog):
    chat = GateChat(app, settings)
    secret = secrets.token_urlsafe(20)
    if problem == "timeout":
        chat.failure = TelegramPreflightTimeout(secret)
    elif problem == "forbidden":
        chat.failure = TelegramApiError("getChatMember", 403, secret)
    elif problem == "missing_admin":
        chat.admin = False
    elif problem == "wrong_type":
        chat.targets[-100202] = "channel"
    else:
        chat.hidden = True
    chat.say("/start")
    assert "暂时无法核验" in chat.last["text"] and labels(chat) == ["✅ 验证加入"]
    assert secret not in caplog.text + str(chat.calls)
    assert not chat.bot.console.has_view(501)
    chat.join()
    chat.admin = True
    chat.failure = None
    chat.targets[-100202] = "group"
    chat.verify()
    assert "自动转发" in chat.last["text"]


def test_private_links_and_config_validation(app, settings):
    url = "https://t.me/+" + secrets.token_urlsafe(16)
    other = "https://t.me/+" + secrets.token_urlsafe(16)
    options = settings.model_copy(update={"telegram_required_channel_url": url, "telegram_required_group_url": other})
    chat = GateChat(app, options)
    chat.hidden = True
    chat.say("开始")
    assert [b["url"] for b in chat.last["reply_markup"]["inline_keyboard"][0]] == [url, other]
    assert url not in repr(options)
    values = dict(zip(JOIN_KEYS, ["-100201", "-100202", url, other], strict=True))
    validate_join(values, required=True)
    for key, value in [(0, "1"), (0, ""), (0, "-100202"), (1, "-9999999999999999"),
                       (2, "https://t.me.evil.invalid/+abcdef"), (2, other), (3, url+"?x=1")]:
        with pytest.raises(ValueError) as error:
            validate_join({**values, JOIN_KEYS[key]: value}, required=True)
        assert url not in str(error.value)
    with pytest.raises(ValueError):
        validate_join({}, required=True)


def test_first_forward_only_needs_target_and_source(app, settings, monkeypatch):
    class Lookup:
        def lookup_user(self, username):
            return XUser("123098", username, "示例")

    monkeypatch.setattr("apps.api.app.api.resources.build_public_x_provider", lambda *a, **kw: Lookup())
    chat = GateChat(app, settings)
    chat.join()
    chat.say("开始")
    click(chat, "📡 绑定频道")
    chat.bot.process_update(_shared_update(chat.uid, _request_id(chat)))
    assert "转发到" in chat.last["text"] and "测试频道" in chat.last["text"]
    chat.say("https://x.com/sky_demo/status/123")
    assert "帖子链接不能用" in chat.last["text"]
    chat.say("@sky_demo")
    click(chat, "✅ 确认添加")
    assert "@sky_demo →" in chat.last["text"] and "测试频道" in chat.last["text"]
    assert "立即运行" in chat.last["text"]
    assert "原帖、引用、回复、转帖" in chat.last["text"] and "5 分钟" in chat.last["text"]
    with app.state.database.session_factory() as db:
        assert not db.scalar(select(Subscription))
    click(chat, "✅ 确认创建并运行")
    assert "已创建并运行" in chat.last["text"]
    with app.state.database.session_factory() as db:
        rule = db.scalars(select(Subscription)).one()
        assert rule.channel_id == db.scalar(select(TelegramChannel.id))
        assert rule.include_originals and rule.include_quotes and rule.include_replies and rule.include_reposts
    expected = ["自动转发", "X 账号", "Telegram 频道", "工作空间", "运行检查", "更多功能"]
    for (key, _), title in zip([b for row in BOT_MENU for b in row], expected, strict=True):
        chat.say(key)
        assert title in chat.last["text"]
    click(chat, "❓ 使用帮助")
    assert "令牌由运营者配置" in chat.last["text"]


def test_membership_does_not_elevate_existing_reader(app, settings):
    _, space = seed_workspace_owner(app, 502)
    with app.state.database.session_factory.begin() as db:
        user = TelegramUser(telegram_id=501, first_name="读者")
        db.add(user)
        db.flush()
        db.add(WorkspaceMember(workspace_id=space, user_id=user.id, role=WorkspaceRole.viewer))
    chat = GateChat(app, settings)
    chat.join()
    chat.say("开始")
    assert labels(chat) == ["📋 转发规则", "📊 转发日志"]
    assert chat.view.space_id == space


def test_existing_account_reaches_review_after_choosing_new_channel(client, app, settings):
    activate_pipeline(client, app, settings, telegram_id=93111)
    chat = GateChat(app, settings, 93111)
    chat.join()
    chat.say("开始")
    chat.say("📡 频道管理")
    click(chat, "📡 绑定频道")
    chat.bot.process_update(_shared_update(chat.uid, _request_id(chat)))
    assert "@openai →" in chat.last["text"] and "✅ 确认创建并运行" in labels(chat)
    click(chat, "🏠 返回首页")
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count(Subscription.id))) == 1


@pytest.mark.parametrize("failure,notice", [
    ("actor", "频道所有者"), ("bot", "机器人"), ("wrong_id", "频道所有者"), ("timeout", "稍后重试"),
])
def test_recheck_before_creating_rule(client, app, settings, monkeypatch, failure, notice):
    activate_pipeline(client, app, settings, telegram_id=93111)
    chat = GateChat(app, settings, 93111)
    chat.join()
    chat.say("开始")
    click(chat, "📡 绑定频道")
    chat.bot.process_update(_shared_update(chat.uid, _request_id(chat)))
    if failure == "actor":
        chat.actor_member = {"status": "administrator", "can_post_messages": False}
    elif failure == "bot":
        chat.bot_member = {"status": "member"}
    elif failure == "wrong_id":
        chat.actor_member = {"status": "creator", "user": {"id": 36}}
    else:
        original = chat.call

        def unavailable(method, **params):
            if method == "getChatMember":
                raise TelegramPreflightTimeout()
            return original(method, **params)

        monkeypatch.setattr(chat, "call", unavailable)
    click(chat, "✅ 确认创建并运行")
    assert notice in chat.last["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count(Subscription.id))) == 1


def test_multiple_destinations_rechecked_at_review(client, app, settings):
    from apps.api.app.db import ChannelStatus
    wid, _, _, _ = activate_pipeline(client, app, settings, telegram_id=93111)
    with app.state.database.session_factory.begin() as db:
        db.add_all([TelegramChannel(workspace_id=wid, title=title, telegram_chat_id=key,
                                   status=ChannelStatus.active, bot_can_post=True)
                    for title, key in (("甲频道", -100333), ("乙频道", -100444), ("其他成员频道", -100555))])
        db.flush()
        uid = db.scalar(select(TelegramUser.id).where(TelegramUser.telegram_id == 93111))
        for channel in db.scalars(select(TelegramChannel).where(TelegramChannel.title.in_(["甲频道", "乙频道"]))):
            db.add(ChannelAuthorization(channel_id=channel.id, telegram_user_id=uid, telegram_role="administrator"))
    chat = GateChat(app, settings, 93111)
    chat.join()
    chat.say("开始")
    click(chat, "➕ 新建转发", "@openai")
    assert not any("其他成员频道" in title for title in labels(chat))
    assert any("乙频道" in title for title in labels(chat))
    target = next(t for t in labels(chat) if "甲频道" in t)
    with app.state.database.session_factory.begin() as db:
        db.scalar(select(TelegramChannel).where(TelegramChannel.title == "甲频道")).bot_can_post = False
    click(chat, target)
    assert "无法发帖" in chat.last["text"] and "✅ 确认创建并运行" not in labels(chat)


def test_new_channel_requires_account_choice_when_several_are_available(client, app, settings):
    from apps.api.app.db import XSource, XSourceStatus
    from apps.api.tests.test_workspace_resources import create_source

    wid, _, _, _ = activate_pipeline(client, app, settings, telegram_id=93111)
    item = create_source(client, wid, "second_demo")
    with app.state.database.session_factory.begin() as db:
        src = db.get(XSource, item["id"])
        src.status = XSourceStatus.active
        src.x_user_id = "333444"
    chat = GateChat(app, settings, 93111)
    chat.join()
    chat.say("开始")
    chat.say("📡 频道管理")
    click(chat, "📡 绑定频道")
    chat.bot.process_update(_shared_update(chat.uid, _request_id(chat)))
    assert {"@second_demo", "@openai"} <= set(labels(chat))
    click(chat, "@second_demo")
    assert "@second_demo →" in chat.last["text"] and "✅ 确认创建并运行" in labels(chat)
    click(chat, "✅ 确认创建并运行")
    with app.state.database.session_factory() as db:
        rule = db.scalars(select(Subscription).where(Subscription.x_source_id == item["id"])).one()
        assert db.get(TelegramChannel, rule.channel_id).telegram_chat_id == chat.chat["id"]


def test_membership_is_scoped_to_bot_user_and_both_chats(app, settings):
    owner = GateChat(app, settings)
    owner.join()
    owner.say("开始")
    stranger = GateChat(app, settings, uid=502)
    stranger.say("开始")
    assert "验证加入" in str(labels(stranger))
    stranger.join()
    stranger.verify()
    assert stranger.view.space_id != owner.view.space_id
    changed = GateChat(app, settings)
    changed.bot.bot_user_id = 999002
    changed.say("开始")
    assert "验证加入" in str(labels(changed))
    with pytest.raises(ValueError, match="TELEGRAM_REQUIRED_CHANNEL_ID"):
        Chat(app, settings.model_copy(update={"demo_auth_enabled": False}))

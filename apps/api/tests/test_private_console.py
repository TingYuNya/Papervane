"""End-to-end private chat interactions through BotService and the in-process ASGI app."""
import json
from itertools import count
import secrets

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select

from apps.api.app.db import (
    ChannelBindingRequest, Subscription, TelegramUser, WebSession, WorkspaceMember,
    WorkspaceRole, WorkspaceXCredential, XSource,
)
from apps.api.tests.test_bot_service import FakeTelegramApi, private_message, seed_workspace_owner
from apps.api.tests.test_channel_alerts import channel_scenario as _channel_scenario
from apps.api.tests.test_telemetry import monitor
from apps.api.tests.test_test_deliveries import add_media, setup_test
from apps.bot.service import BotService
from apps.x_api import XUser

channel_scenario = _channel_scenario


class Chat(FakeTelegramApi):
    def __init__(self, app, settings, uid=501):
        super().__init__()
        self.uid = uid
        self.serial = 100
        self.bot = BotService(settings, app.state.database, self, application=app)
        # Functional scripts represent consecutive interactive steps. Flood
        # tests supply their own clock to deliver updates at the same instant.
        self.bot.flood.clock = count(100, 6).__next__
        self.bot.bot_user_id = 999001
        self.bot.bot_username = "sample_bot"

    def call(self, method, **params):
        if method in {"editMessageText", "sendMessage"}:
            assert len(params["text"].encode("utf-16-le")) <= 8192
            for row in params.get("reply_markup", {}).get("inline_keyboard", []):
                assert row
                for button in row:
                    assert "web_app" not in button and "url" not in button
                    if "copy_text" not in button:
                        assert 1 <= len(button["callback_data"].encode()) <= 64
            self.calls.append((method, params))
            self.serial += 1
            return {"message_id": params.get("message_id", self.serial)}
        if method == "deleteMessage":
            self.calls.append((method, params))
            return True
        return super().call(method, **params)

    def say(self, text):
        self.serial += 1
        self.bot.process_update(private_message(text, user_id=self.uid, update_id=self.serial))

    @property
    def last(self):
        return next(params for method, params in reversed(self.calls) if method in {"sendMessage", "editMessageText"})

    @property
    def view(self):
        return self.bot.console.views[self.uid]

    def key(self, action, index=0):
        keys = [k for k, choice in self.view.choices.items() if choice.action == action]
        assert keys, (action, self.last["text"][:120], [b.action for b in self.view.choices.values()])
        return keys[index]

    def press(self, *actions):
        for action in actions:
            # A home destination may now require a visible reply-keyboard group
            # before the inline action. Keep every nested page strict.
            if self.last["text"].startswith("Papervane · 自动转发\n"):
                route = {
                    "sources": "X 账号", "channels": "频道管理",
                    "team": "工作空间", "settings": "工作空间", "spaces": "工作空间",
                    "diagnostics": "运行检查", "ops": "运行检查",
                    "trial": "更多功能", "privacy": "更多功能", "help": "更多功能", "platform": "更多功能",
                }.get(action)
                if route:
                    self.say(route)
                    if action in {"sources", "channels"}:
                        continue
            self.callback(self.key(action), self.view.message_id)

    def callback(self, key, mid, *, sender=None, chat_type="private"):
        self.serial += 1
        self.bot.process_update({"update_id": self.serial, "callback_query": {
            "from": {"id": sender or self.uid, "is_bot": False}, "id": str(self.serial), "data": key,
            "message": {"message_id": mid, "from": {"id": self.bot.bot_user_id, "is_bot": True},
                        "chat": {"id": self.uid, "type": chat_type}},
        }})


def test_from_private_start_to_new_rule_then_pause_and_resume(app, settings, monkeypatch):
    _, space = seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("/start")
    chat.press("connect")
    request_id = chat.last["reply_markup"]["keyboard"][0][0]["request_chat"]["request_id"]
    message = private_message("", update_id=200)
    message["message"]["chat_shared"] = {"request_id": request_id, "chat_id": chat.chat["id"]}
    chat.bot.process_update(message)
    assert "已连接" in chat.last["text"]

    class Source:
        def lookup_user(self, username):
            return XUser("623450001", username, "模拟账号")

    monkeypatch.setattr("apps.api.app.api.resources.build_public_x_provider", lambda *a, **kw: Source())
    chat.say("控制台")
    chat.press("sources", "sources.add")
    chat.say("@sample_1")
    assert "确认添加" in str(chat.last)
    chat.press("sources.create", "rules.new", "rules.channels", "rules.editor", "rules.review")
    with app.state.database.session_factory() as db:
        assert db.scalar(select(Subscription)) is None
    key, mid = chat.key("rules.save"), chat.view.message_id
    chat.callback(key, mid)
    chat.callback(key, mid)
    assert chat.calls[-1][0] == "answerCallbackQuery" and "失效" in chat.calls[-1][1]["text"]
    with app.state.database.session_factory() as db:
        rule = db.scalars(select(Subscription)).one()
        assert rule.workspace_id == space and rule.status.value == "active"
        assert db.scalar(select(WebSession)) is None
    for expected in ("paused", "active"):
        chat.say("/rules")
        chat.press("rules.view")
        change = next(k for k, b in chat.view.choices.items() if b.data.get("operation") == expected)
        chat.callback(change, chat.view.message_id)
        chat.press("rules.apply")
        with app.state.database.session_factory() as db:
            assert db.scalar(select(Subscription)).status.value == expected


def test_private_preview_does_not_send_until_confirmed_and_never_replays(client, app, settings):
    setup_test(client, app, settings)
    add_media(app, text="模拟长文" + "🌞" * 3200, count=12)
    chat = Chat(app, settings, 88001)
    chat.say("/start")
    chat.press("trial", "trial", "trial", "trial.confirm")
    assert not app.state.test_delivery_api.calls
    key, mid = chat.key("trial.send"), chat.view.message_id
    chat.callback(key, mid)
    assert "已发送" in chat.last["text"]
    calls = list(app.state.test_delivery_api.calls)
    assert [m for m, _ in calls].count("sendMediaGroup") == 2
    chat.callback(key, mid)
    assert calls == app.state.test_delivery_api.calls


def test_rejected_callbacks_expiry_revocation_and_binding_cancellation(app, settings):
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("/start")
    key, mid = chat.key("rules"), chat.view.message_id
    chat.callback(key, mid, sender=502)
    chat.callback(key, mid, chat_type="group")
    assert len(chat.calls) == 2 and chat.calls[0][1]["reply_markup"]["is_persistent"]
    chat.callback(key, mid + 1)
    assert "失效" in chat.calls[-1][1]["text"]
    chat.view.expires = 0
    chat.callback(key, mid)
    assert "失效" in chat.calls[-1][1]["text"]
    chat.say("/start")
    chat.press("connect")
    chat.say("/cancel")
    with app.state.database.session_factory() as db:
        from apps.api.app.auth.session import normalized_utc, utc_now
        assert normalized_utc(db.scalar(select(ChannelBindingRequest)).expires_at) <= utc_now()
    chat.press("sources", "sources.add")
    chat.say("sample_2")
    with app.state.database.session_factory.begin() as db:
        db.scalar(select(WorkspaceMember)).role = WorkspaceRole.viewer
    chat.press("sources.create")
    assert "权限" in chat.last["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(XSource)) is None


def test_join_switch_and_privacy_no_code_in_callbacks_or_logs(app, settings, caplog):
    _, space = seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("/start")
    chat.press("team", "team.new", "team.days", "team.confirm_invite", "team.create")
    code = chat.last["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"]
    assert code not in repr(chat.view) and chat.last["protect_content"] is False
    guest = Chat(app, settings, 9101)
    guest.say("/join")
    guest.press("join.invitation", "join.ready")
    guest.say(code)
    assert "已进入" in guest.last["text"] and guest.view.space_id == space
    assert guest.calls[-2][0] == "deleteMessage"
    assert code not in caplog.text and code not in repr(guest.calls)
    guest.press("home")
    assert all(p["protect_content"] for m, p in guest.calls if m == "sendMessage")
    assert "绑定频道" not in str(guest.last)
    guest.press("privacy", "privacy.prepare")
    key, mid = guest.key("privacy.erase"), guest.view.message_id
    guest.callback(key, mid)
    assert "账户已删除" in guest.last["text"]
    guest.callback(key, mid)
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(TelegramUser)) == 1
        assert db.scalar(select(WebSession)) is None


def test_bot_only_settings_secure_import_and_guard_against_replacement(app, settings, monkeypatch, caplog):
    uid, space = seed_workspace_owner(app)
    with app.state.database.session_factory.begin() as db:
        db.get(TelegramUser, uid).is_platform_admin = True
    telemetry, _ = monitor()
    monkeypatch.setattr(app.state.telemetry, "snapshot", telemetry.snapshot)
    settings.credential_encryption_key = Fernet.generate_key().decode()
    secret = secrets.token_urlsafe(55)
    settings.papervane_workspace_tokens = json.dumps({space: secret})
    chat = Chat(app, settings)
    chat.say("/start")
    chat.press("platform", "platform.codes", "platform.code", "platform.code", "platform.issue")
    assert chat.last["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"].startswith("rdw_")
    chat.press("home", "ops", "home", "diagnostics", "diagnostics.key", "import_key", "import_key.confirm")
    assert "已加密保存" in chat.last["text"]
    chat.press("diagnostics.key", "import_key")
    with app.state.database.session_factory.begin() as db:
        credential = db.get(WorkspaceXCredential, space)
        assert secret not in credential.encrypted_token
        credential.encrypted_token = "changed"
    chat.press("import_key.confirm")
    assert "已变更" in chat.last["text"]
    assert secret not in repr(chat.calls) + caplog.text
    telemetry.close()


def test_alert_opens_scope_for_recipient_only(channel_scenario, app, settings):
    s = channel_scenario
    s.service.run_once()
    key = s.calls[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    chat = Chat(app, settings, 88001)
    chat.callback(key, 77)
    assert "权限" in chat.last["text"] and chat.view.space_id == s.workspace
    other = Chat(app, settings, 96001)
    other.say("/start")
    other.callback(key, 77)
    assert "不可用" in other.last["text"] and "权限丢失" not in other.last["text"]


@pytest.mark.parametrize("event", ["cancel", "restart", "revoke", "forged"])
def test_input_and_old_keyboard_do_not_write_after_change(event, app, settings):
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("/start")
    chat.press("sources", "sources.add")
    key, mid = chat.key("home"), chat.view.message_id
    if event == "cancel":
        chat.say("/cancel")
    if event == "restart":
        chat = Chat(app, settings)
    if event == "revoke":
        with app.state.database.session_factory.begin() as db:
            db.delete(db.scalar(select(WorkspaceMember)))
    if event == "forged":
        chat.callback("pv.sources.create", mid)
        chat.say("/cancel")
    chat.say("sample_3")
    chat.callback(key, mid)
    with app.state.database.session_factory() as db:
        assert db.scalar(select(XSource)) is None
        assert db.scalar(select(WebSession)) is None


def test_slow_lookup_does_not_block_polling_or_allow_a_second_submit(app, settings, monkeypatch):
    from threading import Event

    seed_workspace_owner(app)
    entered, release = Event(), Event()
    calls = []

    class Waiting:
        def lookup_user(self, username):
            calls.append(username)
            entered.set()
            assert release.wait(6)
            return XUser("302021", username, "离线模拟")

    monkeypatch.setattr("apps.api.app.api.resources.build_public_x_provider", lambda *a, **kw: Waiting())
    chat = Chat(app, settings)
    chat.bot.console.start()
    try:
        chat.say("/sources")
        chat.press("sources.add")
        chat.say("sample_2")
        key, mid = chat.key("sources.create"), chat.view.message_id
        chat.callback(key, mid)
        assert entered.wait(4)
        chat.callback(key, mid)
        assert "处理中" in chat.calls[-1][1]["text"] or "正在处理" in chat.calls[-1][1]["text"] or "仍在处理" in chat.calls[-1][1]["text"]
        chat.say("/start")
        assert "仍在处理" in chat.last["text"]
        chat.bot.process_update(private_message("/start", user_id=502, update_id=185))
        assert chat.last["chat_id"] == 502 and "开通码" in chat.last["text"]
    finally:
        release.set()
        chat.bot.console.close()
    assert calls == ["sample_2"] and "已添加" in chat.last["text"]
    assert not chat.bot.console.busy(501)


def test_other_workspace_persists_on_help_and_api_error(app, settings):
    owner, first = seed_workspace_owner(app)
    _, second = seed_workspace_owner(app, 502)
    with app.state.database.session_factory.begin() as db:
        db.add(WorkspaceMember(user_id=owner, workspace_id=second, role=WorkspaceRole.admin))
    chat = Chat(app, settings)
    chat.say("/start")
    assert first == chat.view.space_id
    chat.press("spaces")
    chat.callback(next(k for k, b in chat.view.choices.items() if b.data.get("target") == second),
                  chat.view.message_id)
    chat.press("help")
    chat.say("/start")
    assert second == chat.view.space_id
    app.state.settings.x_collector_provider = "x_api"
    chat.press("sources", "sources.add")
    chat.say("example")
    chat.press("sources.create")
    assert "采集与诊断" in chat.last["text"]
    chat.say("/start")
    assert second == chat.view.space_id


def test_misplaced_invitation_not_processed_as_search(app, settings, caplog):
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("/records")
    chat.press("records.search")
    value = secrets.token_urlsafe(32)
    chat.say(value)
    assert "误发" in chat.last["text"]
    assert value not in repr(chat.calls) + repr(chat.view) + caplog.text
    assert chat.view.prompt is None


def test_connect_menu_invalidates_previous_choice_and_challenge(app, settings):
    owner, personal = seed_workspace_owner(app)
    _, second = seed_workspace_owner(app, 502)
    with app.state.database.session_factory.begin() as db:
        db.add(WorkspaceMember(user_id=owner, workspace_id=second, role=WorkspaceRole.admin))
    chat = Chat(app, settings)
    chat.say("/connect")
    key, mid = chat.key("connect", 1), chat.view.message_id
    assert chat.last["protect_content"] and chat.view.choices[key].data["target"] == second
    chat.say("/start")
    chat.callback(key, mid)
    assert "失效" in chat.calls[-1][1]["text"]
    chat.callback("connect:" + second, mid)
    assert "失效" in chat.calls[-1][1]["text"]
    chat.press("connect")
    assert personal[:8] in chat.last["text"]
    request = chat.last["reply_markup"]["keyboard"][0][0]["request_chat"]["request_id"]
    chat.say("/connect")
    event = private_message("")
    event["message"]["chat_shared"] = {"request_id": request, "chat_id": chat.chat["id"]}
    chat.bot.process_update(event)
    assert "失效" in chat.last["text"] and not any(m == "getChat" for m, _ in chat.calls)
    with app.state.database.session_factory() as db:
        assert db.scalars(select(ChannelBindingRequest)).one().workspace_id == personal


@pytest.mark.parametrize("mode", ["inline", "inaccessible"])
def test_missing_callback_chat_context_never_runs_a_menu_action(mode, app, settings):
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("/start")
    callback = {"id": "query", "data": chat.key("connect"), "from": {"id": chat.uid}}
    if mode == "inline":
        callback["inline_message_id"] = "unavailable"
    else:
        callback["message"] = {"chat": {"id": chat.uid, "type": "private"},
                               "message_id": chat.view.message_id, "date": 0}
    chat.bot.process_update({"callback_query": callback})
    assert chat.calls[-1][0] == "answerCallbackQuery" and chat.calls[-1][1]["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ChannelBindingRequest)) is None


def test_configure_native_menu_in_private_chats_only(app, settings, monkeypatch):
    chat = Chat(app, settings)
    calls = {}
    monkeypatch.setattr(chat, "call", lambda method, **params: calls.update({method: params}))
    chat.bot.configure_menu()
    assert calls["setChatMenuButton"] == {"menu_button": {"type": "default"}}
    assert calls["deleteMyCommands"] == {"scope": {"type": "all_private_chats"}}
    assert "setMyCommands" not in calls

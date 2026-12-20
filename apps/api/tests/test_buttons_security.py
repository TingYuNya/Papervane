"""Offline regression tests through the private Bot update handler and ASGI API."""
import secrets
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api.app.db import (
    DataDeletionRequest,
    TelegramChannel,
    TelegramUser,
    WebSession,
    Workspace,
    WorkspaceMember,
    WorkspaceRole,
    WorkspaceXCredential,
)
from apps.api.app.db.models import utc_now
from apps.api.tests.test_bot_service import private_message, seed_workspace_owner
from apps.api.tests.test_private_console import Chat
from apps.bot.service import LEGACY
from apps.bot.telegram_api import TelegramApiError, TelegramPreflightTimeout
from apps.x_api import XUser


def test_bottom_keyboard_in_switched_space_and_retired_buttons(app, settings):
    owner, first = seed_workspace_owner(app)
    _, other = seed_workspace_owner(app, 502)
    with app.state.database.session_factory.begin() as db:
        db.add(WorkspaceMember(workspace_id=other, user_id=owner, role=WorkspaceRole.admin))
    chat = Chat(app, settings)
    chat.say("开始")
    keyboard = chat.calls[0][1]["reply_markup"]["keyboard"]
    labels = [button["text"] for row in keyboard for button in row]
    expected = {
        "🏠 主菜单": "自动转发", "X 账号": "X 账号 ·", "频道管理": "Telegram 频道 ·",
        "工作空间": "工作空间", "运行检查": "运行检查", "更多功能": "更多功能",
    }
    assert labels == list(expected)
    assert chat.view.space_id == first
    old, mid = chat.key("connect"), chat.view.message_id
    chat.press("spaces")
    target = next(k for k, b in chat.view.choices.items() if b.data.get("target") == other)
    chat.callback(target, chat.view.message_id)
    chat.callback(old, mid)
    assert "失效" in chat.calls[-1][1]["text"]
    for label in labels:
        chat.say(label)
        assert expected[label] in chat.last["text"]
        assert chat.view.space_id == other
        assert other[:8] in chat.last["text"]
    chat.say("🏠 主菜单")
    chat.press("records")
    assert "转发日志 ·" in chat.last["text"]
    chat.press("home", "rules")
    assert "转发规则 ·" in chat.last["text"]
    chat.press("home", "settings")
    assert "空间设置" in chat.last["text"]
    chat.press("home")
    chat.press("sources", "sources.add")
    chat.press("home")
    assert chat.view.prompt is None and chat.view.space_id == other


def test_missing_preset_and_cancelled_import_return_to_credential_status(app, settings):
    _, space = seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("开始")
    chat.press("diagnostics", "diagnostics.key", "import_key")
    assert "不要把密钥发到 Telegram" in chat.last["text"]
    chat.press("diagnostics.key")
    assert "未配置" in chat.last["text"]
    value = secrets.token_urlsafe(50)
    chat.bot.console.tokens[space] = value
    chat.press("import_key")
    key, mid = chat.key("import_key.confirm"), chat.view.message_id
    chat.press("diagnostics.key")
    assert "未配置" in chat.last["text"]
    chat.callback(key, mid)
    assert "失效" in chat.calls[-1][1]["text"] and value not in repr(chat.calls)
    with app.state.database.session_factory() as db:
        assert db.get(WorkspaceXCredential, space) is None


def test_old_command_routes_and_foreign_mentions(app, settings):
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    destinations = {
        "/start": "自动转发", "/panel": "自动转发", "/menu": "自动转发",
        "/cancel": "自动转发", "/channels": "Telegram 频道 ·", "/rules": "转发规则 ·",
        "/records": "转发日志 ·", "/sources": "X 账号 ·", "/privacy": "数字 ID",
        "/spaces": "选择后", "/join": "加入或开通空间", "/admin": "仅平台所有者",
        "/connect": "请选择要连接的频道", "/status": "工作空间状态", "/problems": "频道权限问题",
        "/id": "数字用户 ID", "/help": "三步上手", "/delete_my_data": "数字 ID",
    }
    assert set(destinations) == set(LEGACY)
    for command, expected in destinations.items():
        before = len(chat.calls)
        chat.say(command + "@other_bot")
        assert len(chat.calls) == before
        chat.say(command.upper() + "@SAMPLE_BOT")
        assert len(chat.calls) > before and expected in chat.last["text"]
    assert all(button.action != "privacy.erase" for button in chat.view.choices.values())
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WebSession)) is None
        assert db.scalar(select(DataDeletionRequest)) is None


def test_spaces_without_membership_offers_join_instead_of_empty_picker(app, settings):
    chat = Chat(app, settings)
    chat.say("/spaces")
    chat.press("join")
    assert "加入或开通空间" in chat.last["text"]


def test_space_picker_pages_preserve_disambiguating_suffix_and_recheck_target(app, settings):
    owner, first = seed_workspace_owner(app)
    with app.state.database.session_factory.begin() as db:
        for _ in range(7):
            space = Workspace(name="🌞" * 40)
            db.add(space)
            db.flush()
            grant = WorkspaceMember(workspace_id=space.id, user_id=owner, role=WorkspaceRole.admin)
            db.add(grant)
    chat = Chat(app, settings)
    chat.say("/start")
    chat.press("spaces", "spaces", "spaces", "spaces")
    keyboard = chat.last["reply_markup"]["inline_keyboard"]
    button = next(b for row in keyboard for b in row
                  if chat.view.choices[b["callback_data"]].data.get("target") == space.id)
    assert button["text"].endswith(space.id[:8])
    with app.state.database.session_factory.begin() as db:
        db.delete(db.get(WorkspaceMember, grant.id))
    chat.callback(button["callback_data"], chat.view.message_id)
    assert "不再是成员" in chat.last["text"]
    chat.say("查看状态")
    assert first[:8] in chat.last["text"]


def test_full_pool_leaves_the_unsubmitted_button_retryable_once(app, settings, monkeypatch):
    seed_workspace_owner(app)
    lookups = []

    class Lookup:
        def lookup_user(self, username):
            lookups.append(username)
            return XUser("432109", username, "模拟账号")

    monkeypatch.setattr("apps.api.app.api.resources.build_public_x_provider", lambda *a, **kw: Lookup())
    chat = Chat(app, settings)
    chat.say("/sources")
    chat.press("sources.add")
    chat.say("retry_me")
    key, mid = chat.key("sources.create"), chat.view.message_id
    console = chat.bot.console
    console.start()
    try:
        console._busy.update({601, 602, 603, 604})
        chat.callback(key, mid)
        assert "稍后再点" in chat.calls[-1][1]["text"] and not lookups
        console._busy.clear()
        chat.callback(key, mid)
    finally:
        console.close()
    assert lookups == ["retry_me"] and "已添加" in chat.last["text"]
    chat.callback(key, mid)
    assert "失效" in chat.calls[-1][1]["text"] and lookups == ["retry_me"]


def deletion_preview(app, settings):
    uid, wid = seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("开始")
    chat.press("privacy", "privacy.prepare")
    return chat, uid, wid, chat.key("privacy.erase"), chat.view.message_id


def assert_preserved(app, uid, wid):
    with app.state.database.session_factory() as db:
        assert db.get(TelegramUser, uid) is not None
        assert db.get(Workspace, wid) is not None
        assert db.scalar(select(WebSession)) is None


@pytest.mark.parametrize("error", [400, 429, None])
def test_rejected_or_timed_out_ack_cannot_commit_or_replay_delete(app, settings, monkeypatch, error):
    chat, uid, wid, key, mid = deletion_preview(app, settings)
    call = chat.call

    def failed_ack(method, **params):
        if method == "answerCallbackQuery":
            if error is None:
                raise TelegramPreflightTimeout()
            raise TelegramApiError(method, error, "offline")
        return call(method, **params)

    with monkeypatch.context() as patch:
        patch.setattr(chat, "call", failed_ack)
        if error == 400:
            chat.callback(key, mid)
            assert "失效" in chat.last["text"]
        else:
            with pytest.raises((TelegramApiError, TelegramPreflightTimeout)):
                chat.callback(key, mid)
    chat.callback(key, mid)
    assert "失效" in chat.calls[-1][1]["text"]
    assert_preserved(app, uid, wid)


def test_forwarded_command_does_not_switch_or_confirm(app, settings):
    chat, uid, wid, key, mid = deletion_preview(app, settings)
    update = private_message("/delete_my_data")
    update["message"]["forward_origin"] = {"type": "user"}
    chat.bot.process_update(update)
    assert "转发" in chat.last["text"]
    chat.say("取消")
    chat.callback(key, mid)
    assert_preserved(app, uid, wid)


@pytest.mark.parametrize("event", ["cancel", "menu", "status", "logs", "id", "old_confirm", "restart", "expired"])
def test_abandoned_delete_button_cannot_be_replayed(app, settings, event):
    chat, uid, wid, key, mid = deletion_preview(app, settings)
    if event == "cancel":
        cancel = next(k for k, button in chat.view.choices.items() if button.label == "取消删除")
        chat.callback(cancel, mid)
    elif event == "expired":
        chat.view.expires = 0
    elif event == "restart":
        chat = Chat(app, settings)
    else:
        chat.say({"menu": "🏠 主菜单", "status": "查看状态", "logs": "📋 转发日志",
                  "id": "/id", "old_confirm": "/delete_my_data old-confirmation"}[event])
    chat.callback(key, mid)
    assert_preserved(app, uid, wid)
    assert "失效" in chat.calls[-1][1]["text"]


@pytest.mark.parametrize("command", ["/delete_my_data", "/DELETE_MY_DATA", "/Delete_My_Data@SAMPLE_BOT"])
def test_retired_confirmation_cannot_delete_or_recreate_user(app, settings, command, caplog):
    chat, uid, wid, key, mid = deletion_preview(app, settings)
    token = chat.view.choices[key].data["token"]
    chat.say(f"{command} {token}")
    assert_preserved(app, uid, wid)
    assert token not in repr(chat.calls) + caplog.text
    chat.say("🏠 主菜单")
    chat.press("privacy", "privacy.prepare", "privacy.erase")
    assert "账户已删除" in chat.last["text"]
    chat.callback(key, mid)
    chat.say(f"{command} {token}")
    chat.say(command)
    with app.state.database.session_factory() as db:
        for model in (TelegramUser, Workspace, DataDeletionRequest, WebSession):
            assert db.scalar(select(model)) is None


@pytest.mark.parametrize("change, reason", [
    ("deadline", "失效"), ("scope", "范围已变化"), ("replacement", "失效"),
    ("shared", "所有权交接"), ("platform", "权限"),
])
def test_delete_requires_unchanged_authority_scope_and_fresh_preview(app, settings, change, reason):
    chat, uid, wid, key, mid = deletion_preview(app, settings)
    if change == "replacement":
        other = Chat(app, settings)
        other.say("开始")
        other.press("privacy", "privacy.prepare")
    else:
        with app.state.database.session_factory.begin() as db:
            if change == "deadline":
                db.scalar(select(DataDeletionRequest)).expires_at = utc_now() - timedelta(seconds=1)
            elif change == "scope":
                db.add(TelegramChannel(workspace_id=wid, telegram_chat_id=-501, title="新频道"))
            elif change == "shared":
                member = TelegramUser(telegram_id=502, first_name="新成员")
                db.add(member)
                db.flush()
                db.add(WorkspaceMember(user_id=member.id, workspace_id=wid, role=WorkspaceRole.viewer))
            else:
                db.get(TelegramUser, uid).is_platform_admin = True
    chat.callback(key, mid)
    assert reason in chat.last["text"]
    assert chat.last["protect_content"]
    if change in {"shared", "platform"}:
        chat.say("主菜单")
        chat.press("privacy", "privacy.prepare")
        assert "所有权交接" in chat.last["text"]
        assert all(button.action != "privacy.erase" for button in chat.view.choices.values())
    chat.callback(key, mid)
    assert_preserved(app, uid, wid)

"""Private-console binding buttons and native Telegram channel selection."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from apps.api.app.auth.session import normalized_utc
from apps.api.app.db import (
    AuditLog,
    ChannelBindingRequest,
    ChannelStatus,
    TelegramChannel,
    TelegramUser,
    Workspace,
    WorkspaceMember,
    WorkspaceRole,
)
from apps.api.app.db.models import utc_now
from apps.api.tests.test_bot_service import private_message, seed_workspace_owner
from apps.api.tests.test_private_console import Chat
from apps.bot.service import WORKSPACE_PAGE_SIZE
from apps.bot.telegram_api import TelegramApiError, TelegramPreflightTimeout


def _shared_update(user_id: int, request_id: int, *, update_id: int = 200,
                   channel_id: int = -10050001) -> dict:
    update = private_message("", user_id=user_id, update_id=update_id)
    update["message"].pop("text")
    update["message"]["chat_shared"] = {
        "request_id": request_id,
        "chat_id": channel_id,
        "title": "客户端频道名",
    }
    return update


def _persistent_menu_calls(chat: Chat, start: int = 0) -> list[dict]:
    return [
        params for method, params in chat.calls[start:]
        if method == "sendMessage" and params.get("reply_markup", {}).get("is_persistent")
    ]


def _request_id(chat: Chat) -> int:
    return chat.last["reply_markup"]["keyboard"][0][0]["request_chat"]["request_id"]


def test_binding_button_success_via_channels_restores_bottom_menu(app, settings):
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("/start")
    chat.press("channels", "connect")
    request_id = _request_id(chat)
    assert chat.last["reply_markup"]["keyboard"][-1] == [{"text": "返回首页"}]
    assert chat.last["reply_markup"]["one_time_keyboard"] is True

    chat.bot.process_update(_shared_update(chat.uid, request_id))

    assert "已连接" in chat.last["text"]
    assert chat.last["reply_markup"]["is_persistent"] is True
    with app.state.database.session_factory() as db:
        request = db.scalar(select(ChannelBindingRequest).where(ChannelBindingRequest.request_id == request_id))
        channel = db.scalar(select(TelegramChannel).where(TelegramChannel.telegram_chat_id == -10050001))
        assert request is not None and request.completed_at is not None
        assert channel is not None and channel.status == ChannelStatus.active
        assert channel.bot_can_post is True

    chat.calls.clear()
    chat.bot.process_update(_shared_update(chat.uid, request_id, update_id=201))
    assert [method for method, _ in chat.calls] == ["sendMessage"]
    assert "失效" in chat.last["text"]


@pytest.mark.parametrize("cancel_text", ["/cancel", "返回首页"])
def test_binding_cancel_expires_native_request_and_restores_bottom_menu(app, settings, cancel_text):
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("/start")
    chat.press("connect")
    request_id = _request_id(chat)
    before_cancel = len(chat.calls)

    chat.say(cancel_text)
    assert _persistent_menu_calls(chat, before_cancel)
    with app.state.database.session_factory() as db:
        request = db.scalar(select(ChannelBindingRequest).where(ChannelBindingRequest.request_id == request_id))
        assert request is not None and request.completed_at is None
        assert normalized_utc(request.expires_at) <= utc_now()

    chat.calls.clear()
    chat.bot.process_update(_shared_update(chat.uid, request_id))
    assert [method for method, _ in chat.calls] == ["sendMessage"]
    assert "已失效" in chat.last["text"]
    assert chat.last["reply_markup"]["is_persistent"] is True


@pytest.mark.parametrize("failure", ["invalid_request", "wrong_chat_type", "actor_permission", "bot_permission"])
def test_binding_failures_are_safe_and_restore_bottom_menu(app, settings, failure):
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("/start")
    chat.say("连接频道")
    request_id = _request_id(chat)

    if failure == "invalid_request":
        request_id = request_id + 1
    elif failure == "wrong_chat_type":
        chat.chat = {"id": -10050001, "type": "group", "title": "错误类型"}
    elif failure == "actor_permission":
        chat.actor_member = {"status": "administrator", "can_post_messages": False}
    elif failure == "bot_permission":
        chat.bot_member = {"status": "administrator", "can_post_messages": False}

    chat.calls.clear()
    chat.bot.process_update(_shared_update(chat.uid, request_id))

    # Invalid request IDs short-circuit immediately. Other failures verify the
    # native channel and member permissions before returning the same menu.
    assert chat.calls[-1][0] == "sendMessage"
    assert sum(method == "sendMessage" for method, _ in chat.calls) == 1
    assert chat.last["reply_markup"]["is_persistent"] is True
    expected = {
        "invalid_request": "已失效",
        "wrong_chat_type": "只能连接 Telegram 频道",
        "actor_permission": "发布消息权限",
        "bot_permission": "Bot 尚未获得频道管理员和发布消息权限",
    }[failure]
    assert expected in chat.last["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TelegramChannel)) is None

    if failure != "invalid_request":
        # Restoring permissions after a failed attempt must require a fresh choice.
        chat.chat["type"] = "channel"
        chat.actor_member = {"status": "creator"}
        chat.bot_member = {"status": "administrator", "can_post_messages": True}
        chat.calls.clear()
        chat.bot.process_update(_shared_update(chat.uid, request_id, update_id=201))
        assert [method for method, _ in chat.calls] == ["sendMessage"]
        assert "失效" in chat.last["text"]


def test_wrong_sender_cannot_consume_valid_native_request(app, settings):
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("/connect")
    request_id = _request_id(chat)
    chat.bot.process_update(_shared_update(502, request_id))
    assert "不属于" in chat.last["text"] and all(m != "getChat" for m, _ in chat.calls)
    chat.bot.process_update(_shared_update(chat.uid, request_id, update_id=201))
    assert "已连接" in chat.last["text"]


@pytest.mark.parametrize("error", [403, 429, None])
def test_failed_native_lookups_retire_the_request(app, settings, monkeypatch, error):
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("/connect")
    request_id = _request_id(chat)
    call = chat.call

    def failed_lookup(method, **params):
        if method == "getChat":
            if error is None:
                raise TelegramPreflightTimeout()
            raise TelegramApiError(method, error, "offline")
        return call(method, **params)

    with monkeypatch.context() as patch:
        patch.setattr(chat, "call", failed_lookup)
        if error == 429:
            with pytest.raises(TelegramApiError):
                chat.bot.process_update(_shared_update(chat.uid, request_id))
        else:
            chat.bot.process_update(_shared_update(chat.uid, request_id))
            assert "暂时无法验证" in chat.last["text"]
    chat.calls.clear()
    chat.bot.process_update(_shared_update(chat.uid, request_id, update_id=201))
    assert [method for method, _ in chat.calls] == ["sendMessage"]
    assert "失效" in chat.last["text"]


def test_binding_pagination_back_retires_old_choice_with_identical_long_names(app, settings):
    owner, personal = seed_workspace_owner(app)
    with app.state.database.session_factory.begin() as db:
        db.get(TelegramUser, owner).is_platform_admin = True
        name = "🌞" * 40
        db.get(Workspace, personal).name = name
        db.add_all(Workspace(name=name) for _ in range(WORKSPACE_PAGE_SIZE))
    chat = Chat(app, settings)
    chat.say("/connect")
    chat.press("connect.page")
    old, mid = chat.key("connect"), chat.view.message_id
    chat.press("connect.page")
    chat.callback(old, mid)
    assert "失效" in chat.calls[-1][1]["text"]
    chat.press("connect")
    button = chat.last["reply_markup"]["keyboard"][0][0]
    assert button["text"].endswith(personal[:8]) and len(button["text"].encode("utf-16-le")) <= 128
    assert chat.last["link_preview_options"]["is_disabled"] is True
    with app.state.database.session_factory() as db:
        assert db.scalars(select(ChannelBindingRequest)).one().workspace_id == personal


def test_restored_demo_identity_cannot_complete_formal_shared_space_request(app, settings):
    actor, _ = seed_workspace_owner(app)
    _, target = seed_workspace_owner(app, 502)
    with app.state.database.session_factory.begin() as db:
        db.add(WorkspaceMember(user_id=actor, workspace_id=target, role=WorkspaceRole.admin))
    chat = Chat(app, settings)
    chat.say("/start connect_" + target)
    request_id = _request_id(chat)
    with app.state.database.session_factory.begin() as db:
        db.add(AuditLog(actor_user_id=actor, action="auth.demo.login", target_type="web_session"))
    chat.bot.process_update(_shared_update(chat.uid, request_id))
    assert all(m != "getChat" for m, _ in chat.calls)
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TelegramChannel)) is None


def test_old_native_request_is_rejected_after_new_binding_button(app, settings, monkeypatch):
    seed_workspace_owner(app)
    ids = iter([9101, 9102])
    chat = Chat(app, settings)
    chat.bot.request_id_factory = lambda: next(ids)
    chat.say("连接频道")
    first_request = _request_id(chat)
    chat.say("连接频道")
    second_request = _request_id(chat)
    assert first_request == 9101 and second_request == 9102

    chat.calls.clear()
    chat.bot.process_update(_shared_update(chat.uid, first_request))
    assert [method for method, _ in chat.calls] == ["sendMessage"]
    assert "已失效" in chat.last["text"]

    chat.bot.process_update(_shared_update(chat.uid, second_request, update_id=201))
    assert "已连接" in chat.last["text"]
    with app.state.database.session_factory() as db:
        requests = db.scalars(select(ChannelBindingRequest).order_by(ChannelBindingRequest.request_id)).all()
        assert [request.request_id for request in requests] == [9101, 9102]
        assert normalized_utc(requests[0].expires_at) <= utc_now()
        assert requests[1].completed_at is not None


def test_old_space_choice_is_rejected_and_new_choice_binds_selected_workspace(app, settings):
    owner_id, first_space = seed_workspace_owner(app, 501)
    _, second_space = seed_workspace_owner(app, 502)
    with app.state.database.session_factory.begin() as db:
        db.add(WorkspaceMember(workspace_id=second_space, user_id=owner_id, role=WorkspaceRole.admin))

    chat = Chat(app, settings)
    chat.say("/start")
    chat.say("/connect")
    old_key, old_mid = chat.key("connect", 0), chat.view.message_id
    assert len([choice for choice in chat.view.choices.values() if choice.action == "connect"]) == 2

    chat.say("/start")
    chat.callback(old_key, old_mid)
    assert "失效" in chat.calls[-1][1]["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ChannelBindingRequest)) is None

    chat.say("/connect")
    second_key = next(
        key for key, choice in chat.view.choices.items()
        if choice.action == "connect" and choice.data.get("target") == second_space
    )
    chat.callback(second_key, chat.view.message_id)
    request_id = _request_id(chat)
    assert second_space[:8] in chat.last["text"]
    chat.bot.process_update(_shared_update(chat.uid, request_id, update_id=202))

    with app.state.database.session_factory() as db:
        channel = db.scalar(select(TelegramChannel).where(TelegramChannel.telegram_chat_id == -10050001))
        assert channel is not None and channel.workspace_id == second_space
    assert chat.last["reply_markup"]["is_persistent"] is True
    chat.say("待处理问题")
    assert second_space[:8] in chat.last["text"] and first_space[:8] not in chat.last["text"]

"""Offline Telegram replay for administrator-key creation, redemption and revocation."""
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.app.db import AuditLog, ForwardKey, TelegramUser, Workspace
from apps.api.app.db.models import utc_now
from apps.api.tests.test_bot_service import private_message, seed_workspace_owner
from apps.api.tests.test_buttons_log import callback, click, labels
from apps.api.tests.test_private_console import Chat
from apps.bot.telegram_api import TelegramApiError
from apps.forward_keys import create_key, redeem_key, revoke_key


@pytest.fixture
def admin(app, settings):
    uid, _ = seed_workspace_owner(app)
    with app.state.database.session_factory.begin() as db:
        db.get(TelegramUser, uid).is_platform_admin = True
    return Chat(app, settings)


def _manage(chat):
    chat.say("更多功能")
    click(chat, "平台管理", "私钥管理")


def _issue(chat, duration):
    _manage(chat)
    click(chat, duration)
    assert "管理所有用户" in chat.last["text"] and "继续发放" in chat.last["text"]
    confirm = callback(chat, "确认生成")
    chat.callback(*confirm)
    info = chat.last
    assert info["protect_content"] and "兑换截止" in info["text"]
    code = info["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"]
    assert code not in info["text"] and code not in repr(chat.view)
    chat.callback(*confirm)
    assert "失效" in chat.calls[-1][1]["text"]
    return code


def _settings(chat):
    chat.say("工作空间")
    click(chat, "空间设置", "管理员私钥")


@pytest.mark.parametrize("duration", ["1 天", "7 天", "30 天", "90 天", "永久"])
def test_issue_redeem_and_refresh_permissions(app, settings, admin, duration, caplog):
    user, _ = seed_workspace_owner(app, 502)
    guest = Chat(app, settings, 502)
    code = _issue(admin, duration)
    click(admin, "返回私钥管理")
    assert admin.calls[-1][0] == "editMessageText" and code not in repr(admin.last)
    guest.say("更多功能")
    assert "平台管理" not in labels(guest)
    _settings(guest)
    assert "5 分钟" in guest.last["text"] and "钱包私钥" in guest.last["text"]
    guest.say(code)
    assert guest.calls[-2][0] == "deleteMessage"
    assert "已获得平台管理员权限" in guest.last["text"] and "重新登录" in guest.last["text"]
    assert not guest.bot.console.has_view(guest.uid)
    guest.say("🏠 主菜单")
    _settings(guest)
    assert not guest.view.prompt and "平台管理员" in guest.last["text"]
    click(guest, "私钥管理")
    assert ("永久" in labels(guest)) == (duration == "永久")
    assert code not in repr(guest.calls) and code not in caplog.text
    with app.state.database.session_factory() as db:
        key = db.scalars(select(ForwardKey)).one()
        assert db.get(TelegramUser, user).is_platform_admin
        assert key.redeemed_by_user_id == user
        if duration == "永久":
            assert key.expires_at is None
        else:
            assert key.expires_at - key.redeemed_at == timedelta(days=int(duration.split()[0]))
        assert code not in repr(vars(key))
        assert all(code not in repr(vars(entry)) for entry in db.scalars(select(AuditLog)))


def test_without_workspace_redeems_and_admin_revokes_with_stale_check(app, settings, admin):
    code = _issue(admin, "永久")
    click(admin, "撤销这把私钥")
    guest = Chat(app, settings, 502)
    guest.say("工作空间")
    click(guest, "个人设置 · 管理员私钥", "返回工作空间")
    assert guest.view.prompt is None and "个人设置 · 管理员私钥" in labels(guest)
    click(guest, "个人设置 · 管理员私钥")
    guest.say(code)
    assert "永久有效" in guest.last["text"]
    click(admin, "确认撤销")
    assert "状态已变化" in admin.last["text"]
    _manage(guest)
    click(guest, "永久")
    _manage(admin)
    assert "用户 502" in admin.last["text"] and code not in repr(admin.last)
    admin.press("keys.revoke")
    assert "用户 502" in admin.last["text"] and "派生" in admin.last["text"]
    click(admin, "确认撤销", "返回私钥管理")
    assert "已撤销" in admin.last["text"]
    click(guest, "确认生成")
    assert "权限或工作空间已改变" in guest.last["text"]
    guest.say("更多功能")
    assert "平台管理" not in labels(guest)
    with app.state.database.session_factory() as db:
        assert db.scalars(select(ForwardKey)).one().revoked_at


def test_temporary_admin_expiry_disables_issuance(app, settings, admin):
    seed_workspace_owner(app, 502)
    guest = Chat(app, settings, 502)
    _settings(guest)
    guest.say(_issue(admin, "1 天"))
    _manage(guest)
    assert "永久" not in labels(guest)
    click(guest, "90 天")
    assert "不晚于" in guest.last["text"]
    with app.state.database.session_factory.begin() as db:
        db.scalars(select(ForwardKey)).one().expires_at = utc_now() - timedelta(seconds=1)
    click(guest, "确认生成")
    assert "权限或工作空间已改变" in guest.last["text"]
    _settings(guest)
    assert guest.view.prompt.action == "keys.redeem"


def test_issuer_sees_only_history_and_can_page_and_cancel(app, admin):
    _manage(admin)
    click(admin, "永久", "返回私钥管理")
    assert "暂无记录" in admin.last["text"]
    with app.state.database.session_factory() as db:
        keys = [create_key(db, admin.view.actor, 7, str(uuid4()))["code"] for _ in range(7)]
    _manage(admin)
    page = admin.last["text"]
    assert page.count("待兑换") == 6 and all(code not in repr(admin.last) for code in keys)
    click(admin, "下一页")
    assert admin.last["text"].count("待兑换") == 1 and "下一页" not in labels(admin)
    click(admin, "上一页")
    assert admin.last["text"] == page


def test_rejects_wrong_input_context_forward_and_replay(app, settings, admin):
    _, workspace = seed_workspace_owner(app, 502)
    guest = Chat(app, settings, 502)
    code = _issue(admin, "7 天")
    guest.say("工作空间")
    click(guest, "空间设置", "改名称")
    guest.say(code)
    assert guest.calls[-2][0] == "deleteMessage" and guest.view.prompt is None
    assert "已取消" in guest.last["text"]
    _settings(guest)
    message = private_message(code, user_id=502, update_id=guest.serial + 1)
    message["message"]["forward_origin"] = {"type": "user"}
    guest.bot.process_update(message)
    assert "勿使用转发" in guest.last["text"] and guest.calls[-2][0] == "deleteMessage"
    with app.state.database.session_factory() as db:
        assert db.get(Workspace, workspace).name != code
        assert not db.scalars(select(ForwardKey)).one().redeemed_at
    guest.say(code)
    assert "已获得" in guest.last["text"]
    seed_workspace_owner(app, 503)
    other = Chat(app, settings, 503)
    _settings(other)
    other.say(code)
    assert "已使用" in other.last["text"]
    assert code not in repr(guest.calls + other.calls)


def test_cleanup_failure_does_not_echo_sensitive_input(app, settings, admin, caplog, monkeypatch):
    seed_workspace_owner(app, 502)
    guest = Chat(app, settings, 502)
    _settings(guest)
    code = _issue(admin, "1 天")
    call = guest.call

    def fail_cleanup(method, **params):
        if method == "deleteMessage":
            raise TelegramApiError(method, 400, code)
        return call(method, **params)

    monkeypatch.setattr(guest, "call", fail_cleanup)
    guest.say(code)
    assert "已获得" in guest.last["text"] and "手动删除" in guest.last["text"]
    assert code not in caplog.text and code not in repr(guest.calls)


def test_misplaced_key_not_routed_to_command_or_invitation(app, settings, admin):
    code = _issue(admin, "7 天")
    guest = Chat(app, settings, 502)
    guest.say("/connect " + code)
    assert "已取消" in guest.last["text"] and guest.calls[-2][0] == "deleteMessage"
    guest.say("/join")
    guest.press("join.invitation", "join.ready")
    guest.say(code)
    assert "已取消" in guest.last["text"] and guest.calls[-2][0] == "deleteMessage"
    assert code not in repr(guest.calls) and code not in repr(guest.view)
    with app.state.database.session_factory() as db:
        assert not db.scalars(select(ForwardKey)).one().redeemed_at


def test_wrong_chat_and_untrusted_callbacks_cannot_issue(app, settings, admin):
    _manage(admin)
    click(admin, "永久")
    key, mid = callback(admin, "确认生成")
    admin.callback(key, mid, sender=502)
    admin.callback(key, mid, chat_type="group")
    guest = Chat(app, settings, 502)
    guest.say("工作空间")
    guest.callback(key, guest.view.message_id)
    assert "失效" in guest.calls[-1][1]["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ForwardKey)) is None


def test_targeted_key_survives_misdelivery_and_replay(app, settings, admin, caplog):
    _manage(admin)
    click(admin, "永久", "🔒 指定领取人")
    admin.say("502")
    assert "仅 Telegram 用户 502" in admin.last["text"]
    click(admin, "确认生成")
    code = admin.last["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"]
    for uid, success in [(503, False), (502, True), (504, False)]:
        seed_workspace_owner(app, uid)
        visitor = Chat(app, settings, uid)
        _settings(visitor)
        visitor.say(code)
        assert ("已获得平台管理员权限" in visitor.last["text"]) is success
        assert code not in repr(visitor.calls) + caplog.text
        with app.state.database.session_factory() as db:
            assert db.scalar(select(TelegramUser.is_platform_admin).where(TelegramUser.telegram_id == uid)) is success


@pytest.mark.parametrize("value", ["501", "0502", "０５０２", "1.0", "-502", "@test", str(2**52)])
def test_invalid_recipient_never_downgrades_to_bearer(app, admin, value):
    _manage(admin)
    click(admin, "1 天", "🔒 指定领取人")
    admin.say(value)
    assert "数字 ID" in admin.last["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ForwardKey)) is None


def test_renewal_retires_previously_confirmable_menu(app, settings, admin):
    guest_id, _ = seed_workspace_owner(app, 502)
    guest = Chat(app, settings, 502)
    _settings(guest)
    guest.say(_issue(admin, "7 天"))
    _manage(guest)
    click(guest, "1 天")
    with app.state.database.session_factory() as db:
        first = db.scalar(select(ForwardKey.id))
        owner = admin.view.actor
        revoke_key(db, owner, first)
        redeem_key(db, guest_id, create_key(db, owner, 7, str(uuid4()))["code"])
    click(guest, "确认生成")
    assert "权限或工作空间已改变" in guest.last["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ForwardKey).where(ForwardKey.created_by_user_id == guest_id)) is None


def test_untrusted_callback_envelopes_do_no_work(app, admin):
    _manage(admin)
    click(admin, "永久")
    key, mid = callback(admin, "确认生成")
    before = len(admin.calls)
    for overrides in ({"from": None}, {"forward_origin": {}}, {"message_id": float(mid)},
                      {"from": {"id": 502, "is_bot": False}},
                      {"from": {"id": 998, "is_bot": True}}, {"chat": {"id": 501.0, "type": "private"}}):
        assert not admin.bot.process_update({"callback_query": {
            "id": "offline", "from": {"id": 501, "is_bot": False}, "data": key,
            "message": {"message_id": mid, "from": {"id": admin.bot.bot_user_id, "is_bot": True},
                        "chat": {"id": 501, "type": "private"}, **overrides}}})
    assert len(admin.calls) == before
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ForwardKey)) is None


def test_one_admin_confirmation_is_single_use_during_a_burst(app, admin, caplog):
    _manage(admin)
    click(admin, "1 天")
    key, mid = callback(admin, "确认生成")
    admin.bot.flood.clock = lambda: 500.0
    admin.callback(key, mid)
    issued = admin.last["reply_markup"]["inline_keyboard"][0][0]["copy_text"]["text"]
    before = len(admin.calls)
    for _ in range(10_000):
        admin.callback(key, mid)
    # The first click consumed the approval. Only a bounded number of stale
    # notices and one challenge can follow. No real API or socket is used.
    assert len(admin.calls) - before <= 8
    assert "🛡" in admin.last["text"] and not admin.view.choices
    assert issued not in repr(admin.calls[before:]) + caplog.text
    with app.state.database.session_factory() as db:
        assert len(db.scalars(select(ForwardKey)).all()) == 1
        assert len(db.scalars(select(AuditLog).where(AuditLog.action == "platform.key.created")).all()) == 1


@pytest.mark.parametrize("field", ["via_bot", "sender_chat", "forward_date"])
def test_indirect_key_input_is_not_a_redemption(app, settings, admin, field):
    code = _issue(admin, "永久")
    guest = Chat(app, settings, 502)
    guest.say("工作空间")
    click(guest, "个人设置 · 管理员私钥")
    event = private_message(code, user_id=502, update_id=guest.serial + 1)
    event["message"][field] = {"id": 508} if field != "forward_date" else 1
    guest.bot.process_update(event)
    assert code not in repr(guest.calls)
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ForwardKey)).redeemed_at is None

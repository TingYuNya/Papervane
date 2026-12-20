"""Platform-management buttons through the private Telegram console."""
from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select

from apps.api.app.db import (
    Subscription,
    SubscriptionStatus,
    TelegramUser,
    Workspace,
    WorkspaceCreationCode,
    WorkspaceMember,
)
from apps.api.app.db.models import utc_now
from apps.api.tests.test_bot_service import seed_workspace_owner
from apps.api.tests.test_platform_policy import setup_rules
from apps.api.tests.test_post_pipeline import activate_pipeline
from apps.api.tests.test_private_console import Chat


def _make_platform_owner(app, settings, client, telegram_id=501):
    """Create a formal user with a real workspace and platform-owner flag."""
    user_id, workspace_id = seed_workspace_owner(app, telegram_id)
    with app.state.database.session_factory.begin() as db:
        db.get(TelegramUser, user_id).is_platform_admin = True
    chat = Chat(app, settings, telegram_id)
    chat.say("/start")
    return chat, user_id, workspace_id


def _add_target(app, telegram_id=502, username="target"):
    with app.state.database.session_factory.begin() as db:
        target = TelegramUser(telegram_id=telegram_id, first_name="目标用户", username=username)
        db.add(target)
        db.flush()
        return target.id


def _click(chat: Chat, action: str, index: int = 0):
    if action == "platform" and chat.last["text"].startswith("Papervane · 自动转发"):
        chat.say("更多功能")
    chat.callback(chat.key(action, index), chat.view.message_id)
    return chat.last["text"]


def _click_data(chat: Chat, action: str, **expected):
    key = next(
        key for key, choice in chat.view.choices.items()
        if choice.action == action and all(choice.data.get(name) == value for name, value in expected.items())
    )
    chat.callback(key, chat.view.message_id)
    return chat.last["text"]


def _click_label(chat: Chat, label: str):
    keys = [button["callback_data"] for row in chat.last["reply_markup"]["inline_keyboard"]
            for button in row if button["text"] == label]
    assert len(keys) == 1, label
    chat.callback(keys[0], chat.view.message_id)
    return chat.last["text"]


def test_platform_root_lists_every_management_button(app, settings):
    chat, _, _ = _make_platform_owner(app, settings, None)
    _click(chat, "platform")
    actions = {choice.action for choice in chat.view.choices.values()}
    assert {
        "platform.list",
        "platform.codes",
        "ops",
    } <= actions
    labels = {choice.label for choice in chat.view.choices.values()}
    assert {"账号授权", "空间开通码", "用户", "工作空间", "频道", "X 来源", "转发规则"} <= labels


def test_platform_access_search_provision_and_cancel(app, settings):
    target = _add_target(app)
    chat, _, _ = _make_platform_owner(app, settings, None)
    _click(chat, "platform")
    _click(chat, "platform.list")
    _click(chat, "platform.search")
    chat.say("@target")
    assert "目标用户" in chat.last["text"] and "502" in chat.last["text"]
    _click(chat, "platform.user")
    _click(chat, "platform.provision")
    assert "目标用户" in _click_label(chat, "返回用户")
    assert "账号授权" in _click_label(chat, "返回账号授权")
    _click_data(chat, "platform.user", uid=target)
    _click(chat, "platform.provision")
    chat.say("临时空间")
    assert "临时空间" in chat.last["text"]
    assert any(choice.label == "确认开通" for choice in chat.view.choices.values())
    # Returning home from the confirmation must leave the database untouched.
    _click(chat, "home")
    with app.state.database.session_factory() as db:
        assert db.scalar(select(Workspace).where(Workspace.personal_owner_user_id == target)) is None


def test_platform_access_provision_role_change_and_revoke(app, settings):
    target = _add_target(app)
    chat, _, _ = _make_platform_owner(app, settings, None)
    _click(chat, "platform")
    _click(chat, "platform.list")
    _click(chat, "platform.search")
    chat.say("target")
    _click(chat, "platform.user")
    _click(chat, "platform.provision")
    chat.say("可撤销空间")
    _click(chat, "platform.create")
    assert "可撤销空间" in chat.last["text"]
    _click(chat, "platform.roles")
    _click(chat, "platform.change")
    assert "失去所有权" in chat.last["text"]
    _click(chat, "platform.apply")
    _click(chat, "platform.roles")
    _click_data(chat, "platform.change", role="revoke")
    assert "确认撤回" in chat.last["text"]
    _click(chat, "platform.apply")
    assert "尚未加入" in chat.last["text"]
    assert "没有匹配的资源" in _click_label(chat, "查看拥有的空间")
    with app.state.database.session_factory() as db:
        assert db.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == target)) is None


def test_platform_codes_default_issue_idempotency_revoke_and_cancel(app, settings):
    chat, _, _ = _make_platform_owner(app, settings, None)
    _click(chat, "platform")
    _click(chat, "platform.codes")
    _click(chat, "platform.code")
    # The default button is a fully buttonized path and must lead to confirmation.
    _click(chat, "platform.code")
    assert "1 人" in chat.last["text"] and "7 天" in chat.last["text"]
    _click(chat, "home")
    _click(chat, "platform")
    _click(chat, "platform.codes")
    _click(chat, "platform.code")
    chat.say("2 5 临时名额")
    assert "2 人" in chat.last["text"] and "5 天" in chat.last["text"]
    # Cancelling the confirmation must not issue a code.
    _click(chat, "home")
    _click(chat, "platform")
    _click(chat, "platform.codes")
    assert "临时名额" not in chat.last["text"]
    _click(chat, "platform.code")
    chat.say("2 5 临时名额")
    _click(chat, "platform.issue")
    assert "rdw_" in chat.last["text"]
    with app.state.database.session_factory() as db:
        code_count = db.execute(select(Workspace).where(Workspace.name == "临时名额")).all()
        assert code_count == []
    # The code record is listed without disclosing the raw secret.
    _click(chat, "platform.codes")
    assert "临时名额" in chat.last["text"] and "rdw_" not in chat.last["text"]
    _click(chat, "platform.revoke")
    assert "确认撤销" in chat.last["text"]
    _click(chat, "home")
    _click(chat, "platform")
    _click(chat, "platform.codes")
    assert "临时名额" in chat.last["text"]


def test_codes_beyond_first_hundred_can_be_revoked_without_exposing_codes(app, settings):
    chat, owner, _ = _make_platform_owner(app, settings, None)
    now = utc_now()
    # Tied timestamps exercise the ID tiebreaker at every page boundary.
    with app.state.database.session_factory.begin() as db:
        db.add_all(WorkspaceCreationCode(
            id=f"item-{n:03}", label=f"名额-{n:03}", client_request_id=str(uuid4()),
            token_hash=uuid4().hex, max_uses=2, expires_in_days=7,
            created_by_user_id=owner, created_at=now, expires_at=now + timedelta(days=7),
        ) for n in range(101))
    chat.press("platform", "platform.codes")
    assert "名额-100" in chat.last["text"]
    _click_label(chat, "下一页")
    _click_label(chat, "上一页")
    with app.state.database.session_factory.begin() as db:
        db.add(WorkspaceCreationCode(
            id="item-101", label="名额-101", client_request_id=str(uuid4()), token_hash=uuid4().hex,
            max_uses=1, expires_in_days=7, created_by_user_id=owner, created_at=now + timedelta(seconds=1),
            expires_at=now + timedelta(days=7),
        ))
    seen = []
    for _ in range(18):
        assert "rdw_" not in chat.last["text"]
        seen.extend(b.data["cid"] for b in chat.view.choices.values() if b.action == "platform.revoke")
        if not any(b.label == "下一页" for b in chat.view.choices.values()):
            break
        _click_label(chat, "下一页")
    assert seen == [f"item-{n:03}" for n in reversed(range(101))]
    _click_data(chat, "platform.revoke", cid="item-000")
    assert "名额-000" in chat.last["text"] and "确认撤销" in chat.last["text"]
    chat.press("platform.disable", "platform.codes")
    assert "名额-000" in chat.last["text"] and "已撤销" in chat.last["text"]
    assert "名额-101" in _click_label(chat, "最新开通码")
    assert "平台管理" in _click_label(chat, "平台管理")
    with app.state.database.session_factory() as db:
        revoked = db.scalars(select(WorkspaceCreationCode.id).where(WorkspaceCreationCode.revoked_at.is_not(None)))
        assert list(revoked) == ["item-000"]


def test_platform_pause_rejects_replacement_rule_with_unchanged_count(client, app, settings):
    space, _, rules = setup_rules(client, app, settings)
    paths = [f"/api/v1/workspaces/{space}/subscriptions/{r['id']}" for r in rules]
    assert client.patch(paths[0], json={"status": "active"}).is_success
    chat = Chat(app, settings, 810001)
    chat.say("/start")
    chat.press("platform")
    _click_label(chat, "用户")
    _click_data(chat, "platform.list", kind="workspaces")
    _click_data(chat, "platform.pause", wid=space)
    assert "全部 1 条" in chat.last["text"]
    assert client.patch(paths[0], json={"status": "paused"}).is_success
    assert client.patch(paths[1], json={"status": "active"}).is_success
    chat.press("platform.stop")
    assert "变化" in chat.last["text"]
    assert client.get(paths[1]).json()["status"] == "active"


def test_platform_resources_drill_search_pagination_refresh_and_pause(client, app, settings):
    workspace_id, channel, source, rule = activate_pipeline(client, app, settings, telegram_id=501)
    with app.state.database.session_factory.begin() as db:
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 501))
        user.is_platform_admin = True
        # Six workspaces exercise the cursor button in the 5-item Telegram page.
        for i in range(6):
            db.add(Workspace(id=f"button-space-{i}", name=f"按钮空间 {i}"))
    chat = Chat(app, settings, 501)
    chat.say("/start")
    _click(chat, "platform")
    _click(chat, "platform.list", index=2)  # workspaces row
    assert any(choice.label == "下一页" for choice in chat.view.choices.values())
    _click_label(chat, "下一页")
    assert "按钮空间 5" in chat.last["text"]
    _click_label(chat, "刷新")
    assert "按钮空间 5" in chat.last["text"]
    assert "按钮空间 5" not in _click_label(chat, "回到首批")
    _click_label(chat, "搜索")
    chat.say("按钮空间")
    assert "搜索" in chat.last["text"] and "按钮空间" in chat.last["text"]
    _click_label(chat, "清除筛选")
    assert not any(choice.label == "清除筛选" for choice in chat.view.choices.values())

    # Drill into the real workspace and pause its active rule through the same API.
    _click_label(chat, "搜索")
    chat.say(workspace_id)
    _click_data(chat, "platform.pause", wid=workspace_id)
    assert "无法撤回" in chat.last["text"]
    _click(chat, "platform.stop")
    assert "启用规则 0" in _click_label(chat, "查看该空间")
    with app.state.database.session_factory() as db:
        assert db.get(Subscription, rule["id"]).status == SubscriptionStatus.paused
    for label, item in [("频道", channel), ("X 来源", source), ("转发规则", rule)]:
        _click_label(chat, "平台管理")
        assert item["id"] in _click_label(chat, label)
        _click_label(chat, "平台管理")
        _click_label(chat, "工作空间")
        _click_label(chat, "搜索")
        chat.say(workspace_id)
        content = _click_label(chat, f"1·{label}")
        assert "仅列出空间" in content and item["id"] in content


def test_platform_buttons_require_platform_owner_and_reject_old_callback(app, settings):
    owner, _, _ = _make_platform_owner(app, settings, None)
    owner.say("更多功能")
    old_key = owner.key("platform")
    old_message = owner.view.message_id
    member = Chat(app, settings, 503)
    member.say("/start")
    member.callback(old_key, old_message)
    assert any(
        method == "answerCallbackQuery"
        and ("失效" in params.get("text", "") or "权限" in params.get("text", ""))
        for method, params in member.calls
    )

    owner.press("platform")
    owner.view.expires = 0
    owner.callback(owner.key("platform.list") if owner.view.choices else old_key, owner.view.message_id)
    assert "失效" in owner.last["text"]

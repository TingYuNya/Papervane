"""Walk the visible keyboard, without action shortcuts or slash commands."""
from sqlalchemy import select

from apps.api.app.db import (
    Subscription, SubscriptionStatus, TelegramChannel, TelegramUser, Workspace,
    WorkspaceMember, WorkspaceRole, XSource, XSourceStatus,
)
from apps.api.tests.test_bot_service import seed_workspace_owner
from apps.api.tests.test_buttons_binding import _request_id, _shared_update
from apps.api.tests.test_buttons_log import callback, click, labels
from apps.api.tests.test_post_pipeline import activate_pipeline
from apps.api.tests.test_private_console import Chat
from apps.x_api import XUser


def test_guided_setup_recovers_bad_username_and_requires_explicit_confirmation(app, settings, monkeypatch):
    class Source:
        def lookup_user(self, username):
            return XUser("623450001", username, "模拟账号")

    monkeypatch.setattr("apps.api.app.api.resources.build_public_x_provider", lambda *a, **kw: Source())
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    chat.say("开始")
    assert labels(chat) == ["绑定频道", "转发规则", "转发日志"]
    assert "设为频道管理员" in chat.last["text"] and "重新绑定" not in chat.last["text"]
    click(chat, "绑定频道")
    chat.bot.process_update(_shared_update(chat.uid, _request_id(chat)))
    assert chat.last["reply_markup"]["is_persistent"]
    chat.say("🏠 主菜单")
    assert labels(chat) == ["添加 X 账号", "转发规则", "转发日志"]
    click(chat, "添加 X 账号")
    chat.say("https://x.com/sample_1/status/123")
    assert "帖子链接不能用" in chat.last["text"] and chat.view.prompt
    chat.say("@sample_1")
    click(chat, "确认添加")
    chat.say("🏠 主菜单")
    assert labels(chat) == ["＋ 新建转发", "转发规则", "转发日志"]
    click(chat, "＋ 新建转发", "@sample_1", "另选账号", "@sample_1")
    click(chat, next(name for name in labels(chat) if name.startswith("○ ")),
          "已选 1 个 · 设置转发内容", "核对并保存")
    assert "立即运行" in chat.last["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(Subscription)) is None
    click(chat, "确认创建并运行")
    chat.say("🏠 主菜单")
    assert "已启用 1 条" in chat.last["text"]
    click(chat, "＋ 新建转发")
    assert "已经配对" in chat.last["text"]
    assert labels(chat) == ["添加 X 账号", "绑定频道", "转发规则", "返回首页"]
    click(chat, "转发规则")
    assert "转发规则 · 1 条" in chat.last["text"]


def test_new_forward_rechecks_availability_and_home_shows_recovery(client, app, settings):
    _, channel, src, rule = activate_pipeline(client, app, settings, telegram_id=93111)
    chat = Chat(app, settings, 93111)
    chat.say("开始")
    with app.state.database.session_factory.begin() as db:
        db.get(Subscription, rule["id"]).status = SubscriptionStatus.paused
        db.get(XSource, src["id"]).status = XSourceStatus.disabled
    click(chat, "＋ 新建转发")
    assert "已经配对" not in chat.last["text"]
    click(chat, "检查 X 账号", "返回首页")
    assert "已暂停 1 条" in chat.last["text"] and labels(chat)[0] == "检查 X 账号"
    with app.state.database.session_factory.begin() as db:
        db.get(XSource, src["id"]).status = XSourceStatus.active
    chat.say("🏠 主菜单")
    with app.state.database.session_factory.begin() as db:
        db.get(TelegramChannel, channel["id"]).bot_can_post = False
    click(chat, "＋ 新建转发")
    assert "恢复发布权限" in chat.last["text"]
    click(chat, "返回首页")
    assert labels(chat)[0] == "绑定频道" and "重新绑定" in chat.last["text"]


def test_secondary_groups_keep_selected_space_and_block_revoked_action(app, settings):
    user, first = seed_workspace_owner(app)
    _, other = seed_workspace_owner(app, 502)
    with app.state.database.session_factory.begin() as db:
        db.get(Workspace, other).name = "观测站" * 14
        db.add(WorkspaceMember(workspace_id=other, user_id=user, role=WorkspaceRole.admin))
    chat = Chat(app, settings)
    chat.say("开始")
    chat.say("工作空间")
    assert labels(chat) == ["切换空间", "空间设置", "成员与邀请", "加入或开通空间", "返回首页"]
    click(chat, "切换空间")
    click(chat, next(name for name in labels(chat) if name.endswith(other[:8])))
    for item, expected in [("查看状态", "工作空间状态"), ("频道权限问题", "频道权限问题")]:
        chat.say("运行检查")
        assert labels(chat) == ["查看状态", "频道权限问题", "采集与诊断", "返回首页"]
        click(chat, item)
        assert expected in chat.last["text"]
        assert other[:8] in chat.last["text"] and first[:8] not in chat.last["text"]
    chat.say("更多功能")
    assert labels(chat) == ["预览与试发", "我的资料与隐私", "使用帮助", "返回首页"]
    click(chat, "使用帮助")
    assert "＋ 新建转发" in chat.last["text"] and "运行检查" in chat.last["text"]
    chat.say("🏠 主菜单")
    key = callback(chat, "绑定频道")
    with app.state.database.session_factory.begin() as db:
        db.scalar(select(WorkspaceMember).filter_by(workspace_id=other, user_id=user)).role = WorkspaceRole.viewer
    chat.callback(*key)
    assert "权限或工作空间已改变" in chat.last["text"]
    chat.say("🏠 主菜单")
    assert "只读" in chat.last["text"] and labels(chat) == ["转发规则", "转发日志"]
    chat.say("更多功能")
    assert labels(chat) == ["我的资料与隐私", "使用帮助", "返回首页"]


def test_old_keyboard_after_restart_refreshes_before_opening_requested_page(app, settings):
    seed_workspace_owner(app)
    for label, title in (("📋 转发日志", "转发日志 ·"), ("转发规则", "转发规则 ·"),
                         ("X 账号", "X 账号 ·"), ("频道管理", "Telegram 频道 ·")):
        chat = Chat(app, settings)
        chat.say(label)
        first = chat.calls[0][1]["reply_markup"]
        assert first.get("is_persistent")
        assert [b["text"] for b in first["keyboard"][1]] == ["工作空间", "运行检查", "更多功能"]
        assert title in chat.last["text"]
        chat.say("工作空间")
        assert "切换空间" in labels(chat)
        assert sum(p.get("reply_markup", {}).get("is_persistent", False) for _, p in chat.calls) == 1


def test_no_workspace_and_platform_tools_do_not_leak_manager_actions(app, settings):
    chat = Chat(app, settings)
    chat.say("开始")
    assert labels(chat) == ["加入或开通空间"]
    chat.say("运行检查")
    assert "还没有工作空间" in chat.last["text"] and labels(chat)[0] == "加入或开通空间"
    chat.say("更多功能")
    assert "平台管理" not in labels(chat)
    with app.state.database.session_factory.begin() as db:
        db.get(TelegramUser, chat.view.actor).is_platform_admin = True
    chat.say("🏠 主菜单")
    assert labels(chat) == ["开通空间"]
    chat.say("运行检查")
    assert labels(chat) == ["运行与告警", "返回首页"]
    chat.say("更多功能")
    assert labels(chat) == ["我的资料与隐私", "使用帮助", "平台管理", "返回首页"]
    click(chat, "平台管理")
    assert "平台管理" in chat.last["text"]

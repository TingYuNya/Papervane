"""Click the private source/channel menus through BotService and the local API."""
import pytest
from sqlalchemy import select

from apps.api.app.db import (
    ChannelAuthorization,
    ChannelStatus,
    DeliveryTask,
    DeliveryTaskStatus,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    TelegramUser,
    TestDelivery,
    WorkspaceMember,
    WorkspaceRole,
    WorkspaceXSource,
    XPost,
    XSource,
)
from apps.api.app.db.models import utc_now
from apps.api.tests.test_channel_management import channel_setup as _channel_setup
from apps.api.tests.test_private_console import Chat
from apps.api.tests.test_workspace_resources import create_channel, create_source, login
from apps.x_api import XUser

channel_setup = _channel_setup


@pytest.fixture
def chat(app, settings, channel_setup):
    bot = Chat(app, settings, 88001)
    bot.say("/start")
    assert bot.view.space_id == channel_setup.workspace
    return bot


def choices(chat, action):
    return [button for button in chat.view.choices.values() if button.action == action]


def click(chat, label):
    keys = [button["callback_data"] for row in chat.last["reply_markup"]["inline_keyboard"]
            for button in row if button["text"] == label]
    assert len(keys) == 1, label
    chat.callback(keys[0], chat.view.message_id)


def test_add_cancel_duplicate_verify_and_toggle(chat, channel_setup, monkeypatch):
    calls = []

    class Lookup:
        def lookup_user(self, username):
            calls.append(username)
            return XUser("345678", username, f"示例 {len(calls)}")

    monkeypatch.setattr("apps.api.app.api.resources.build_public_x_provider", lambda *a, **kw: Lookup())
    chat.press("sources", "sources.add")
    chat.say("https://x.com/demo_2/status/13")
    assert chat.view.prompt.action == "sources.enter" and not choices(chat, "sources.create")
    chat.say("https://x.com/Demo_2?ref=ignored")
    assert "ignored" not in repr(chat.view) and "@demo_2" in chat.last["text"]
    click(chat, "返回列表")
    assert not calls
    chat.press("sources.add")
    chat.say("@Demo_2")
    click(chat, "确认添加")
    assert calls == ["demo_2"] and "已添加" in chat.last["text"]
    chat.press("sources", "sources.add")
    chat.say("demo_2")
    assert "已在当前空间" in chat.last["text"] and not choices(chat, "sources.create")
    chat.press("sources.verify", "sources.view")
    assert calls == ["demo_2"]
    chat.press("sources.verify", "sources.verify")
    assert calls == ["demo_2"] * 2 and "示例 2" in chat.last["text"]
    with channel_setup.factory() as db:
        assert db.scalar(select(XSource).where(XSource.username == "demo_2")).display_name == "示例 2"
    chat.press("sources")
    click(chat, "@openai · 可用")
    chat.press("sources.toggle", "sources.view")
    with channel_setup.factory() as db:
        assert db.get(Subscription, channel_setup.rule).status == SubscriptionStatus.active
    for label, enabled in [("停用", False), ("启用", True)]:
        click(chat, label)
        click(chat, "确认" + label)
        assert bool(choices(chat, "rules.new")) == enabled
        with channel_setup.factory() as db:
            link = db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.x_source_id == channel_setup.source))
            assert link.status.value == ("enabled" if enabled else "disabled")
            assert db.get(Subscription, channel_setup.rule).status == SubscriptionStatus.paused


@pytest.mark.parametrize("root,ready,term", [
    ("sources", "可用", "@demo_"), ("channels", "可发布", "@relay_test"),
])
def test_lists_filters_search_clear_paging_and_back(chat, channel_setup, client, root, ready, term):
    for i in range(7):
        if root == "sources":
            create_source(client, channel_setup.workspace, f"demo_{i}")
        else:
            create_channel(client, channel_setup.workspace, -10012000 - i)
    chat.press(root)
    click(chat, ready)
    assert "1 / 8" in chat.last["text"]
    click(chat, "待处理")
    assert "7 / 8" in chat.last["text"]
    chat.press(root + ".search")
    click(chat, "返回列表")
    assert "7 / 8" in chat.last["text"]
    chat.press(root + ".search")
    chat.say(term)
    assert len(choices(chat, root + ".view")) == 6
    click(chat, "下一页")
    assert len(choices(chat, root + ".view")) == 1
    previous = choices(chat, root + ".view")
    for action, back in [(root + ".search", "返回列表"),
                         (root + ".view", "返回账号列表" if root == "sources" else "返回频道列表")]:
        chat.press(action)
        click(chat, back)
        assert choices(chat, root + ".view") == previous
    click(chat, "上一页")
    assert len(choices(chat, root + ".view")) == 6
    click(chat, "全部")
    assert "清除筛选" in str(chat.last)
    chat.press(root + ".search")
    chat.say("找不到的名字")
    assert not choices(chat, root + ".view") and "未找到匹配项" in chat.last["text"]
    click(chat, "清除筛选")
    assert "8 / 8" in chat.last["text"]
    chat.press(root + ".view")
    click(chat, "返回账号列表" if root == "sources" else "返回频道列表")
    assert "8 / 8" in chat.last["text"]


@pytest.mark.parametrize("root,action", [("sources", "sources.unfollow"), ("channels", "channels.disconnect")])
def test_confirm_removal_preserves_only_target_history_link(chat, channel_setup, client, root, action):
    s = channel_setup
    other = create_channel(client, s.workspace)
    source = create_source(client, s.workspace, "other")
    with s.factory.begin() as db:
        first = db.get(DeliveryTask, f"{0:036d}")
        first.status = DeliveryTaskStatus.queued
        post = XPost(x_source_id=source["id"], x_post_id="9911", author_x_user_id="991",
                     text="其他频道的消息", x_created_at=first.created_at)
        db.add(DeliveryTask(post=post, channel_id=other["id"], workspace_id=s.workspace))
    chat.press(root, root + ".view", action)
    assert "排队任务" in chat.last["text"]
    chat.press(root + ".view")
    with s.factory() as db:
        assert db.get(Subscription, s.rule).status == SubscriptionStatus.active
        assert db.get(DeliveryTask, f"{0:036d}").status == DeliveryTaskStatus.queued
    chat.press(action, action)
    assert "已暂停 1 条规则" in chat.last["text"] and "取消 1 条排队任务" in chat.last["text"]
    assert choices(chat, root)
    with s.factory() as db:
        assert db.get(Subscription, s.rule).status == SubscriptionStatus.paused
        assert db.get(DeliveryTask, f"{0:036d}").status == DeliveryTaskStatus.skipped
        assert db.scalar(select(DeliveryTask).where(DeliveryTask.channel_id == other["id"])).status == DeliveryTaskStatus.queued
        if root == "sources":
            assert not db.scalar(select(WorkspaceXSource).where(WorkspaceXSource.x_source_id == s.source))
        else:
            assert db.get(TelegramChannel, s.channel).status == ChannelStatus.disabled
    click(chat, "转发日志")
    assert "共 6 条" in chat.last["text"] and "其他频道的消息" not in chat.last["text"]
    if root == "channels":
        chat.say("频道管理")
        click(chat, "已解绑")
        assert "1 / 2" in chat.last["text"]
        chat.press("channels.view")
        assert not choices(chat, "trial") and not choices(chat, "channels.remove")
        click(chat, "重新绑定并验证")
        assert chat.last["reply_markup"]["keyboard"][0][0]["request_chat"]["chat_is_channel"]


def test_pending_channel_cleanup_cancel_and_confirm(chat, channel_setup, client):
    pending = create_channel(client, channel_setup.workspace)
    chat.press("channels")
    click(chat, "待处理")
    chat.press("channels.view", "channels.remove", "channels.view")
    with channel_setup.factory() as db:
        assert db.get(TelegramChannel, pending["id"])
    chat.press("channels.remove", "channels.remove", "channels")
    with channel_setup.factory() as db:
        assert db.get(TelegramChannel, pending["id"]) is None
    assert "待处理 · 0 / 1" in chat.last["text"]
    click(chat, "绑定频道")
    assert chat.last["reply_markup"]["keyboard"][0][0]["request_chat"]["chat_is_channel"]


def test_source_channel_links_and_recent_log_back(chat, channel_setup):
    s = channel_setup
    for root, field, value in [("sources", "source_id", s.source), ("channels", "channel_id", s.channel)]:
        chat.press(root, root + ".view", "rules")
        assert choices(chat, "rules.view")[0].data["rule_id"] == s.rule
        chat.press("home", root, root + ".view")
        click(chat, "转发日志")
        assert choices(chat, "records.detail")[0].data["back"][field] == value
        chat.press("home", root, root + ".view", "rules.new")
        if root == "channels":
            assert choices(chat, "rules.new")[0].data["channel_id"] == s.channel
        else:
            assert "@openai" in chat.last["text"] and "选择频道" in chat.last["text"]
        chat.press("home")
    chat.press("channels", "channels.view", "trial")
    assert choices(chat, "trial")[0].data["channel_id"] == s.channel
    for index in range(5):
        chat.press("home", "channels", "channels.view")
        key = chat.key("records", index + 1)
        chat.callback(key, chat.view.message_id)
        assert f"投递编号 {5 - index:036d}" in chat.last["text"]
        click(chat, "返回日志")
        assert choices(chat, "records.detail")[0].data["back"].get("channel_id") == s.channel


def test_source_actions_return_to_filtered_second_page(chat, channel_setup, client, monkeypatch):
    class Lookup:
        def lookup_user(self, username):
            return XUser("991123" if username == "new_item" else "991122", username, "模拟账号")

    monkeypatch.setattr("apps.api.app.api.resources.build_public_x_provider", lambda *a, **kw: Lookup())
    for i in range(9):
        create_source(client, channel_setup.workspace, f"sample_{i}")
    create_source(client, channel_setup.workspace, "unrelated")
    chat.press("sources")
    click(chat, "待处理")
    click(chat, "搜索")
    chat.say("@sample_")
    click(chat, "下一页")
    second_page = choices(chat, "sources.view")
    assert len(second_page) == 3
    for username, label in [("bad/name", "返回列表"), ("new_item", "返回列表"), ("sample_2", "返回账号列表")]:
        click(chat, "添加 X 账号")
        chat.say(username)
        click(chat, label)
        assert choices(chat, "sources.view") == second_page
    click(chat, "添加 X 账号")
    chat.say("new_item")
    click(chat, "确认添加")
    click(chat, "返回账号列表")
    assert choices(chat, "sources.view") == second_page
    for action in ("重新验证", "停用", "取消关注"):
        chat.press("sources.view")
        click(chat, action)
        click(chat, "返回账号")
        click(chat, "返回账号列表")
        assert choices(chat, "sources.view") == second_page
    for action in ("停用", "启用", "重新验证"):
        chat.press("sources.view")
        click(chat, action)
        click(chat, "确认" + action)
        click(chat, "返回账号列表")
        assert choices(chat, "sources.view") == (second_page[1:] if action == "重新验证" else second_page)
    chat.press("sources.view", "sources.unfollow", "sources.unfollow")
    click(chat, "返回列表")
    assert choices(chat, "sources.view") == second_page[2:]


def test_channel_edit_cancel_save_and_disconnect_return_to_filtered_page(chat, channel_setup, client):
    s = channel_setup
    with s.factory.begin() as db:
        for i in range(8):
            channel = TelegramChannel(workspace_id=s.workspace, telegram_chat_id=-10032000 - i,
                                      title=f"转发 {i}", status=ChannelStatus.active, bot_can_post=True)
            db.add(channel)
            db.flush()
            db.add(ChannelAuthorization(channel_id=channel.id, telegram_user_id=s.user_id, telegram_role="creator"))
    chat.press("channels")
    click(chat, "可发布")
    click(chat, "搜索")
    chat.say("转发")
    click(chat, "下一页")
    second_page = choices(chat, "channels.view")
    assert len(second_page) == 2
    path = f"/api/v1/workspaces/{s.workspace}/channels/{second_page[0].data['channel_id']}"
    for label in ("频道时区", "消息模板", "告警接收人", "解除绑定"):
        chat.press("channels.view")
        click(chat, label)
        click(chat, "返回频道")
        click(chat, "返回频道列表")
        assert choices(chat, "channels.view") == second_page
    for label, value, field, expected in [
        ("频道时区", "UTC", "timezone", "UTC"),
        ("频道时区", "上海", "timezone", "Asia/Shanghai"),
        ("频道时区", "Europe/London", "timezone", "Europe/London"),
        ("消息模板", "正文优先", "template_layout", "text_first"),
        ("消息模板", "自动排版", "template_layout", "auto"),
        ("消息模板", "跟随空间", "template_layout", None),
        ("告警接收人", "关闭频道告警", "alert_recipient_user_ids", []),
        ("告警接收人", "核对指定名单", "alert_recipient_user_ids", [s.user_id]),
        ("告警接收人", "通知全部", "alert_recipient_user_ids", None),
    ]:
        for save in (False, True):
            chat.press("channels.view")
            click(chat, label)
            if value == "核对指定名单":
                chat.press("channels.alerts", "channels.alerts")
                assert not any(b.label == value for b in choices(chat, "channels.audience"))
                chat.press("channels.alerts")
            if value == "Europe/London":
                chat.say(value)
            else:
                click(chat, value)
            if save:
                click(chat, "确认保存")
            click(chat, "返回频道")
            click(chat, "返回频道列表")
            assert choices(chat, "channels.view") == second_page
            assert (client.get(path).json()[field] == expected) == save
    chat.press("channels.view", "channels.disconnect", "channels.disconnect")
    click(chat, "返回列表")
    assert choices(chat, "channels.view") == second_page[1:]


def test_other_users_trial_blocks_stale_removal_without_disclosing_history(chat, channel_setup, client):
    s = channel_setup
    channel_id = create_channel(client, s.workspace)["id"]
    path = f"/api/v1/workspaces/{s.workspace}/channels/{channel_id}"
    with s.factory.begin() as db:
        db.get(TelegramChannel, channel_id).status = ChannelStatus.disabled
        db.add(ChannelAuthorization(channel_id=channel_id, telegram_user_id=s.user_id, telegram_role="creator"))
    chat.press("channels")
    click(chat, "已解绑")
    chat.press("channels.view", "channels.remove")
    with s.factory.begin() as db:
        other = TelegramUser(telegram_id=88003, first_name="其他管理员")
        db.add(other)
        db.flush()
        db.add(WorkspaceMember(workspace_id=s.workspace, user_id=other.id, role=WorkspaceRole.admin))
        db.add(TestDelivery(workspace_id=s.workspace, channel_id=channel_id, created_by_user_id=other.id,
                            snapshot={"text": "私有试发草稿"}, expires_at=utc_now()))
    click(chat, "确认移除频道记录")
    assert "资料或权限已变化" in chat.last["text"]
    chat.say("频道管理")
    click(chat, "已解绑")
    chat.press("channels.view")
    assert not choices(chat, "channels.remove") and "私有试发草稿" not in str(chat.last)
    details = client.get(path + "/details").json()
    assert details["can_manage"] and not details["can_remove"]
    assert "test_delivery_count" not in details and "私有试发草稿" not in str(details)
    result = client.delete(path)
    assert result.status_code == 409 and "测试发送" not in result.text
    with s.factory() as db:
        assert db.get(TelegramChannel, channel_id) and db.scalar(select(TestDelivery))


def test_recipient_paging_keeps_draft_separate_from_channel_search(chat, channel_setup, client):
    s = channel_setup
    with s.factory.begin() as db:
        for i in range(6):
            user = TelegramUser(telegram_id=88500 + i, first_name=f"管理员 {i}")
            db.add(user)
            db.flush()
            db.add(WorkspaceMember(workspace_id=s.workspace, user_id=user.id, role=WorkspaceRole.admin))
            db.add(ChannelAuthorization(channel_id=s.channel, telegram_user_id=user.id, telegram_role="administrator"))
    chat.press("channels")
    click(chat, "可发布")
    click(chat, "搜索")
    chat.say("测试频道")
    origin = choices(chat, "channels.view")
    chat.press("channels.view", "channels.alerts")
    first = choices(chat, "channels.alerts")[0]
    click(chat, first.label)
    click(chat, "下一页")
    last = choices(chat, "channels.alerts")[0]
    click(chat, last.label)
    click(chat, "上一页")
    assert choices(chat, "channels.alerts")[0].label.startswith("✓")
    click(chat, "核对指定名单")
    assert "指定 2 人" in chat.last["text"]
    click(chat, "确认保存")
    click(chat, "返回频道")
    click(chat, "返回频道列表")
    assert choices(chat, "channels.view") == origin
    assert client.get(s.path).json()["alert_recipient_user_ids"] == sorted([first.data["toggle"], last.data["toggle"]])


def test_viewer_cannot_remove_pending_channel_or_edit_resources(app, settings, channel_setup, client):
    s = channel_setup
    pending = create_channel(client, s.workspace)
    with s.factory.begin() as db:
        viewer = TelegramUser(telegram_id=88600, first_name="只读成员")
        db.add(viewer)
        db.flush()
        db.add(WorkspaceMember(workspace_id=s.workspace, user_id=viewer.id, role=WorkspaceRole.viewer))
    login(client, settings, 88600)
    path = f"/api/v1/workspaces/{s.workspace}/channels/{pending['id']}"
    assert client.get(path + "/details").json()["can_remove"] is False
    assert client.delete(path).status_code == 403
    chat = Chat(app, settings, 88600)
    chat.say("/start")
    chat.press("channels")
    assert not choices(chat, "connect")
    click(chat, "待处理")
    chat.press("channels.view")
    assert {b.action for b in chat.view.choices.values()} == {"rules", "records", "channels", "home"}
    chat.press("home", "sources")
    assert not choices(chat, "sources.add")
    chat.press("sources.view")
    assert {b.action for b in chat.view.choices.values()} == {"rules", "records", "sources", "home"}

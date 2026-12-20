"""Exercise every private rule-menu button through the BotService and local API."""

import httpx
from sqlalchemy import select

from apps.api.app.db import (
    ChannelStatus,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    WorkspaceMember,
    WorkspaceRole,
    XSource,
    XSourceStatus,
)
from apps.api.app.db import TestDelivery as Trial
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_private_console import Chat
from apps.api.tests.test_test_deliveries import add_media, setup_test
from apps.api.tests.test_workspace_resources import create_channel, create_source
from apps.bot.console_api import LocalAPI


def _activate_channel(app, channel_id):
    with app.state.database.session_factory() as db:
        channel = db.get(TelegramChannel, channel_id)
        channel.status = ChannelStatus.active
        channel.bot_can_post = True
        db.commit()


def _press(chat, action, *, label=None):
    keys = [b["callback_data"] for row in chat.last["reply_markup"]["inline_keyboard"] for b in row
            if (label is None or label in b["text"]) and chat.view.choices[b["callback_data"]].action == action]
    assert keys, (action, label, chat.last["text"][:300])
    chat.callback(keys[0], chat.view.message_id)


def _add_rule(client, app, workspace, source_id, index):
    channel = create_channel(client, workspace, -10088100 - index)
    with app.state.database.session_factory.begin() as db:
        current = db.get(TelegramChannel, channel["id"])
        current.title = f"规则频道 {index}"
        current.status = ChannelStatus.active
        current.bot_can_post = True
        owner = db.scalar(select(WorkspaceMember).where(
            WorkspaceMember.workspace_id == workspace, WorkspaceMember.role == WorkspaceRole.owner))
        db.add(Subscription(workspace_id=workspace, channel_id=current.id, x_source_id=source_id,
                            created_by_user_id=owner.user_id, status=SubscriptionStatus.active))
    return channel["id"]


def _filtered_page_two(client, app, settings):
    workspace, _, source, _ = seed_history(client, app, settings, count=1)
    for index in range(6):
        _add_rule(client, app, workspace, source["id"], index)
    chat = Chat(app, settings, 88001)
    chat.say("/rules")
    _press(chat, "rules.filter", label="按来源")
    _press(chat, "rules", label="@openai")
    _press(chat, "rules.search")
    chat.say("OPENAI")
    _press(chat, "rules", label="下一页")
    return chat


def _listed_ids(chat):
    assert "筛选 · @openai / 搜索「OPENAI」" in chat.last["text"]
    return [b.data["rule_id"] for b in chat.view.choices.values() if b.action == "rules.view"]


def test_cancel_filter_search_and_new_rule_keeps_list_context(client, app, settings):
    chat = _filtered_page_two(client, app, settings)
    page_two = _listed_ids(chat)
    assert len(page_two) == 1
    _press(chat, "rules.filter", label="按来源")
    _press(chat, "rules", label="返回")
    assert _listed_ids(chat) == page_two
    _press(chat, "rules.filter", label="按频道")
    for label in ("下一页", "上一页", "下一页"):
        _press(chat, "rules.filter", label=label)
    _press(chat, "rules", label="返回")
    assert _listed_ids(chat) == page_two
    _press(chat, "rules.search")
    chat.say("搜" * 41)
    assert "40" in chat.last["text"] and chat.view.prompt.action == "rules.search"
    _press(chat, "rules", label="返回列表")
    assert _listed_ids(chat) == page_two
    _press(chat, "rules.new")
    _press(chat, "rules.new", label="另选账号")
    _press(chat, "rules", label="返回规则")
    assert _listed_ids(chat) == page_two
    _press(chat, "rules.new")
    _press(chat, "rules", label="返回规则")
    assert _listed_ids(chat) == page_two
    _press(chat, "rules", label="上一页")
    assert len(_listed_ids(chat)) == 6
    _press(chat, "rules.search")
    chat.say("搜" * 41)
    chat.say("规则频道 0")
    assert "搜索「规则频道 0」" in chat.last["text"]
    assert len([b for b in chat.view.choices.values() if b.action == "rules.view"]) == 1


def test_batch_selection_and_list_have_independent_pages(client, app, settings):
    chat = _filtered_page_two(client, app, settings)
    page_two = _listed_ids(chat)
    assert len(page_two) == 1
    _press(chat, "rules.select", label="批量暂停")
    _press(chat, "rules.select", label="全选本页")
    assert "已选 1 条" in chat.last["text"]
    _press(chat, "rules.confirm", label="核对所选")
    _press(chat, "rules.select", label="重新选择")
    _press(chat, "rules.select", label="✓")
    assert "已选 0 条" in chat.last["text"]
    _press(chat, "rules.select", label="上一页")
    _press(chat, "rules.select", label="全选本页")
    assert "已选 6 条" in chat.last["text"]
    _press(chat, "rules.select", label="清空选择")
    assert "已选 0 条" in chat.last["text"]
    _press(chat, "rules", label="返回列表")
    assert _listed_ids(chat) == page_two

    _press(chat, "rules.select", label="批量暂停")
    _press(chat, "rules.select", label="上一页")
    _press(chat, "rules.select", label="○")
    chat.press("rules.confirm", "rules.apply")
    assert "已暂停" in chat.last["text"]
    _press(chat, "rules", label="查看规则列表")
    assert _listed_ids(chat) == page_two
    # Only one paused item is available. The shorter picker cannot change the origin.
    _press(chat, "rules.select", label="批量恢复")
    _press(chat, "rules.select", label="全选本页")
    chat.press("rules.confirm", "rules.apply")
    assert "已恢复" in chat.last["text"]
    _press(chat, "rules", label="查看规则列表")
    assert _listed_ids(chat) == page_two
    chat.press("rules.view")
    _press(chat, "rules.confirm", label="删除规则")
    _press(chat, "rules.view", label="返回规则")
    _press(chat, "rules", label="规则列表")
    assert _listed_ids(chat) == page_two


def test_busy_rule_confirmation_does_not_block_other_user(client, app, settings, monkeypatch):
    from threading import Event
    from apps.api.tests.test_bot_service import private_message

    seed_history(client, app, settings, count=1)
    chat = Chat(app, settings, 88001)
    chat.say("/rules")
    _press(chat, "rules.view")
    _press(chat, "rules.confirm", label="暂停规则")
    console = chat.bot.console
    entered, release = Event(), Event()
    run = console._run
    def delayed(message, choice, **kwargs):
        if choice.action == "rules.apply":
            entered.set()
            assert release.wait(8)
        return run(message, choice, **kwargs)
    monkeypatch.setattr(console, "_run", delayed)
    console.start()
    try:
        _press(chat, "rules.apply")
        assert entered.wait(4) and console.busy(88001)
        chat.bot.process_update(private_message("/start", user_id=502, update_id=185))
        assert chat.last["chat_id"] == 502
    finally:
        release.set()
        console.close()
    assert not console.busy(88001) and "已暂停" in chat.last["text"]


def test_rules_buttons_pause_resume_and_permissions(client, app, settings):
    workspace, _, _, _ = seed_history(client, app, settings, count=7)
    chat = Chat(app, settings, 88001)
    chat.say("/start")
    _press(chat, "rules")
    _press(chat, "rules.view")
    _press(chat, "rules.confirm", label="暂停规则")
    _press(chat, "rules.apply")
    assert "已暂停" in chat.last["text"]

    _press(chat, "rules", label="查看规则列表")
    _press(chat, "rules", label="运行中")
    assert "没有匹配的规则" in chat.last["text"]
    _press(chat, "rules", label="已暂停")
    assert "筛选 · 已暂停" in chat.last["text"]
    _press(chat, "rules", label="全部状态")
    assert "筛选 ·" not in chat.last["text"]
    _press(chat, "rules.view")
    _press(chat, "rules.confirm", label="恢复规则")
    _press(chat, "rules.apply")
    assert "已恢复" in chat.last["text"]

    # A viewer can inspect a rule but must not see write or preview controls.
    with app.state.database.session_factory.begin() as db:
        member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace))
        member.role = WorkspaceRole.viewer
    chat.say("/rules")
    _press(chat, "rules.view")
    assert not any(button.action in {"rules.confirm", "rules.edit"}
                   for button in chat.view.choices.values())


def test_rules_new_edit_preview_and_pagination_buttons(client, app, settings):
    workspace, _, _, existing_rule = seed_history(client, app, settings, count=7)
    extra = create_channel(client, workspace, -10088019)
    _activate_channel(app, extra["id"])
    chat = Chat(app, settings, 88001)
    chat.say("/start")
    _press(chat, "rules")
    _press(chat, "rules.new")
    _press(chat, "rules.new", label="@openai")
    _press(chat, "rules.channels", label=extra["id"][:8])
    _press(chat, "rules.editor")
    _press(chat, "rules.editor", label="全部帖子")
    _press(chat, "rules.samples")
    _press(chat, "rules.samples", label="更早的帖子")
    _press(chat, "rules.samples", label="回到最新")
    _press(chat, "rules.samples", label="更早的帖子")
    _press(chat, "rules.preview")
    assert "仅预览" in chat.last["text"]
    assert any(button.action == "trial" for button in chat.view.choices.values())

    # Return to the draft and verify that canceling a new rule makes no write.
    _press(chat, "rules.editor", label="继续编辑")
    _press(chat, "rules", label="放弃新建")
    assert len(chat.bot.console.views) == 1
    with app.state.database.session_factory() as db:
        rules = list(db.scalars(select(Subscription).where(Subscription.workspace_id == workspace)))
        assert [item.id for item in rules] == [existing_rule["id"]]

    # A separate draft exercises option toggles, review, and the save button.
    chat.say("/rules")
    _press(chat, "rules.new")
    _press(chat, "rules.new", label="@openai")
    _press(chat, "rules.channels", label=extra["id"][:8])
    _press(chat, "rules.editor")
    _press(chat, "rules.editor", label="○ 必须有照片")
    _press(chat, "rules.review")
    assert "必须有照片" in chat.last["text"]
    _press(chat, "rules.save", label="确认创建并运行")
    _press(chat, "rules", label="核对该账号的规则")
    assert "筛选 · @openai" in chat.last["text"]
    with app.state.database.session_factory() as db:
        rules = list(db.scalars(select(Subscription).where(Subscription.workspace_id == workspace)))
        assert len(rules) == 2 and any(item.channel_id == extra["id"] and item.require_image for item in rules)


def test_rules_button_filters_batch_delete_and_page_back(client, app, settings):
    workspace, _, source, _ = seed_history(client, app, settings, count=7)
    for index in range(6):
        _add_rule(client, app, workspace, source["id"], index)

    chat = Chat(app, settings, 88001)
    chat.say("/start")
    _press(chat, "rules")
    assert any(button.label == "转发日志" for button in chat.view.choices.values())

    # Editing from page two must return to the same page and preserve the list context.
    _press(chat, "rules", label="下一页")
    page_two_rule = next(button for button in chat.view.choices.values() if button.action == "rules.view")
    page_two_label = page_two_rule.label
    _press(chat, "rules.view")
    _press(chat, "rules.edit")
    _press(chat, "rules.view", label="放弃编辑")
    _press(chat, "rules", label="规则列表")
    page_two_rules = [button for button in chat.view.choices.values() if button.action == "rules.view"]
    assert [button.label for button in page_two_rules] == [page_two_label]

    # A bare @ is a valid search and means all rules.
    chat.say("/rules")
    _press(chat, "rules.search")
    chat.say("@")
    assert len([button for button in chat.view.choices.values() if button.action == "rules.view"]) == 6
    _press(chat, "rules", label="下一页")
    assert len([button for button in chat.view.choices.values() if button.action == "rules.view"]) == 1
    _press(chat, "rules", label="清除筛选")

    # Source and channel filters both retain the selected filter in the list.
    chat.say("/rules")
    _press(chat, "rules.filter", label="按来源")
    _press(chat, "rules", label="@openai")
    assert "筛选 · @openai" in chat.last["text"]
    _press(chat, "rules.filter", label="按来源")
    _press(chat, "rules", label="全部来源")
    assert "筛选 ·" not in chat.last["text"]
    _press(chat, "rules.filter", label="按频道")
    _press(chat, "rules", label="规则频道 0")
    assert "筛选 · 频道 规则频道 0" in chat.last["text"]
    _press(chat, "rules.filter", label="按频道")
    _press(chat, "rules", label="全部频道")
    assert "筛选 ·" not in chat.last["text"]

    # Select across two pages, confirm, and apply the batch pause.
    chat.say("/rules")
    _press(chat, "rules.select", label="批量暂停")
    _press(chat, "rules.select", label="全选本页")
    _press(chat, "rules.select", label="下一页")
    _press(chat, "rules.select", label="○")
    _press(chat, "rules.confirm", label="核对所选")
    _press(chat, "rules.apply", label="确认暂停")
    with app.state.database.session_factory() as db:
        assert all(item.status == SubscriptionStatus.paused
                   for item in db.scalars(select(Subscription).where(Subscription.workspace_id == workspace)))

    # Restore through the same multi-page selection flow.
    chat.say("/rules")
    _press(chat, "rules.select", label="批量恢复")
    _press(chat, "rules.select", label="全选本页")
    _press(chat, "rules.select", label="下一页")
    _press(chat, "rules.select", label="○")
    _press(chat, "rules.confirm", label="核对所选")
    _press(chat, "rules.apply", label="确认恢复")
    with app.state.database.session_factory() as db:
        assert all(item.status == SubscriptionStatus.active
                   for item in db.scalars(select(Subscription).where(Subscription.workspace_id == workspace)))

    # Delete the final rule and keep the operation in the button flow.
    chat.say("/rules")
    _press(chat, "rules", label="下一页")
    _press(chat, "rules.view")
    _press(chat, "rules.confirm", label="删除规则")
    _press(chat, "rules.apply", label="确认删除")
    _press(chat, "rules", label="查看规则列表")
    assert len([b for b in chat.view.choices.values() if b.action == "rules.view"]) == 6
    with app.state.database.session_factory() as db:
        assert len(list(db.scalars(select(Subscription).where(Subscription.workspace_id == workspace)))) == 6


def test_rules_sample_failure_keeps_draft_button(client, app, settings, monkeypatch):
    seed_history(client, app, settings, count=7)
    original_dispatch = LocalAPI._dispatch

    async def fail_history(self, request):
        if request.url.path.endswith("/deliveries/page"):
            return httpx.Response(503, request=request, json={"detail": "暂时不可用"})
        return await original_dispatch(self, request)

    monkeypatch.setattr(LocalAPI, "_dispatch", fail_history)
    chat = Chat(app, settings, 88001)
    chat.say("/start")
    _press(chat, "rules")
    _press(chat, "rules.view")
    _press(chat, "rules.edit")
    _press(chat, "rules.samples")
    assert "历史样本暂时不可用" in chat.last["text"]
    continue_button = next(button for button in chat.view.choices.values() if button.action == "rules.editor")
    assert continue_button.data["draft"]["original"]["id"]
    chat.callback(next(key for key, button in chat.view.choices.items() if button is continue_button),
                  chat.view.message_id)
    assert any(button.action == "rules.review" for button in chat.view.choices.values())


def test_preview_post_failure_keeps_multichannel_draft_and_sample_page(client, app, settings, monkeypatch):
    workspace, _, _, _ = seed_history(client, app, settings, count=7)
    channels = [create_channel(client, workspace, number)["id"] for number in (-10088017, -10088018)]
    for channel_id in channels:
        _activate_channel(app, channel_id)
    original_dispatch = LocalAPI._dispatch

    async def fail_preview(self, request):
        if request.url.path.endswith("/subscriptions/preview"):
            assert request.method == "POST"
            return httpx.Response(503, request=request, json={"detail": "暂时不可用"})
        return await original_dispatch(self, request)

    monkeypatch.setattr(LocalAPI, "_dispatch", fail_preview)
    chat = Chat(app, settings, 88001)
    chat.say("/rules")
    chat.press("rules.new", "rules.new")
    for channel_id in channels:
        _press(chat, "rules.channels", label=channel_id[:8])
    chat.press("rules.editor")
    _press(chat, "rules.editor", label="含照片")
    _press(chat, "rules.editor", label="○ 回复")
    chat.press("rules.samples")
    _press(chat, "rules.samples", label=channels[0][:8])
    _press(chat, "rules.samples", label="更换预览频道")
    _press(chat, "rules.samples", label=channels[1][:8])
    _press(chat, "rules.samples", label="更早的帖子")
    _press(chat, "rules.preview", label="唯一历史内容")
    assert "草稿仍保留" in chat.last["text"] and "未发送" in chat.last["text"]
    assert "未能确认操作结果" not in chat.last["text"]
    assert all(b.action != "trial" for b in chat.view.choices.values())
    _press(chat, "rules.samples", label="更换样本")
    assert channels[1][:8] in chat.last["text"]
    _press(chat, "rules.preview", label="唯一历史内容")
    _press(chat, "rules.editor", label="继续编辑")
    draft = chat.view.choices[chat.key("rules.review")].data["draft"]
    assert set(draft["channels"]) == set(channels)
    assert draft["options"]["require_image"] and draft["options"]["include_replies"]
    with app.state.database.session_factory() as db:
        assert len(db.scalars(select(Subscription)).all()) == 1
        assert db.scalar(select(Trial)) is None


def test_long_preview_trial_cancel_and_edit_options(client, app, settings):
    setup_test(client, app, settings)
    add_media(app, text="开头" + "🌙" * 1800 + "结尾", count=0)
    chat = Chat(app, settings, 88001)
    chat.say("/rules")
    chat.press("rules.view")
    _press(chat, "rules.edit", label="历史预览")
    _press(chat, "rules.preview", label="开头")
    assert "开头" in chat.last["text"] and "结尾" not in chat.last["text"]
    _press(chat, "rules.preview", label="下一页")
    assert "结尾" in chat.last["text"]
    _press(chat, "rules.preview", label="上一页")
    _press(chat, "trial", label="预览试发")
    assert "尚未发送" in chat.last["text"]
    chat.press("trial.confirm")
    _press(chat, "trial.view", label="取消")
    _press(chat, "rules.editor", label="继续编辑规则")
    _press(chat, "rules.editor", label="仅原帖")
    _press(chat, "rules.editor", label="✓ 原帖")
    assert "请至少选择一种帖子类型" in chat.last["text"]
    assert not any(b.action in {"rules.samples", "rules.review"} for b in chat.view.choices.values())
    for label in ("原帖与引用", "✓ 引用", "○ 回复", "○ 转帖", "○ 必须有视频", "✓ 发送时附带媒体"):
        _press(chat, "rules.editor", label=label)
    chat.press("rules.samples", "rules.preview")
    assert "将被过滤 · 没有视频" in chat.last["text"]
    assert all(b.action != "trial" for b in chat.view.choices.values())
    chat.press("rules.editor", "rules.review", "rules.editor", "rules.review")
    _press(chat, "rules.save", label="确认保存")
    assert "已保存" in chat.last["text"]
    _press(chat, "rules.view", label="查看规则")
    assert "原帖、回复、转帖" in chat.last["text"] and "只发文字和链接" in chat.last["text"]
    chat.press("rules.edit", "rules.review", "rules.save")
    assert "配置没有变化" in chat.last["text"]
    _press(chat, "rules", label="规则列表")
    assert not app.state.test_delivery_api.calls


def test_new_source_and_channel_pickers_paginate_without_losing_draft(client, app, settings):
    workspace, _, _, _ = seed_history(client, app, settings, count=1)
    for i in range(6):
        source = create_source(client, workspace, f"sample_{i}")
        with app.state.database.session_factory.begin() as db:
            current = db.get(XSource, source["id"])
            current.x_user_id = str(99000 + i)
            current.status = XSourceStatus.active
    for i in range(7):
        _activate_channel(app, create_channel(client, workspace, -10088200 - i)["id"])
    chat = Chat(app, settings, 88001)
    chat.say("/rules")
    chat.press("rules.new")
    for label in ("下一页", "上一页", "下一页"):
        _press(chat, "rules.new", label=label)
    _press(chat, "rules.new", label="@")
    _press(chat, "rules.channels", label="○")
    _press(chat, "rules.channels", label="下一页")
    _press(chat, "rules.channels", label="○")
    _press(chat, "rules.channels", label="上一页")
    _press(chat, "rules.channels", label="✓")
    _press(chat, "rules.editor", label="已选 1 个")
    _press(chat, "rules.editor", label="全部帖子")
    _press(chat, "rules.channels", label="重选频道")
    _press(chat, "rules.editor", label="已选 1 个")
    assert "原帖、引用、回复、转帖" in chat.last["text"]
    _press(chat, "rules", label="放弃新建")
    assert "转发规则 · 1 条" in chat.last["text"]


def test_resource_buttons_open_scoped_sources_channels_and_logs(client, app, settings):
    _, channel, source, _ = seed_history(client, app, settings, count=1)
    chat = Chat(app, settings, 88001)
    for action, field, value in (("sources", "source_id", source["id"]), ("channels", "channel_id", channel["id"])):
        for steps in ((), ("rules.new",) if action == "sources" else ("rules.new", "rules.new")):
            chat.say("/rules")
            chat.press(*steps, action)
            assert chat.view.choices[chat.key(action + ".view")].data[field] == value
        chat.say("/rules")
        chat.press("rules.view", action + ".view")
        assert chat.view.choices[chat.key("records")].data[field] == value
    for scoped in (False, True):
        chat.say("/rules")
        if scoped:
            chat.press("rules.view")
        _press(chat, "records", label="转发日志")
        back = chat.view.choices[chat.key("records.detail")].data["back"]
        assert back.get("source_id") == (source["id"] if scoped else None)
        assert back.get("channel_id") == (channel["id"] if scoped else None)

"""Exercise the actual private-chat log keyboard against the in-process API."""
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from apps.api.app.db import (
    AuditLog,
    DeliveryTask,
    TelegramChannel,
    WorkspaceMember,
    WorkspaceRole,
    WorkspaceXSource,
    XSource,
)
from apps.api.app.db import DeliveryTaskStatus as State
from apps.api.tests.test_bot_service import seed_workspace_owner
from apps.api.tests.test_deliveries_api import FakeEnqueuer
from apps.api.tests.test_forwarding_log import _seed_log
from apps.api.tests.test_post_pipeline import activate_pipeline
from apps.api.tests.test_private_console import Chat
from apps.api.tests.test_test_deliveries import FakeApi, setup_test


@pytest.fixture
def pipeline(client, app, settings):
    app.state.delivery_enqueuer = FakeEnqueuer()
    app.state.test_delivery_api = FakeApi()
    return activate_pipeline(client, app, settings, telegram_id=93111, username="log_demo")


@pytest.fixture
def chat(app, settings, pipeline):
    chat = Chat(app, settings, 93111)
    chat.say("/start")
    assert chat.view.space_id == pipeline[0]
    return chat


def labels(chat):
    return [button["text"] for row in chat.last["reply_markup"]["inline_keyboard"] for button in row]


def callback(chat, label):
    keys = [button["callback_data"] for row in chat.last["reply_markup"]["inline_keyboard"]
            for button in row if button["text"] == label]
    assert len(keys) == 1, (label, labels(chat))
    return keys[0], chat.view.message_id


def click(chat, *steps):
    for label in steps:
        chat.callback(*callback(chat, label))


def test_back_from_deep_log_visits_each_page_in_order(app, pipeline, chat):
    _seed_log(app, *pipeline, statuses=[State.sent] * 127)
    click(chat, "转发日志", "成功 127")
    pages = [chat.last["text"]]
    for _ in range(21):
        click(chat, "下一页")
        pages.append(chat.last["text"])
    assert len(set(pages)) == 22 and "下一页" not in labels(chat)
    for expected in reversed(pages[:-1]):
        click(chat, "上一页")
        assert chat.last["text"] == expected
    assert "上一页" not in labels(chat)


def test_all_status_tabs_open_the_matching_detail_and_refresh(app, pipeline, chat):
    states = {
        State.sent: "成功", State.failed: "失败", State.skipped: "跳过",
        State.uncertain: "待核对", State.queued: "排队中", State.processing: "处理中",
    }
    ids = _seed_log(app, *pipeline, statuses=list(states))
    click(chat, "转发日志")
    for task_id, label in zip(ids, states.values(), strict=True):
        click(chat, f"{label} 1")
        assert f"共 1 条 · 只看{label}" in chat.last["text"]
        assert f"✓ {label} 1" in labels(chat)
        click(chat, f"1 · {label} · @log_demo")
        assert f"转发详情 · {label}" in chat.last["text"] and task_id in chat.last["text"]
        click(chat, "返回日志", "全部状态")
        assert "共 6 条 · 全部状态" in chat.last["text"]

    with app.state.database.session_factory.begin() as db:
        db.get(DeliveryTask, ids[-1]).status = State.sent
    click(chat, "刷新")
    assert {"成功 2", "处理中 0"} <= set(labels(chat))
    click(chat, "处理中 0")
    assert "暂无匹配记录" in chat.last["text"]
    click(chat, "查看全部", "试发", "返回日志", "我的试发记录")
    assert "还没有试发记录" in chat.last["text"]
    assert not app.state.test_delivery_api.calls


def test_date_boundaries_and_new_filters_restart_from_newest(app, pipeline, chat, monkeypatch):
    # A fixed clock keeps both quick dates deterministic near midnight in Shanghai.
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 17, 16, 30, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr("apps.bot.records.datetime", Clock)
    _seed_log(app, *pipeline, statuses=[State.sent] * 8,
              start=datetime(2026, 12, 17, 16, 6, tzinfo=UTC))
    click(chat, "转发日志", "昨天")
    assert "2026-12-17" in chat.last["text"] and "共 1 条" in chat.last["text"]
    assert "日志样本 log 7" in chat.last["text"]
    click(chat, "今天")
    assert "2026-12-18" in chat.last["text"] and "共 7 条" in chat.last["text"]
    click(chat, "下一页", "全部日期")
    assert "共 8 条" in chat.last["text"] and "日志样本 log 0" in chat.last["text"]
    click(chat, "下一页", "成功 8")
    assert "只看成功" in chat.last["text"] and "上一页" not in labels(chat)
    click(chat, "下一页", "其他日期")
    chat.say("2026-02-29")
    assert "输入无效" in chat.last["text"] and chat.view.prompt
    chat.say("2026-12-18")
    assert "共 7 条 · 只看成功" in chat.last["text"] and "上一页" not in labels(chat)
    click(chat, "下一页", "搜索")
    chat.say("长" * 201)
    assert "输入无效" in chat.last["text"] and chat.view.prompt
    chat.say("日志样本 log 0")
    assert "共 1 条 · 只看成功" in chat.last["text"] and "上一页" not in labels(chat)
    assert "2026-12-18" in chat.last["text"] and "搜索 日志样本 log 0" in chat.last["text"]
    click(chat, "查看全部")
    assert "共 8 条 · 全部状态" in chat.last["text"] and "全部日期" in chat.last["text"]


@pytest.mark.parametrize("entry", ["搜索", "其他日期", "按频道", "按账号"])
def test_back_from_picker_or_prompt_keeps_original_log_page(app, pipeline, chat, entry):
    workspace = pipeline[0]
    # Put the real choices on the second picker page to distinguish its own
    # navigation from the cursor of the log underneath.
    if entry in {"按频道", "按账号"}:
        stamp = datetime(2000, 1, 1, tzinfo=UTC)
        with app.state.database.session_factory.begin() as db:
            for i in range(6):
                db.add(TelegramChannel(workspace_id=workspace, title=f"频道 {i}",
                                       telegram_chat_id=-10093120 - i, created_at=stamp))
                db.add(WorkspaceXSource(workspace_id=workspace, created_at=stamp,
                                        source=XSource(username=f"demo_{i}", display_name=f"账号 {i}")))
    _seed_log(app, *pipeline, statuses=[State.sent] * 7)
    click(chat, "转发日志", "成功 7", "下一页")
    original = chat.last["text"]
    assert "日志样本 log 6" in original and "日志样本 log 0" not in original
    click(chat, entry)
    if entry in {"搜索", "其他日期"}:
        click(chat, "返回")
    else:
        click(chat, "下一页", "上一页", "下一页", "返回日志")
    assert chat.last["text"] == original and "上一页" in labels(chat)
    if entry in {"搜索", "其他日期"}:
        click(chat, entry, "取消")
        assert chat.view.prompt is None and "转发日志" in labels(chat)
        return
    target = "@relay_test_channel · 测试频道" if entry == "按频道" else "@log_demo · OpenAI"
    click(chat, entry, "下一页", target)
    expected = "频道 测试频道" if entry == "按频道" else "账号 @log_demo"
    assert expected in chat.last["text"]
    assert "只看成功" in chat.last["text"] and "日志样本 log 0" in chat.last["text"]
    assert "上一页" not in labels(chat)


def test_empty_pickers_open_management(app, settings):
    seed_workspace_owner(app)
    chat = Chat(app, settings)
    for entry, manage, add in [("按频道", "管理频道", "绑定频道"), ("按账号", "管理来源", "添加 X 账号")]:
        chat.say("📋 转发日志")
        click(chat, entry)
        assert "暂无可选项" in chat.last["text"]
        click(chat, manage)
        assert add in labels(chat)


def test_long_post_parts_links_refresh_and_filtered_pagination(app, pipeline, chat):
    ids = _seed_log(app, *pipeline, statuses=[State.sent] * 13)
    body = "长" * 1999 + "👨‍👩‍👧‍👦" + "中" * 2000 + "\n结尾   留白"
    with app.state.database.session_factory.begin() as db:
        post = db.get(DeliveryTask, ids[6]).post
        post.text = body
        post.x_post_id = "12030"
    click(chat, "转发日志", "按频道", "@relay_test_channel · 测试频道", "按账号", "@log_demo · OpenAI",
          "成功 13", "下一页")
    second = chat.last["text"]
    assert "频道 测试频道" in second and "账号 @log_demo" in second
    click(chat, "下一页")
    assert "日志样本 log 12" in chat.last["text"] and "下一页" not in labels(chat)
    click(chat, "上一页")
    assert chat.last["text"] == second
    click(chat, "1 · 成功 · @log_demo")
    assert "https://x.com/log_demo/status/12030" in chat.last["text"]
    assert "https://t.me/relay_test_channel/1006" in chat.last["text"]
    parts = []
    for n in range(1, 4):
        if n > 1:
            click(chat, "下一段")
        assert f"正文 {n}/3" in chat.last["text"] and ids[6] in chat.last["text"]
        parts.append(chat.last["text"].split("「", 1)[1].removesuffix("」"))
    assert "".join(parts) == body and "下一段" not in labels(chat)
    click(chat, "上一段")
    assert "正文 2/3" in chat.last["text"] and "👨‍👩‍👧‍👦" in chat.last["text"]
    click(chat, "返回日志")
    assert chat.last["text"] == second
    click(chat, "回到最新")
    assert "只看成功" in chat.last["text"] and "日志样本 log 0" in chat.last["text"]
    click(chat, "1 · 成功 · @log_demo")
    with app.state.database.session_factory.begin() as db:
        db.get(DeliveryTask, ids[0]).post.text = "详情刷新后可见"
    click(chat, "刷新")
    assert "详情刷新后可见" in chat.last["text"]


def test_detail_trial_opens_preview_only(app, client, settings):
    setup_test(client, app, settings)
    chat = Chat(app, settings, 88001)
    chat.say("/records")
    click(chat, "1 · 成功 · @openai", "用这条帖子试发", "@relay_test_channel · 测试频道")
    assert "尚未发送" in chat.last["text"] and "唯一历史内容" in chat.last["text"]
    assert not app.state.test_delivery_api.calls


@pytest.mark.parametrize("state,role,confirm", [
    (State.uncertain, WorkspaceRole.admin, True),
    (State.uncertain, WorkspaceRole.owner, False),
    (State.failed, WorkspaceRole.operator, False),
])
def test_review_cancel_confirm_and_replay(app, pipeline, chat, state, role, confirm):
    task_id, = _seed_log(app, *pipeline, statuses=[state])
    with app.state.database.session_factory.begin() as db:
        db.scalar(select(WorkspaceMember)).role = role
    chat.say("📋 转发日志")
    label = "待核对" if state == State.uncertain else "失败"
    decision = "标记为已发送" if confirm else "核对后重试"
    submit = "确认已完整收到" if confirm else "确认完全未发送，重新排队"
    click(chat, f"{label} 1", f"1 · {label} · @log_demo")
    if state == State.uncertain:
        assert "只收到部分" in chat.last["text"] and "用这条帖子试发" not in labels(chat)
    click(chat, decision)
    warning = "不会再次发送" if confirm else "部分已发送也会造成重复"
    assert warning in chat.last["text"] and "@relay_test_channel" in chat.last["text"]
    previous = callback(chat, submit)
    click(chat, "取消")
    assert task_id in chat.last["text"]
    chat.callback(*previous)
    assert "失效" in chat.calls[-1][1]["text"]
    assert not app.state.delivery_enqueuer.task_ids
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        assert task.status == state and task.reviewed_at is None

    click(chat, decision)
    current = callback(chat, submit)
    chat.callback(*current)
    notice = "已标记为已发送" if confirm else "已提交重试"
    assert notice in chat.last["text"] and decision not in labels(chat)
    chat.callback(*current)
    assert "失效" in chat.calls[-1][1]["text"]
    assert app.state.delivery_enqueuer.task_ids == ([] if confirm else [task_id])
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        assert task.status == (State.sent if confirm else State.queued)
        assert task.reviewed_at and task.reviewed_by_user_id == chat.view.actor
        audit = db.scalars(select(AuditLog).where(AuditLog.target_id == task_id)).one()
        assert audit.action == ("delivery.confirm_sent" if confirm else "delivery.retry_requested")
    click(chat, "返回日志")
    assert f"共 0 条 · 只看{label}" in chat.last["text"]


@pytest.mark.parametrize("role", [WorkspaceRole.viewer, WorkspaceRole.operator])
def test_restricted_log_buttons(app, pipeline, chat, role):
    _seed_log(app, *pipeline, statuses=[State.failed, State.uncertain])
    with app.state.database.session_factory.begin() as db:
        db.scalar(select(WorkspaceMember)).role = role
    chat.say("/records")
    assert not {"试发", "我的试发记录"}.intersection(labels(chat))
    click(chat, "2 · 待核对 · @log_demo")
    assert not {"标记为已发送", "核对后重试", "用这条帖子试发"}.intersection(labels(chat))
    click(chat, "返回日志", "1 · 失败 · @log_demo")
    assert "用这条帖子试发" not in labels(chat)
    assert ("核对后重试" in labels(chat)) == (role == WorkspaceRole.operator)


@pytest.mark.parametrize("change", ["revoke", "version", "receipt"])
def test_recheck_before_retry_refuses_stale_confirmation(app, pipeline, chat, change):
    task_id, = _seed_log(app, *pipeline, statuses=[State.uncertain])
    click(chat, "转发日志", "1 · 待核对 · @log_demo", "核对后重试")
    with app.state.database.session_factory.begin() as db:
        task = db.get(DeliveryTask, task_id)
        if change == "revoke":
            db.scalar(select(WorkspaceMember)).role = WorkspaceRole.viewer
        elif change == "version":
            task.attempt_count += 1
        else:
            task.telegram_message_id = 42
    click(chat, "确认完全未发送，重新排队")
    assert "权限" in chat.last["text"] or "已变化" in chat.last["text"]
    assert not app.state.delivery_enqueuer.task_ids
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        assert task.status == State.uncertain and task.reviewed_at is None

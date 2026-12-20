"""Trial decisions, historical pages and collisions with the regular delivery queue."""
import pytest
from sqlalchemy import select

from apps.api.app.db import (
    DeliveryTask,
    DeliveryTaskStatus,
    TestDelivery,
    WorkspaceXSource,
)
from apps.api.tests.test_deliveries_api import FakeEnqueuer
from apps.api.tests.test_delivery_worker import FakeDeliveryApi, build_worker
from apps.api.tests.test_private_console import Chat
from apps.api.tests.test_test_deliveries import add_media, prepare, send, setup_test
from apps.bot.console_ui import Console, MenuError
from apps.bot.telegram_api import TelegramApiError
from apps.delivery_queue import DeliveryQueueMessage


def click(chat, label):
    keys = [k for k, choice in chat.view.choices.items() if choice.label == label]
    assert len(keys) == 1, label
    chat.callback(keys[0], chat.view.message_id)


@pytest.mark.parametrize("partial,absent", [(False, True), (False, False), (True, False)])
def test_trial_review_buttons_are_explicit_and_do_not_send(client, app, settings, partial, absent):
    setup_test(client, app, settings)
    if partial:
        add_media(app, text="文" * 5100, count=0)
    api = app.state.test_delivery_api
    api.errors = [None] * int(partial) + [TelegramApiError("sendMessage", 504, "ignored")]
    chat = Chat(app, settings, 88001)
    chat.say("🏠 主菜单")
    chat.press("trial", "trial", "trial", "trial.confirm", "trial.send")
    assert "待核对" in chat.last["text"] and "网关超时" in chat.last["text"]
    assert ("一条都没收到" in str(chat.last)) is not partial
    action = "一条都没收到" if absent else "已完整收到"
    click(chat, action)
    assert "不会再次发送" in chat.last["text"]
    old = chat.key("trial.apply"), chat.view.message_id
    click(chat, "取消")
    chat.callback(*old)
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TestDelivery.status)) == "uncertain"
    click(chat, action)
    key = chat.key("trial.apply"), chat.view.message_id
    chat.callback(*key)
    assert "人工核对" in chat.last["text"]
    chat.callback(*key)
    assert "失效" in chat.calls[-1][1]["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TestDelivery.status)) == ("failed" if absent else "sent")
    assert len(api.calls) == 1 + int(partial)


def test_trial_navigation_preserves_target_and_only_opens_previews(client, app, settings):
    setup_test(client, app, settings)
    add_media(app, text="长" * 5100, count=0)
    chat = Chat(app, settings, 88001)
    chat.say("🏠 主菜单")
    chat.press("trial")
    click(chat, "我的试发记录")
    assert "还没有试发记录" in chat.last["text"]
    click(chat, "新建试发")
    chat.press("trial")
    for label in ("搜索", "返回", "刷新", "更换频道"):
        click(chat, label)
    chat.press("trial")
    click(chat, "搜索")
    chat.say("长")
    click(chat, "清除搜索")
    assert "搜索 长" not in chat.last["text"]
    click(chat, "我的试发记录")
    assert "还没有试发记录" in chat.last["text"]
    click(chat, "新建试发")
    chat.press("trial", "trial")
    click(chat, "下一段")
    assert "正文 2/" in chat.last["text"]
    click(chat, "上一段")
    click(chat, "查询状态")
    assert "正文 1/" in chat.last["text"]
    assert not app.state.test_delivery_api.calls


def test_old_trial_history_is_accessible_but_never_offers_send(client, app, settings):
    path, channel_id = setup_test(client, app, settings)
    first, *_ = [prepare(client, path, channel_id).json()["id"] for _ in range(12)]
    chat = Chat(app, settings, 88001)
    chat.say("📋 转发日志")
    click(chat, "我的试发记录")
    for label in ("下一页", "上一页", "下一页"):
        click(chat, label)
    old = next(key for key, b in chat.view.choices.items() if b.data.get("trial_id") == first)
    chat.callback(old, chat.view.message_id)
    assert not any(b.action in {"trial.send", "trial.confirm"} for b in chat.view.choices.values())
    click(chat, "我的试发记录")
    assert "第 2 页" in chat.last["text"]
    click(chat, "刷新")
    assert "第 2 页" in chat.last["text"]
    click(chat, "新建试发")
    assert not app.state.test_delivery_api.calls


@pytest.mark.parametrize("shortcut", ["查询状态", "我的试发记录"])
def test_lost_trial_response_opens_read_only_recovery(client, app, settings, monkeypatch, shortcut):
    setup_test(client, app, settings)
    original = Console.ws

    def interrupted(self, method, path, *args, **kwargs):
        result = original(self, method, path, *args, **kwargs)
        if method == "POST" and path.endswith("/send"):
            raise MenuError("未收到接口响应。")
        return result

    monkeypatch.setattr(Console, "ws", interrupted)
    chat = Chat(app, settings, 88001)
    chat.say("🏠 主菜单")
    chat.press("trial", "trial", "trial", "trial.confirm", "trial.send")
    assert "勿重复发送" in chat.last["text"]
    click(chat, shortcut)
    if shortcut == "我的试发记录":
        chat.press("trial.view")
    assert "已发送" in chat.last["text"]
    assert not any(b.action in {"trial.confirm", "trial.send"} for b in chat.view.choices.values())
    assert len(app.state.test_delivery_api.calls) == 1


def test_uncertain_sample_opens_original_delivery_without_creating_trial(client, app, settings):
    setup_test(client, app, settings)
    with app.state.database.session_factory.begin() as db:
        task = db.scalar(select(DeliveryTask))
        task.status = DeliveryTaskStatus.uncertain
        task_id = task.id
    chat = Chat(app, settings, 88001)
    chat.say("🏠 主菜单")
    chat.press("trial", "trial")
    assert "暂不能向它试发此帖" in chat.last["text"]
    click(chat, "1 · 查看待核对记录")
    assert task_id in chat.last["text"]
    with app.state.database.session_factory() as db:
        assert db.scalar(select(TestDelivery)) is None
    assert not app.state.test_delivery_api.calls


@pytest.mark.parametrize("change", ["uncertain", "sent", "reply", "source", "body"])
def test_retry_rechecks_trial_source_and_enriched_content(client, app, settings, change):
    path, channel_id = setup_test(client, app, settings)
    app.state.delivery_enqueuer = FakeEnqueuer()
    with app.state.database.session_factory.begin() as db:
        task = db.scalar(select(DeliveryTask))
        task.status = DeliveryTaskStatus.failed
        task_id = task.id
    detail = path.rsplit("/", 1)[0] + "/deliveries/" + task_id
    before = client.get(detail).json()
    assert before["can_retry"]
    if change in {"sent", "uncertain"}:
        trial = prepare(client, path, channel_id).json()
        if change == "uncertain":
            app.state.test_delivery_api.errors = [TelegramApiError("sendMessage", 504, "ignored")]
        assert send(client, path, trial["id"]).json()["status"] == change
    else:
        with app.state.database.session_factory.begin() as db:
            task = db.get(DeliveryTask, task_id)
            if change == "reply":
                task.post.is_reply = True
                task.subscription.include_replies = False
            elif change == "body":
                task.post.text += " 后续补全"
            else:
                db.scalar(select(WorkspaceXSource)).status = "disabled"
    latest = client.get(detail).json()
    assert latest["can_retry"] is (change in {"body", "sent"})
    if change == "sent":
        assert "试发成功" in latest["error_message"]
    retry = {"action": "retry", "confirm_original_not_sent": True, "expected_review_version": before["review_version"]}
    assert client.post(detail + "/review", json=retry).status_code == 409
    assert not app.state.delivery_enqueuer.task_ids
    if not latest["can_retry"]:
        with app.state.database.session_factory.begin() as db:
            db.get(DeliveryTask, task_id).status = DeliveryTaskStatus.queued
        api = FakeDeliveryApi()
        worker, _ = build_worker(app, api)
        assert worker.process_message(DeliveryQueueMessage("1-0", task_id)) == DeliveryTaskStatus.skipped
        assert not api.calls

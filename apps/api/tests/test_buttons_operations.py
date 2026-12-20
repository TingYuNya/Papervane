"""Exercise platform-operation and diagnostic buttons through the private bot."""

import json
from datetime import UTC, datetime

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from apps.api.app.db import (
    AlertNotification,
    DeliveryTask,
    DeliveryTaskStatus,
    OperationalAlert,
    PlatformPolicy,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    TelegramUser,
)
from apps.api.tests.test_bot_service import seed_workspace_owner
from apps.api.tests.test_channel_alerts import channel_scenario as _channel_scenario
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_platform_policy import setup_rules
from apps.api.tests.test_private_console import Chat
from apps.api.tests.test_telemetry import monitor
from apps.api.tests.test_x_usage_service import setup as setup_usage
from apps.bot.console_api import LocalAPI

channel_scenario = _channel_scenario


@pytest.fixture
def telemetry_snapshot(app, monkeypatch):
    telemetry, _ = monitor()
    monkeypatch.setattr(app.state.telemetry, "snapshot", telemetry.snapshot)
    yield telemetry
    telemetry.close()


def _admin_chat(app, settings, telegram_id=501):
    user_id, workspace_id = seed_workspace_owner(app, telegram_id)
    with app.state.database.session_factory.begin() as db:
        db.get(TelegramUser, user_id).is_platform_admin = True
    chat = Chat(app, settings, telegram_id)
    chat.say("/start")
    return chat, workspace_id


def _button(chat, action, *, label=None):
    choices = [
        (key, button)
        for key, button in chat.view.choices.items()
        if button.action == action and (label is None or label in button.label)
    ]
    assert choices, (action, label, chat.last["text"][:300])
    return choices[0]


def _press(chat, action, *, label=None):
    key, _ = _button(chat, action, label=label)
    chat.callback(key, chat.view.message_id)


def _tap(chat, *labels):
    for label in labels:
        keys = [button["callback_data"] for row in chat.last["reply_markup"]["inline_keyboard"]
                for button in row if button["text"] == label]
        assert len(keys) == 1, label
        chat.callback(keys[0], chat.view.message_id)
    return chat.last["text"]


def test_operations_buttons_open_every_read_page(app, settings, telemetry_snapshot):
    chat, _ = _admin_chat(app, settings)
    chat.press("ops")
    assert "平台运行" in _tap(chat, "刷新概况", "空间与授权", "运行状态与平台策略")
    for label, title in [
        ("平台限额", "全平台限额"), ("紧急暂停", "紧急暂停"), ("运行与告警", "平台监控"),
        ("通知记录", "告警通知"), ("平台统计", "近 7 天"), ("投递异常", "平台投递异常"),
        ("凭据健康", "平台凭据"), ("X 官方用量", "X 官方用量与余额"), ("操作记录", "平台操作记录"),
    ]:
        assert title in _tap(chat, label)
        assert "平台运行" in _tap(chat, "返回平台运行")

    chat.say("/start")
    chat.press("diagnostics")
    assert "空间诊断" in _tap(chat, "刷新诊断", "X 凭据", "返回空间诊断")
    for label, title in [
        ("待核对", "只看待核对"), ("发送失败", "只看失败"), ("已跳过", "只看跳过"),
        ("频道", "Telegram 频道"), ("来源", "X 账号"), ("规则", "转发规则"),
    ]:
        chat.say("/start")
        chat.press("diagnostics")
        assert title in _tap(chat, label)


def test_space_and_platform_metrics_keep_scope_while_paging(app, settings, telemetry_snapshot):
    chat, _ = _admin_chat(app, settings)
    for root, label, back in [("ops", "平台统计", "返回平台运行"), ("diagnostics", "空间统计", "返回空间诊断")]:
        chat.say("/start")
        chat.press(root)
        assert "近 7 天" in _tap(chat, label)
        first = _tap(chat, "近 30 天")
        assert "近 30 天" in first and ("全平台" in first) == (root == "ops")
        # Each request contributes a new API latency sample. Check the actual
        # dates and scope, not whether the live performance figures stayed frozen.
        second = _tap(chat, "下一页")
        restored = _tap(chat, "上一页")
        dates = first.split("\n日期 · ")[1].splitlines()[1:]
        assert len(dates) == 7
        for page in (second, restored):
            assert page.splitlines()[:2] == first.splitlines()[:2]
        assert not {row[:10] for row in dates} & {row[:10] for row in second.split("\n日期 · ")[1].splitlines()[1:]}
        assert restored.split("\n日期 · ")[1] == first.split("\n日期 · ")[1]
        assert "近 7 天" in _tap(chat, "近 7 天")
        assert back[2:] in _tap(chat, back)


def test_same_channel_failures_have_distinct_buttons_opening_matching_details(client, app, settings):
    seed_history(client, app, settings, 2)
    with app.state.database.session_factory.begin() as db:
        db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 88001)).is_platform_admin = True
        for row in db.scalars(select(DeliveryTask)):
            row.status = DeliveryTaskStatus.failed
    chat = Chat(app, settings, 88001)
    errors = client.get("/api/v1/admin/overview").json()["recent_errors"]
    assert len(errors) == 2
    for number, item in enumerate(errors, 1):
        chat.say("/start")
        chat.press("ops", "ops.errors")
        label = f"{number} · 发送失败 · 测试频道"
        assert label in chat.last["text"]
        assert item["id"] in _tap(chat, label)


def test_channel_alert_shortcuts_and_refresh(channel_scenario, app, settings):
    scenario = channel_scenario
    scenario.service.run_once()
    key = scenario.calls[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    chat = Chat(app, settings, 88001)
    for label, title in [("频道记录", "转发日志"), ("频道管理", "Telegram 频道"),
                         ("检查来源", "X 账号"), ("检查规则", "转发规则")]:
        chat.callback(key, 77)
        assert "尚未解除" in _tap(chat, "刷新告警")
        assert title in _tap(chat, label)
        assert chat.view.space_id == scenario.workspace


def test_policy_buttons_validate_confirm_and_retire_old_confirmation(client, app, settings):
    setup_rules(client, app, settings)
    chat = Chat(app, settings, 810001)
    chat.say("/start")
    chat.press("ops", "ops.policy")
    _press(chat, "ops.policy.edit", label="启用规则")
    assert chat.view.prompt is not None and chat.view.prompt.action == "ops.policy.enter"

    chat.say("-1")
    assert "限额需填" in chat.last["text"]
    # Invalid text retires the prompt and returns to the persistent navigation menu.
    chat.say("/start")
    chat.press("ops", "ops.policy")
    _press(chat, "ops.policy.edit", label="启用规则")
    chat.say("12")
    confirm_key, _ = _button(chat, "ops.policy.save")
    confirm_message = chat.view.message_id
    assert "不限 → 12" in chat.last["text"]
    chat.callback(confirm_key, confirm_message)
    assert "已将全平台启用规则总上限设为 12" in chat.last["text"]
    with app.state.database.session_factory() as db:
        assert db.get(PlatformPolicy, 1).active_subscription_limit == 12

    chat.callback(confirm_key, confirm_message)
    assert "失效" in chat.calls[-1][1].get("text", "")

    _tap(chat, "返回平台限额", "改每日 X 请求上限")
    chat.say("35")
    assert "不限 → 35" in chat.last["text"]
    assert "设为 35" in _tap(chat, "确认修改")
    assert "启用规则 0 / 12" in _tap(chat, "返回平台限额")
    _tap(chat, "改每日 X 请求上限")
    chat.say("0")
    assert "取消这项限制" in chat.last["text"]
    assert "设为 不限" in _tap(chat, "确认修改")


def test_pause_buttons_search_confirm_and_audit_label(client, app, settings):
    workspace_id, _, _ = setup_rules(client, app, settings)
    with app.state.database.session_factory.begin() as db:
        for rule in db.scalars(select(Subscription).where(Subscription.workspace_id == workspace_id)):
            rule.status = SubscriptionStatus.active

    chat = Chat(app, settings, 810001)
    chat.say("/start")
    chat.press("ops", "ops.targets")
    _press(chat, "ops.pause", label="测试频道")
    assert "当前共 2 条" in chat.last["text"]
    _press(chat, "ops.pause.save")
    assert "测试频道" in chat.last["text"] and "暂停 2 条规则" in chat.last["text"]
    with app.state.database.session_factory() as db:
        assert all(rule.status == SubscriptionStatus.paused for rule in
                   db.scalars(select(Subscription).where(Subscription.workspace_id == workspace_id)))

    chat.say("/start")
    chat.press("ops", "ops.audit")
    assert "紧急暂停 2 条规则" in chat.last["text"]

    chat.say("/start")
    chat.press("ops", "ops.targets", "ops.search")
    chat.say("测试频道")
    assert "没有启用规则" in chat.last["text"] or "暂停" in chat.last["text"]


def test_find_pause_target_by_id_beyond_hundred_identical_channel_names(client, app, settings):
    space, channel, rules = setup_rules(client, app, settings)
    with app.state.database.session_factory.begin() as db:
        db.get(Subscription, rules[0]["id"]).status = SubscriptionStatus.active
        db.add_all(TelegramChannel(id=f"-{i:03}", workspace_id=space, telegram_chat_id=-200000 - i,
                                   title=channel["title"]) for i in range(100))
    chat = Chat(app, settings, 810001)
    chat.say("/start")
    chat.press("ops", "ops.targets")
    assert "100 个" in _tap(chat, "全部目标")
    _tap(chat, "下一页", "上一页")
    assert "100 个" in chat.last["text"]
    chat.press("ops.search")
    _tap(chat, "返回")
    chat.press("ops.search")
    chat.say(channel["id"])
    chat.press("ops.pause")
    assert "测试频道" in chat.last["text"]
    _tap(chat, "返回目标列表")
    chat.press("ops.pause", "ops.pause.save")
    assert "已暂停 1 条" in chat.last["text"]
    with app.state.database.session_factory() as db:
        assert db.get(Subscription, rules[0]["id"]).status == SubscriptionStatus.paused


@pytest.mark.parametrize("kind", ["channel", "workspace"])
def test_pause_rechecks_edited_rule_after_bot_preflight(client, app, settings, monkeypatch, kind):
    space, _, rules = setup_rules(client, app, settings)
    rule_id = rules[0]["id"]
    path = f"/api/v1/workspaces/{space}/subscriptions/{rule_id}"
    assert client.patch(path, json={"status": "active"}).is_success
    chat = Chat(app, settings, 810001)
    chat.say("/start")
    chat.press("ops", "ops.targets")
    key = next(key for key, b in chat.view.choices.items() if b.action == "ops.pause" and b.data["kind"] == kind)
    chat.callback(key, chat.view.message_id)
    assert "当前共 1 条" in chat.last["text"]

    dispatch = LocalAPI._dispatch

    async def edit_just_before_post(api, request):
        if request.url.path == "/api/v1/admin/pause-subscriptions" and request.method == "POST":
            with app.state.database.session_factory.begin() as db:
                db.get(Subscription, rule_id).include_replies = True
        return await dispatch(api, request)

    monkeypatch.setattr(LocalAPI, "_dispatch", edit_just_before_post)
    chat.press("ops.pause.save")
    assert "变化" in chat.last["text"]
    rule = client.get(path).json()
    assert rule["include_replies"] and rule["status"] == "active"


def test_pause_preview_is_admin_only_and_legacy_count_check_still_applies(client, app, settings):
    space, channel, rules = setup_rules(client, app, settings)
    path = f"/api/v1/admin/control-targets/channel/{channel['id']}"
    preview = client.get(path)
    assert preview.status_code == 200 and preview.headers["cache-control"] == "no-store"
    assert preview.json()["active_subscriptions"] == 0
    rule_path = f"/api/v1/workspaces/{space}/subscriptions/{rules[0]['id']}"
    assert client.patch(rule_path, json={"status": "active"}).is_success
    payload = {"target_type": "channel", "target_id": channel["id"], "confirmed": True,
               "expected_active_subscriptions": 0}
    assert client.post("/api/v1/admin/pause-subscriptions", json=payload).status_code == 409
    assert client.get(rule_path).json()["status"] == "active"
    with app.state.database.session_factory.begin() as db:
        db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 810001)).is_platform_admin = False
    assert client.get(path).status_code == 403
    assert client.post("/api/v1/admin/pause-subscriptions", json=payload).status_code == 403


def test_usage_confirmation_does_not_refresh_until_pressed(client, app, settings, telemetry_snapshot):
    _, usage_api = setup_usage(client, app, settings)
    chat = Chat(app, settings, 18901)
    chat.say("/start")
    chat.press("ops", "ops.usage")
    _press(chat, "ops.usage.ask")
    _tap(chat, "只看缓存", "重读缓存", "向 X 查询用量")
    assert not usage_api.calls
    assert "确认查询" in chat.last["text"]
    _press(chat, "ops.usage.refresh")
    assert sorted(usage_api.calls) == ["credits", "tweets"]


def test_alert_instance_notification_and_health_buttons_show_abnormal_states(
    app, settings, telemetry_snapshot, monkeypatch
):
    chat, workspace_id = _admin_chat(app, settings)
    stamp = datetime(2026, 10, 16, 12, tzinfo=UTC).isoformat()
    evaluation = {
        "status": "partial",
        "checks": {
            "stream": "alert", "worker": "alert", "queue": "alert",
            "channel_failures": "ok", "source_invalid": "unknown",
            "channel_permission_lost": "ok", "x_credentials": "ok",
            "telegram_credentials": "ok",
        },
        "items": [
            {"code": "worker_unresponsive", "since": stamp, "instance_id": "worker-1"},
            {"code": "queue_overdue", "since": stamp, "workspace_id": workspace_id,
             "channel_id": "missing-channel", "channel_title": "异常频道", "count": 3},
        ],
        "truncated": False,
    }
    monkeypatch.setattr("apps.api.app.api.admin.operational_alerts", lambda *args, **kwargs: evaluation)

    chat.press("ops", "ops.alerts")
    assert "投递服务无响应" in chat.last["text"]
    record_button = _button(chat, "records", label="异常频道")
    chat.callback(record_button[0], chat.view.message_id)
    assert "转发日志" in chat.last["text"]

    chat.say("/start")
    chat.press("ops", "ops.alerts", "ops.instances")
    assert "暂无进程记录" in _tap(chat, "刷新进程")
    assert "投递服务无响应" in _tap(chat, "返回监控", "刷新告警")
    assert "告警通知" in _tap(chat, "通知记录")

    now = datetime(2026, 10, 16, 12, tzinfo=UTC)
    with app.state.database.session_factory.begin() as db:
        alert = OperationalAlert(
            fingerprint="queue_overdue:test",
            code="queue_overdue",
            channel_title="异常频道",
            detail={"workspace_id": workspace_id, "count": 3},
            first_observed_at=now,
            last_observed_at=now,
        )
        db.add(alert)
        db.flush()
        db.add(AlertNotification(
            alert_id=alert.id, episode=1, phase="firing", recipient_user_id=chat.view.actor,
            status="uncertain", error_code="send_unknown", created_at=now,
        ))

    chat.say("/start")
    chat.press("ops", "ops.notifications")
    assert "结果未知" in chat.last["text"] and "连接异常" in chat.last["text"]
    _press(chat, "ops.notifications")
    assert "结果未知" in chat.last["text"]

    chat.say("/start")
    chat.press("ops", "ops.health")
    assert "平台凭据" in chat.last["text"]
    _press(chat, "ops.health")
    assert "平台凭据" in chat.last["text"]


def test_diagnostic_credential_buttons_cancel_and_delete(app, settings, telemetry_snapshot):
    _, workspace_id = _admin_chat(app, settings)
    settings.credential_encryption_key = Fernet.generate_key().decode()
    settings.x_collector_provider = "x_api"
    settings.papervane_workspace_tokens = json.dumps({workspace_id: "synthetic-server-token"})
    # The token map is read when PrivateConsole is constructed, so use a fresh chat.
    chat = Chat(app, settings)
    chat.say("/start")
    chat.press("diagnostics", "diagnostics.key", "import_key", "import_key.confirm")
    chat.press("diagnostics.key")
    assert "已配置" in chat.last["text"]
    _press(chat, "diagnostics.key.remove")
    assert "删除" in chat.last["text"]
    chat.press("diagnostics.key")
    assert "已配置" in chat.last["text"]

    _press(chat, "diagnostics.key.remove")
    _press(chat, "diagnostics.key.delete")
    assert "已删除" in chat.last["text"]
    chat.press("diagnostics.key")
    assert "未配置" in chat.last["text"]

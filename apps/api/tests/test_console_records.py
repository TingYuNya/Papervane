from datetime import datetime, timedelta, timezone

import pytest

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, TelegramChannel, TestDelivery as TrialRecord
from apps.api.tests.test_deliveries_api import FakeEnqueuer
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_test_deliveries import add_media, setup_test
from apps.bot.console_ui import MenuError
from apps.bot.records import render


SAMPLE = "00000000-0000-0000-0000-000000000000"


class Menu:
    def can_target(self, channel_id):
        return True

    def require_target(self, channel_id):
        assert channel_id

    def __init__(self, client, workspace):
        self.client = client
        self.space = {"id": workspace, "role": "owner", "timezone": "Asia/Shanghai"}
        self.calls = []

    @property
    def manager(self):
        return self.space["role"] in {"owner", "admin"}

    def ws(self, method, path, payload=None, *, params=None):
        self.calls.append((method, path, payload, params))
        result = self.client.request(method, f"/api/v1/workspaces/{self.space['id']}" + path,
                                     json=payload, params=params)
        assert result.status_code == 200, result.text
        return result.json()

    def show(self, action, **data):
        return render(self, action, data, None)

    def click(self, page, action, index=0):
        buttons = [b for row in page.rows for b in row if b.action == action]
        return render(self, action, buttons[index].data, None)


def actions(page):
    return [b.action for row in page.rows for b in row]


@pytest.fixture
def menu(client, app, settings):
    path, channel = setup_test(client, app, settings)
    console = Menu(client, path.split("/")[-2])
    console.channel = channel
    app.state.delivery_enqueuer = FakeEnqueuer()
    return console


def test_history_preserves_filters_and_search(client, app, settings):
    workspace, channel, source, _ = seed_history(client, app, settings, 7)
    c = Menu(client, workspace)
    first = c.show("records", channel_id=channel["id"], source_id=source["id"], status="sent")
    assert "历史 6" in first.text and "唯一历史内容" not in first.text
    next_page = c.click(first, "records")
    assert "唯一历史内容" in next_page.text
    assert c.calls[-1][3]["cursor"] == f"{1:036d}"
    detail = c.click(next_page, "records.detail")
    assert "2026-10-15 08:00" in detail.text
    assert "唯一历史内容" in c.click(detail, "records").text
    prompt = c.click(first, "records.search").prompt
    result = render(c, prompt.action, prompt.data, "%_")
    assert "唯一历史内容" in result.text and "历史 6" not in result.text
    for key in ("channel_id", "source_id", "status"):
        assert c.calls[-1][3][key] == c.calls[0][3][key]
    assert render(c, "records.date", {}, "2026-02-29").prompt
    assert render(c, "records.search", {}, "长" * 201).prompt
    assert "暂无匹配" in render(c, "records.date", {}, "2026-01-01").text


def set_status(app, status, message_id=None):
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, SAMPLE)
        task.status = DeliveryTaskStatus(status)
        task.telegram_message_id = message_id
        task.updated_at = datetime.now(timezone.utc)
        db.commit()


def test_uncertain_requires_manager_and_recheck(menu, app):
    set_status(app, "uncertain", 101)
    menu.space["role"] = "operator"
    assert "records.review" not in actions(menu.show("records", delivery_id=SAMPLE))
    menu.space["role"] = "admin"
    page = menu.show("records", delivery_id=SAMPLE)
    assert "只收到部分" in page.text and actions(page).count("records.review") == 1
    confirm = menu.click(page, "records.review")
    assert "不会再次发送" in confirm.text
    assert all(call[0] == "GET" for call in menu.calls)
    menu.space["role"] = "viewer"
    with pytest.raises(MenuError):
        menu.click(confirm, "records.apply")
    menu.space["role"] = "admin"
    assert "已标记为已发送" in menu.click(confirm, "records.apply").text
    assert menu.calls[-1][2]["expected_review_version"]
    assert not app.state.delivery_enqueuer.task_ids


def test_uncertain_no_trial_from_picker_or_old_confirmation(menu, app):
    preview = menu.show("trial", channel_id=menu.channel, delivery_id=SAMPLE)
    confirm = menu.click(preview, "trial.confirm")
    set_status(app, "uncertain")
    picker = menu.show("trial", channel_id=menu.channel)
    assert not any(b.action == "trial" and b.data.get("delivery_id") == SAMPLE for row in picker.rows for b in row)
    assert "待核对" in picker.text
    blocked = menu.click(confirm, "trial.send")
    assert "待核对" in blocked.text and "trial.confirm" not in actions(blocked)
    assert not app.state.test_delivery_api.calls


def test_preview_keeps_spaces_and_joined_emoji_across_pages(menu, app):
    family = "👨‍👩‍👧‍👦"
    add_media(app, text="中" * 1999 + family + "\n词   词")
    for action, args in (("records.detail", {}), ("trial", {"channel_id": menu.channel})):
        page = menu.show(action, delivery_id=SAMPLE, **args)
        assert "正文 1/2" in page.text
        combined = page.text
        while button := next((b for row in page.rows for b in row if b.label == "下一段"), None):
            page = menu.show(button.action, **button.data)
            combined += page.text
        assert family + "\n词   词" in combined


def test_retry_stale_review_and_role(menu, app):
    set_status(app, "failed")
    menu.space["role"] = "operator"
    confirm = menu.click(menu.show("records", delivery_id=SAMPLE), "records.review")
    assert "重复" in confirm.text
    set_status(app, "failed")
    with pytest.raises(MenuError):
        menu.click(confirm, "records.apply")
    assert not app.state.delivery_enqueuer.task_ids
    confirm = menu.click(menu.show("records", delivery_id=SAMPLE), "records.review")
    assert "已提交重试" in menu.click(confirm, "records.apply").text
    assert menu.calls[-1][2]["confirm_original_not_sent"] is True
    assert app.state.delivery_enqueuer.task_ids == [SAMPLE]


@pytest.mark.parametrize("action", ["trial.send", "records.apply"])
def test_permission_loss_after_review_blocks_sends(menu, app, action):
    if action == "trial.send":
        preview = menu.click(menu.click(menu.show("trial"), "trial"), "trial")
        confirm = menu.click(preview, "trial.confirm")
    else:
        set_status(app, "failed")
        confirm = menu.click(menu.show("records", delivery_id=SAMPLE), "records.review")

    def revoked(channel_id):
        assert channel_id
        raise MenuError("权限已失效")

    menu.require_target = revoked
    with pytest.raises(MenuError, match="权限已失效"):
        menu.click(confirm, action)
    assert not app.state.delivery_enqueuer.task_ids
    assert not app.state.test_delivery_api.calls


def test_preview_and_real_api_send_only_after_confirmation(menu, app):
    add_media(app, text="中文😀\n" + "长" * 5000, count=12)
    channels = menu.show("trial")
    samples = menu.click(channels, "trial")
    preview = menu.click(samples, "trial")
    assert "图片 × 12" in preview.text and len(preview.text) < 3500
    confirm = menu.click(preview, "trial.confirm")
    assert "真实发布" in confirm.text and not app.state.test_delivery_api.calls
    result = menu.click(confirm, "trial.send")
    assert "已发送" in result.text and "trial.send" not in actions(result)
    count = len(app.state.test_delivery_api.calls)
    assert count > 1
    menu.click(confirm, "trial.send")
    assert len(app.state.test_delivery_api.calls) == count
    history = menu.click(menu.show("trial.history"), "trial.view")
    assert "已发送" in history.text and "trial.confirm" not in actions(history)


def test_draft_preview_expiry_and_history(menu, app):
    detail = menu.ws("GET", f"/deliveries/{SAMPLE}")
    draft = dict(x_source_id=detail["x_source_id"], include_originals=True, include_replies=False,
                 include_quotes=False, include_reposts=False, include_images=False,
                 require_image=False, require_video=False)
    page = menu.show("trial", channel_id=menu.channel, delivery_id=SAMPLE, rule_draft=draft)
    assert "规则草稿" in page.text
    confirm = menu.click(page, "trial.confirm")
    assert "trial.confirm" not in actions(menu.click(menu.show("trial.history"), "trial.view"))
    with app.state.database.session_factory() as db:
        db.query(TrialRecord).one().expires_at = datetime.now(timezone.utc) - timedelta(minutes=2)
        db.commit()
    assert "已过期" in menu.click(confirm, "trial.send").text
    assert not app.state.test_delivery_api.calls


def test_network_loss_only_offers_status_and_history(menu, monkeypatch):
    preview = menu.show("trial", channel_id=menu.channel, delivery_id=SAMPLE)
    confirm = menu.click(preview, "trial.confirm")
    ws = menu.ws

    def disconnect(method, path, *args, **kwargs):
        if path.endswith("/send"):
            raise MenuError("连接异常")
        return ws(method, path, *args, **kwargs)

    monkeypatch.setattr(menu, "ws", disconnect)
    page = menu.click(confirm, "trial.send")
    assert "勿重复发送" in page.text
    assert actions(page) == ["trial.view", "trial.history"]
    assert "trial.confirm" not in actions(menu.click(page, "trial.view"))


def test_renamed_channel_requires_fresh_preview(menu, app):
    preview = menu.show("trial", channel_id=menu.channel, delivery_id=SAMPLE)
    confirm = menu.click(preview, "trial.confirm")
    with app.state.database.session_factory() as db:
        db.get(TelegramChannel, menu.channel).title = "更名后的频道"
        db.commit()
    with pytest.raises(MenuError, match="重新预览"):
        menu.click(confirm, "trial.send")
    assert not app.state.test_delivery_api.calls


def test_no_external_ids_or_unauthorized_sends(menu):
    with pytest.raises(MenuError):
        menu.show("records", delivery_id="../other")
    assert render(menu, "records.search", {}, "Bearer " + "x" * 32).prompt
    menu.space["role"] = "viewer"
    for action in ("trial", "trial.history", "trial.send", "trial.search"):
        with pytest.raises(MenuError):
            menu.show(action)
    assert not menu.calls

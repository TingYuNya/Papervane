"""Drive private rule menus against an offline workspace and the real API."""

import pytest
from sqlalchemy import func, select

from apps.api.app.db import ChannelStatus, DeliveryTask, TelegramChannel, TestDelivery as Trial, XPost
from apps.api.tests.test_delivery_pagination import seed_history
from apps.api.tests.test_workspace_resources import create_channel
from apps.bot.console_ui import Console, MenuError
from apps.bot.rules import render


@pytest.fixture
def console(client, app, settings):
    workspace, _, _, _ = seed_history(client, app, settings, count=7)

    def request(method, path, payload, *, params):
        response = client.request(method, "/api/v1" + path, json=payload, params=params)
        assert response.is_success, response.text
        return response.json() if response.content else None

    space = dict(id=workspace, role="owner", timezone="Asia/Shanghai")
    return Console({}, [space], space, request)


def button(page, label):
    matches = [b for row in page.rows for b in row if label in b.label]
    assert len(matches) == 1, (label, page.rows)
    return matches[0]


def click(c, page, *steps):
    for label in steps:
        b = button(page, label)
        page = render(c, b.action, b.data, None)
        assert len(page.text) <= 3500 and sum(map(len, page.rows)) <= 30
    return page


def start(c, **data):
    return render(c, "rules", data, None)


def test_history_filters_and_edit_use_draft_without_posting(console, app):
    c = console
    page = click(c, start(c), "▶", "编辑规则", "仅原帖", "✓ 原帖")
    assert "至少选择" in page.text and all(b.action != "rules.review" for row in page.rows for b in row)
    sample = click(c, page, "原帖与引用", "必须有视频", "历史预览", "更早的帖子", "唯一历史内容")
    assert "没有视频" in sample.text
    assert not any(b.action == "trial" for row in sample.rows for b in row)
    review = click(c, sample, "继续编辑", "必须有照片", "发送时附带媒体", "核对并保存")
    assert "必须有照片和视频" in review.text
    assert c.ws("GET", "/subscriptions")[0]["include_images"]
    click(c, review, "确认保存")
    rule = c.ws("GET", "/subscriptions")[0]
    assert rule["require_image"] and rule["require_video"] and not rule["include_images"]
    assert rule["status"] == "active"
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count(Trial.id))) == 0
        assert db.scalar(select(func.count(DeliveryTask.id))) == 7


def test_paginated_preview_and_trial_contract(console, app):
    with app.state.database.session_factory() as db:
        db.scalar(select(XPost).where(XPost.x_post_id == "1006")).text = "开头" + "🌙" * 2000 + "结尾"
        db.commit()
    page = click(console, start(console), "▶", "历史预览", "开头")
    assert "符合规则" in page.text and "开头" in page.text and "结尾" not in page.text
    pages = [page]
    while any(b.label == "下一页" for row in pages[-1].rows for b in row):
        assert len(pages) < 5
        pages.append(click(console, pages[-1], "下一页"))
    last = pages[-1]
    assert "结尾" in last.text and sum(p.text.count("🌙") for p in pages) == 2000
    trial = button(last, "预览试发")
    rule = console.ws("GET", "/subscriptions")[0]
    assert trial.action == "trial" and trial.data["channel_id"] == rule["channel_id"]
    assert trial.data["rule_draft"]["x_source_id"] == rule["x_source_id"]
    assert "channel_id" not in trial.data["rule_draft"]


def test_draft_roundtrip_after_trial_and_failure(console, app, client):
    from apps.api.tests.test_test_deliveries import FakeApi, FakeCache
    from apps.bot import records

    app.state.test_delivery_api = FakeApi()
    app.state.test_media_cache = FakeCache()
    first = add_channel(console, client, app, "🌍" * 32, -10088013)
    second = add_channel(console, client, app, "🌍" * 32, -10088014)
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask).where(DeliveryTask.id == f"{6:036d}"))
        task.id = "aaaaaaaa-0000-0000-0000-000000000006"
        task.post.text = "开头   👨‍👩‍👧‍👦"
        db.commit()
    page = click(console, start(console), "新建规则", "@openai")
    assert first[:8] in button(page, first[:8]).label[:14]
    page = click(console, page, first[:8], second[:8], "设置转发内容", "全部帖子", "历史预览", first[:8], "开头")
    assert "开头   👨‍👩‍👧‍👦" in page.text
    trial = button(page, "预览试发")
    preview = records.render(console, trial.action, trial.data, None)
    check = button(preview, "核对试发频道")
    confirm = records.render(console, check.action, check.data, None)
    send = button(confirm, "确认向该频道")
    sent = records.render(console, send.action, send.data, None)
    assert "已发送" in sent.text and len(app.state.test_delivery_api.calls) == 1
    request = console.request

    def unavailable(*args, **kwargs):
        raise MenuError("暂时无法预览")

    console.request = unavailable
    failed = records.render(console, trial.action, trial.data, None)
    console.request = request
    for state in (preview, confirm, sent, failed):
        editor = click(console, state, "继续编辑")
        draft = button(editor, "核对并保存").data["draft"]
        assert set(draft["channels"]) == {first, second} and draft["options"]["include_reposts"]
    assert len(console.ws("GET", "/subscriptions")) == 1


def test_uncertain_rule_preview_available_without_trial(console, app):
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, f"{6:036d}").status = "uncertain"
        db.commit()
    page = click(console, start(console), "▶", "编辑规则", "仅原帖", "历史预览", "历史 6")
    assert "待核对" in page.text and "历史 6" in page.text
    assert not any(b.action == "trial" for row in page.rows for b in row)
    draft = button(page, "继续编辑").data["draft"]
    assert draft["original"]["include_quotes"] and not draft["options"]["include_quotes"]


def add_channel(c, client, app, title, number):
    ch = create_channel(client, c.space["id"], number)
    with app.state.database.session_factory() as db:
        current = db.get(TelegramChannel, ch["id"])
        current.title = title
        current.bot_can_post = True
        current.status = ChannelStatus.active
        db.commit()
    return ch["id"]


def test_multi_create_skips_existing_and_changed_channels(console, app, client):
    c = console
    first = add_channel(c, client, app, "频道甲", -10088011)
    second = add_channel(c, client, app, "频道乙", -10088012)
    page = click(c, start(c, channel_id=first), "新建规则", "@openai")
    assert button(page, "频道甲").label.startswith("✓")
    assert not any("测试频道" in b.label for row in page.rows for b in row)
    page = click(c, page, "频道乙", "设置转发内容", "全部帖子", "历史预览", "频道甲", "历史 6")
    assert button(page, "预览试发").data["channel_id"] == first
    review = click(c, page, "继续编辑", "核对并保存")
    assert len(c.ws("GET", "/subscriptions")) == 1
    with app.state.database.session_factory() as db:
        db.get(TelegramChannel, second).bot_can_post = False
        db.commit()
    results = click(c, review, "确认创建")
    assert "已创建并运行" in results.text and "跳过" in results.text
    rules = c.ws("GET", "/subscriptions")
    assert len(rules) == 2 and rules[1]["channel_id"] == first and rules[1]["include_replies"]
    batch = click(c, start(c), "批量暂停", "全选本页", "核对所选")
    assert all(r["status"] == "active" for r in c.ws("GET", "/subscriptions"))
    c.ws("PATCH", "/subscriptions/" + rules[0]["id"], {"include_replies": True})
    results = click(c, batch, "确认暂停")
    assert "已变化" in results.text and "已暂停" in results.text
    assert [r["status"] for r in c.ws("GET", "/subscriptions")] == ["active", "paused"]
    click(c, start(c), "批量恢复", "频道甲", "核对所选", "确认恢复")
    assert all(r["status"] == "active" for r in c.ws("GET", "/subscriptions"))


def test_search_filters_permissions_and_delete_confirmation(console):
    c = console
    search = click(c, start(c), "按来源", "@openai", "按频道", "测试频道", "搜索").prompt
    page = render(c, search.action, search.data, "@OPENAI")
    assert "运行中 1" in page.text
    assert "没有匹配" in click(c, page, "已暂停").text
    detail = click(c, page, "▶")
    confirm = click(c, detail, "删除规则")
    assert "无法撤销" in confirm.text
    c.space["role"] = "operator"
    with pytest.raises(MenuError):
        click(c, confirm, "确认删除")
    paused = click(c, start(c), "▶", "暂停规则")
    c.space["role"] = "viewer"
    with pytest.raises(MenuError):
        click(c, paused, "确认暂停")
    viewer = click(c, start(c), "▶")
    assert not any(b.action in {"rules.confirm", "rules.edit"} for row in viewer.rows for b in row)
    c.space["role"] = "owner"
    click(c, confirm, "确认删除")
    assert not c.ws("GET", "/subscriptions")


def test_stale_edit_and_unsafe_path_rejected(console):
    c = console
    with pytest.raises(MenuError):
        render(c, "rules.view", dict(rule_id="../channels"), None)
    page = click(c, start(c), "▶", "编辑规则", "仅原帖", "核对并保存")
    rule = c.ws("GET", "/subscriptions")[0]
    c.ws("PATCH", "/subscriptions/" + rule["id"], {"status": "paused"})
    with pytest.raises(MenuError, match="变化"):
        click(c, page, "确认保存")
    assert c.ws("GET", "/subscriptions")[0]["include_quotes"]


def test_same_name_batch_is_bounded_and_does_not_retry_uncertain_results(console):
    c = console
    rule = c.ws("GET", "/subscriptions")[0]
    rules = [dict(rule, id=str(i), channel_id=f"{i:08d}", channel_title="同名频道") for i in range(12)]
    applied = []

    def request(method, path, payload, *, params):
        if path.endswith("/subscriptions"):
            return rules
        i = int(path.rsplit("/", 1)[-1])
        if method == "PATCH":
            applied.append(i)
            if i == 1:
                raise MenuError("处理结果待核对")
            rules[i].update(payload)
        return rules[i]

    c.request = request
    page = click(c, start(c), "批量暂停", "全选本页", "下一页")
    assert all(b.label != "全选本页" for row in page.rows for b in row)
    page = click(c, page, "00000006", "00000007", "00000008", "00000009")
    assert "已选 10 条" in page.text
    assert not any("00000010" in b.label for row in page.rows for b in row)
    page = click(c, page, "核对所选", "确认暂停")
    assert "处理结果待核对" in page.text and page.text.count("已暂停") == 9
    assert applied == list(range(10))

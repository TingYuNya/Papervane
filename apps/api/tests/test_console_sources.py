"""Exercise the private menu against the workspace API and an isolated SQLite database."""
from types import SimpleNamespace

import pytest
from sqlalchemy import delete

from apps.api.app.db import ChannelAuthorization
from apps.api.tests.test_channel_management import channel_setup as _channel_setup
from apps.api.tests.test_workspace_resources import create_channel, create_source
from apps.api.tests.test_x_integration import FakeXApi, configure_workspace_api
from apps.bot.console_ui import MenuError
from apps.bot.sources import render
from apps.x_api import XUser

channel_setup = _channel_setup


@pytest.fixture
def console(client, channel_setup):
    writes = []

    def ws(method, path, payload=None, *, params=None):
        if method != "GET":
            writes.append((method, path, payload))
        result = client.request(method, f"/api/v1/workspaces/{channel_setup.workspace}{path}", json=payload, params=params)
        assert result.is_success, result.status_code
        if result.status_code != 204:
            return result.json()

    return SimpleNamespace(ws=ws, manager=True, guided=False, can_target=lambda _: True, writes=writes,
                           space={"timezone": "Asia/Shanghai", "role": "owner"})


def buttons(page, action):
    return [b for row in page.rows for b in row if b.action == action]


def click(c, page, action, index=0):
    b = buttons(page, action)[index]
    return render(c, b.action, b.data, None)


def reply(c, page, text):
    return render(c, page.prompt.action, page.prompt.data, text)


def test_add_verify_change_status_and_unfollow(console, channel_setup, client, app, monkeypatch):
    fake = FakeXApi()
    fake.users["sample_1"] = XUser("678904", "sample_1", "示例账号")
    configure_workspace_api(client, app, channel_setup.workspace, fake, monkeypatch)
    c = console
    add = click(c, render(c, "sources", {}, None), "sources.add")
    confirm = reply(c, add, "https://x.com/Sample_1?ref=discard")
    assert "@sample_1" in confirm.text and "discard" not in repr(confirm)
    assert not c.writes
    source = click(c, confirm, "sources.create")
    assert "示例账号" in source.text
    sid = buttons(source, "rules.new")[0].data["x_source_id"]
    assert c.writes == [("POST", "/x-sources", {"username": "sample_1"})]
    duplicate = reply(c, add, "@sample_1")
    assert "已在当前空间" in duplicate.text and not buttons(duplicate, "sources.create")
    for action, expected in (("sources.verify", "已重新验证"), ("sources.toggle", "已停用"),
                             ("sources.toggle", "已启用"), ("sources.unfollow", "已取消关注")):
        before = len(c.writes)
        check = click(c, source, action)
        assert "@sample_1" in check.text and len(c.writes) == before
        source = click(c, check, action)
        assert expected in source.text and len(c.writes) == before + 1
    assert sid not in {item["id"] for item in c.ws("GET", "/x-sources")}


@pytest.mark.parametrize("text", ["https://x.com/user/status/12", "https://x.com.example.org/name",
                                  "用户名", "a" * 16, "a/b", "@@", ""])
def test_add_rejects_bad_names_without_echoing(text):
    c = SimpleNamespace(manager=True)
    page = render(c, "sources.enter", {}, text)
    assert page.prompt.action == "sources.enter" and not buttons(page, "sources.create")
    if text and text != "用户名":
        assert text not in repr(page)


def test_channel_options_trial_recent_history_and_disconnect(console, channel_setup):
    c = console
    page = render(c, "channels", {}, None)
    assert buttons(page, "connect")
    view = click(c, page, "channels.view")
    assert len(buttons(view, "records")) == 6
    assert buttons(view, "trial")[0].data["channel_id"] == channel_setup.channel
    zone = click(c, view, "channels.zone")
    with pytest.raises(MenuError):
        reply(c, zone, "../../invalid")
    check = reply(c, zone, "Europe/London")
    assert not c.writes and "Europe/London" in check.text
    saved = click(c, check, "channels.timezone")
    view = click(c, saved, "channels.view")
    assert "Europe/London" in view.text
    layout = click(c, view, "channels.layout")
    check = click(c, layout, "channels.template", 2)
    saved = click(c, check, "channels.template")
    view = click(c, saved, "channels.view")
    assert "正文优先" in view.text
    check = click(c, view, "channels.disconnect")
    assert "排队任务" in check.text and len(c.writes) == 2
    done = click(c, check, "channels.disconnect")
    assert "已暂停 1 条规则" in done.text
    view = click(c, click(c, done, "channels"), "channels.view")
    assert buttons(view, "connect") and not buttons(view, "trial")


def test_recipient_choices_distinguish_none_all_and_explicit_ids(console, channel_setup):
    c = console
    for index, expected in [(1, []), (2, [channel_setup.user_id]), (0, None)]:
        view = render(c, "channels.view", {"channel_id": channel_setup.channel}, None)
        choices = click(c, view, "channels.alerts")
        if index == 2:
            choices = click(c, choices, "channels.alerts")
        check = click(c, choices, "channels.audience", index)
        before = c.ws("GET", "/channels")[0]["alert_recipient_user_ids"]
        assert before != expected
        click(c, check, "channels.audience")
        assert c.ws("GET", "/channels")[0]["alert_recipient_user_ids"] == expected


def test_stale_target_or_revoked_channel_authorization_stops_write(console, channel_setup, client):
    c = console
    view = render(c, "channels.view", {"channel_id": channel_setup.channel}, None)
    check = click(c, view, "channels.disconnect")
    assert client.patch(channel_setup.path, json={"timezone": "UTC"}).is_success
    with pytest.raises(MenuError):
        click(c, check, "channels.disconnect")
    view = render(c, "channels.view", {"channel_id": channel_setup.channel}, None)
    check = click(c, view, "channels.disconnect")
    with channel_setup.factory() as db:
        db.execute(delete(ChannelAuthorization))
        db.commit()
    with pytest.raises(MenuError):
        click(c, check, "channels.disconnect")
    assert not c.writes


def test_manager_revoked_during_confirmation_and_stale_source(console, channel_setup, client):
    c = console
    view = render(c, "sources.view", {"source_id": channel_setup.source}, None)
    check = click(c, view, "sources.unfollow")
    c.manager = False
    with pytest.raises(MenuError):
        click(c, check, "sources.unfollow")
    assert not buttons(render(c, "channels", {}, None), "connect")
    assert not buttons(render(c, "sources", {}, None), "sources.add")
    c.manager = True
    path = f"/api/v1/workspaces/{channel_setup.workspace}/x-sources/{channel_setup.source}"
    assert client.patch(path, json={"enabled": False}).is_success
    with pytest.raises(MenuError):
        click(c, check, "sources.unfollow")
    assert not c.writes


def test_pending_channel_cleanup_requires_confirmation(console, channel_setup, client):
    pending = create_channel(client, channel_setup.workspace)
    view = render(console, "channels.view", {"channel_id": pending["id"]}, None)
    check = click(console, view, "channels.remove")
    assert not console.writes and "无法撤销" in check.text
    click(console, check, "channels.remove")
    assert len(console.ws("GET", "/channels")) == 1


def test_search_filter_pagination_and_bad_target(console, channel_setup, client):
    c = console
    for i in range(8):
        create_source(client, channel_setup.workspace, f"test_{i}")
    page = render(c, "sources", {"mode": "待处理"}, None)
    assert "8 / 9" in page.text and len(buttons(page, "sources.view")) == 6
    nxt = next(b for b in buttons(page, "sources") if b.data.get("page") == 1)
    page = render(c, nxt.action, nxt.data, None)
    assert len(buttons(page, "sources.view")) == 2
    page = reply(c, click(c, page, "sources.search"), "@test_5")
    assert len(buttons(page, "sources.view")) == 1
    assert "@test_5" in click(c, page, "sources.view").text
    with pytest.raises(MenuError):
        render(c, "channels.view", {"channel_id": "../users"}, None)


def test_channel_links_open_rules_records_and_trial_without_sending(console, channel_setup):
    from apps.bot import records, rules

    view = render(console, "channels.view", {"channel_id": channel_setup.channel}, None)
    for action, module in (("rules", rules), ("records", records), ("trial", records)):
        button = buttons(view, action)[0]
        target = module.render(console, action, button.data, None)
        assert target.rows
        if action == "trial":
            assert buttons(target, "trial")[0].data["channel_id"] == channel_setup.channel
        if action == "rules":
            assert buttons(target, "rules.view")[0].data["rule_id"] == channel_setup.rule
    assert not console.writes


def test_recipient_limit_retains_draft_and_confirmation_fits_one_page(console, channel_setup):
    details = console.ws("GET", f"/channels/{channel_setup.channel}/details")
    details["alert_recipient_options"] = [
        {"user_id": f"{i:08d}", "username": None, "first_name": "🪁" * 128} for i in range(101)
    ]
    details["channel"]["alert_recipient_user_ids"] = [f"{i:08d}" for i in range(1, 101)]
    c = SimpleNamespace(manager=True, ws=lambda method, path: details, can_target=lambda _: True)
    page = render(c, "channels.view", {"channel_id": channel_setup.channel}, None)
    choices = click(c, page, "channels.alerts")
    blocked = click(c, choices, "channels.alerts")
    assert "最多指定 100 人" in blocked.text
    check = click(c, blocked, "channels.audience", 2)
    assert len(check.text.encode("utf-16-le")) // 2 < 3500
    assert len(buttons(check, "channels.audience")[0].data["selected"]) == 100

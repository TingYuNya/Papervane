"""Exercise private operational controls against the real API and isolated telemetry."""

from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from apps.api.tests.test_channel_alerts import channel_scenario as _channel_scenario, event
from apps.api.tests.test_platform_policy import setup_rules
from apps.api.tests.test_telemetry import monitor
from apps.api.tests.test_x_usage_service import setup as usage_setup
from apps.bot.console_ui import Console, MenuError
from apps.bot.operations import render

channel_scenario = _channel_scenario


def _console(client, workspace=None, admin=True):
    def request(method, path, payload, *, params=None):
        response = client.request(method, "/api/v1" + path, json=payload, params=params)
        if not response.is_success:
            raise MenuError(str(response.status_code))
        return response.json()

    space = {"id": workspace, "name": "测试空间", "role": "owner"} if workspace else None
    return Console({"is_platform_admin": admin}, [space] if space else [], space, request)


@pytest.fixture
def context(client, app, settings, monkeypatch):
    telemetry, _ = monitor()
    monkeypatch.setattr(app.state.telemetry, "snapshot", telemetry.snapshot)
    space, _, _ = setup_rules(client, app, settings)
    yield _console(client, space)
    telemetry.close()


def _open(c, action, **kwargs):
    result = render(c, action, kwargs, None)
    assert 0 < len(result.text) <= 3500
    assert sum(map(len, result.rows)) <= 30
    return result


def _button(page, action):
    return next(b for row in page.rows for b in row if b.action == action)


def _press(c, page, action):
    return _open(c, action, **_button(page, action).data)


@pytest.mark.parametrize("action", ["ops", "ops.audit", "ops.errors", "ops.alerts", "ops.instances", "ops.health",
                                    "ops.notifications", "ops.usage", "ops.metrics", "ops.policy", "ops.targets",
                                    "diagnostics", "diagnostics.metrics", "diagnostics.key"])
def test_read_pages_and_admin_boundary(context, action):
    if action.startswith("ops"):
        context.space = None
    page = _open(context, action)
    if action.endswith("metrics"):
        assert "—" in page.text
        extended = _open(context, action, days=30)
        assert "近 30 天" in _press(context, extended, action).text
    context.user["is_platform_admin"] = False
    if action.startswith("ops"):
        with pytest.raises(MenuError, match="平台管理员"):
            _open(context, action)
    else:
        _open(context, action)


def test_policy_invalid_input_confirmation_and_stale(context):
    edit = _press(context, _open(context, "ops.policy"), "ops.policy.edit").prompt
    for text in ("", "-1", "1.0", "2147483648", "1" * 5000, "1e3"):
        with pytest.raises(MenuError):
            render(context, edit.action, edit.data, text)
    confirm = render(context, edit.action, edit.data, "12")
    assert "不限 → 12" in confirm.text
    assert context.api("GET", "/admin/policy")["active_subscription_limit"] == 0
    assert "12" in _press(context, confirm, "ops.policy.save").text
    with pytest.raises(MenuError, match="409"):
        _press(context, confirm, "ops.policy.save")
    with pytest.raises(MenuError, match="修改"):
        render(context, edit.action, edit.data, "5")


@pytest.mark.parametrize("kind", ["channel", "workspace"])
def test_confirm_pause_requires_unchanged_target_and_admin(context, kind):
    rule = context.ws("GET", "/subscriptions")[0]
    path = f"/subscriptions/{rule['id']}"
    context.ws("PATCH", path, {"status": "active"})
    prompt = _open(context, "ops.search").prompt
    targets = (render(context, prompt.action, prompt.data, "测试频道") if kind == "channel"
               else _open(context, "ops.targets"))
    choice = next(b for row in targets.rows for b in row if b.data.get("kind") == kind)
    confirm = _open(context, choice.action, **choice.data)
    assert "1 条" in confirm.text and context.ws("GET", path)["status"] == "active"
    context.user["is_platform_admin"] = False
    with pytest.raises(MenuError, match="平台管理员"):
        _press(context, confirm, "ops.pause.save")
    context.user["is_platform_admin"] = True
    assert "暂停 1 条" in _press(context, confirm, "ops.pause.save").text
    assert context.ws("GET", path)["status"] == "paused"
    with pytest.raises(MenuError, match="变化"):
        _press(context, confirm, "ops.pause.save")


def test_key_privacy_manager_and_stale_delete(context, settings):
    settings.credential_encryption_key = Fernet.generate_key().decode()
    value = uuid4().hex
    context.ws("PUT", "/x-credential", {"bearer_token": value})
    key = _open(context, "diagnostics.key")
    assert _button(key, "import_key").label == "载入本机凭据"
    confirm = _press(context, key, "diagnostics.key.remove")
    assert value not in repr((key, confirm))
    context.space["role"] = "viewer"
    assert "import_key" not in repr(_open(context, "diagnostics.key"))
    with pytest.raises(MenuError, match="管理员"):
        _press(context, confirm, "diagnostics.key.delete")
    context.space["role"] = "owner"
    context.ws("PUT", "/x-credential", {"bearer_token": uuid4().hex})
    with pytest.raises(MenuError, match="变化"):
        _press(context, confirm, "diagnostics.key.delete")
    with pytest.raises(MenuError, match="409"):
        context.ws("DELETE", "/x-credential", params={"expected_updated_at": _button(confirm, "diagnostics.key.delete").data["stamp"]})
    fresh = _press(context, _open(context, "diagnostics.key"), "diagnostics.key.remove")
    _press(context, fresh, "diagnostics.key.delete")
    assert not context.ws("GET", "/x-credential")["configured"]


def test_official_usage_only_on_explicit_confirmation(client, app, settings):
    _, api = usage_setup(client, app, settings)
    c = _console(client)
    confirm = _press(c, _open(c, "ops.usage"), "ops.usage.ask")
    assert not api.calls
    result = _press(c, confirm, "ops.usage.refresh")
    assert "42" in result.text and "-0.12" in result.text
    assert sorted(api.calls) == ["credits", "tweets"]
    _open(c, "ops.usage")
    assert len(api.calls) == 2


def test_alert_recipient_and_id_validation(channel_scenario, client):
    s = channel_scenario
    s.service.run_once()
    c = _console(client, s.workspace, admin=False)
    data = {"channel_id": s.channel, "event_id": event(s).id}
    page = _open(c, "diagnostics.alert", **data)
    assert "尚未解除" in page.text
    assert _button(page, "records").data == {"channel_id": s.channel}
    with pytest.raises(MenuError, match="无效"):
        _open(c, "diagnostics.alert", **{**data, "event_id": "../other"})
    with pytest.raises(MenuError, match="404"):
        _open(c, "diagnostics.alert", **{**data, "channel_id": str(uuid4())})


def test_target_search_rejects_unsafe_text_before_api_and_bounds_long_results(context):
    calls = []

    def request(method, path, payload, *, params=None):
        calls.append((method, path, params))
        return {"channels": [], "workspaces": [
            {"id": str(uuid4()), "name": "长" * 120, "active_subscriptions": 1} for _ in range(100)
        ], "truncated": True}

    context.request = request
    for text in (" ", "空\n间", "名" * 121, uuid4().hex * 2):
        with pytest.raises(MenuError):
            render(context, "ops.targets", {}, text)
    assert not calls
    first = render(context, "ops.targets", {}, "长")
    assert "100 个" in first.text and len(first.text) < 3500
    _press(context, first, "ops.targets")
    assert calls == [("GET", "/admin/control-targets", {"query": "长", "limit": 100})] * 2

"""Run private-chat controls against the real API with temporary identities."""

from contextlib import ExitStack

import pytest

from apps.api.tests.test_workspace_codes import create
from apps.api.tests.test_workspace_invitations import identity, session
from apps.bot.console_ui import Console, MenuError
from apps.bot.team import render


@pytest.fixture
def console(app, settings):
    with ExitStack() as clients:
        def make(number, *, workspace=False):
            _, _, token = identity(app, settings, number, workspace=workspace)
            client = clients.enter_context(session(app, settings, token))

            def request(method, path, payload=None, *, params=None):
                response = client.request(method, "/api/v1" + path, json=payload, params=params)
                if response.status_code >= 400:
                    raise MenuError(response.json()["detail"])
                return response.json() if response.content else None

            info = request("GET", "/auth/me")
            return Console(info["user"], info["workspaces"], info["current_workspace"], request)
        yield make


def open_page(c, root):
    return render(c, root, {}, None)


def click(c, page, label):
    matches = [b for row in page.rows for b in row if label in b.label]
    assert len(matches) == 1
    choice = matches[0]
    return render(c, choice.action, choice.data, None)


def reply(c, page, value):
    return render(c, page.prompt.action, page.prompt.data, value)


def invite(owner):
    page = click(owner, open_page(owner, "team"), "邀请成员")
    page = click(owner, page, "操作员")
    page = click(owner, page, "3 天")
    return click(owner, page, "确认生成")


def join(owner, guest):
    generated = invite(owner)
    code = generated.text.split("\n\n")[1]
    assert code not in str(generated.rows)
    page = click(guest, open_page(guest, "join"), "用邀请码")
    page = click(guest, page, "确认加入")
    assert guest.space is None and page.prompt.action == "join.accept"
    result = reply(guest, page, code)
    assert guest.space["id"] == owner.space["id"]
    assert guest.space["role"] == "operator" and code not in str(result)
    assert code not in str(open_page(owner, "team.invites"))


def test_create_own_space_and_confirm_name_before_consuming_code(app, settings, console):
    _, _, token = identity(app, settings, 92001, platform=True)
    code = create(app, settings, token)["code"]
    user = console(92002)
    prompt = click(user, open_page(user, "join"), "用开通码")
    for value in (" ", "甲" * 121, "a\nb", code):
        with pytest.raises(MenuError):
            reply(user, prompt, value)
    review = reply(user, prompt, " 甲空间 ")
    assert "甲空间" in review.text and user.space is None
    ready = click(user, review, "确认开通")
    assert ready.prompt.action == "join.redeem"
    with pytest.raises(MenuError):
        reply(user, ready, "错误格式")
    with pytest.raises(MenuError, match="开通码"):
        render(user, "join.accept", {}, code)
    assert user.space is None
    done = reply(user, ready, code)
    assert user.owner and user.space["name"] == "甲空间"
    assert code not in str(done)
    reply(user, ready, code)
    assert len(user.spaces) == 1


def test_generate_once_and_revoke_before_use(console):
    owner = console(92003, workspace=True)
    guest = console(92004)
    page = click(owner, open_page(owner, "team.new"), "只读成员")
    review = click(owner, page, "7 天")
    assert not owner.ws("GET", "/invitations")["items"]
    generated = click(owner, review, "确认生成")
    code = generated.text.split("\n\n")[1]
    duplicate = click(owner, review, "确认生成")
    assert "已生成过" in duplicate.text and code not in str(duplicate)
    invitations = open_page(owner, "team.invites")
    assert "只读成员" in invitations.text and code not in str(invitations)
    confirm = click(owner, invitations, "撤销")
    assert owner.ws("GET", "/invitations")["items"][0]["status"] == "pending"
    click(owner, confirm, "确认撤销")
    with pytest.raises(MenuError, match="状态已变化"):
        click(owner, confirm, "确认撤销")
    with pytest.raises(MenuError, match="已失效"):
        render(guest, "join.accept", {}, code)
    assert guest.space is None


def test_permissions_search_stale_role_and_removal(console):
    owner = console(92005, workspace=True)
    guest = console(92006)
    join(owner, guest)
    with pytest.raises(MenuError, match="管理员"):
        open_page(guest, "team.invites")
    with pytest.raises(MenuError, match="角色"):
        render(guest, "settings.edit", {"field": "name"}, None)
    results = reply(owner, click(owner, open_page(owner, "team"), "搜索成员"), "92006")
    assert "匹配成员 1 人" in results.text
    member = click(owner, results, "92006")
    pending = click(owner, member, "移除成员")
    review = click(owner, member, "改为管理员")
    assert guest.ws("GET", "")["role"] == "operator"
    click(owner, review, "确认改为管理员")
    with pytest.raises(MenuError, match="角色已变化"):
        click(owner, pending, "确认移除")
    guest.space = guest.ws("GET", "")
    assert guest.manager and not guest.owner
    settings = open_page(guest, "settings")
    assert "改名称" not in str(settings.rows) and "修改消息模板" in str(settings.rows)
    member = click(owner, open_page(owner, "team"), "92006")
    with pytest.raises(MenuError):
        click(guest, member, "移除成员")
    click(owner, click(owner, member, "移除成员"), "确认移除")
    assert not guest.api("GET", "/workspaces")


def test_transfer_ownership_with_target_and_effect_confirmed(console):
    owner = console(92007, workspace=True)
    guest = console(92008)
    join(owner, guest)
    member = click(owner, open_page(owner, "team"), "92008")
    confirm = click(owner, member, "转移所有权")
    assert "92008" in confirm.text and "变为管理员" in confirm.text
    assert owner.ws("GET", "")["role"] == "owner"
    click(owner, confirm, "确认转移所有权")
    assert owner.manager and not owner.owner and owner.spaces[0]["role"] == "admin"
    assert guest.ws("GET", "")["role"] == "owner"
    assert owner.ws("GET", "")["role"] == "admin"


def test_settings_validate_and_recheck_before_writing(console):
    owner = console(92009, workspace=True)
    initial = open_page(owner, "settings")
    edit = click(owner, initial, "改时区")
    with pytest.raises(MenuError, match="时区无效"):
        reply(owner, edit, "../zone")
    review = reply(owner, edit, "Asia/Singapore")
    assert owner.ws("GET", "/settings")["timezone"] == "Asia/Shanghai"
    click(owner, review, "确认修改")
    assert owner.ws("GET", "/settings")["timezone"] == "Asia/Singapore"
    stale = click(owner, edit, "UTC")
    with pytest.raises(MenuError, match="其他人"):
        click(owner, stale, "确认修改")
    rename = reply(owner, click(owner, initial, "改名称"), "测试团队")
    click(owner, rename, "确认修改")
    assert owner.space["name"] == "测试团队" and owner.spaces[0]["timezone"] == "Asia/Singapore"
    assert owner.ws("GET", "/settings") == {"name": "测试团队", "timezone": "Asia/Singapore"}
    template = click(owner, initial, "修改消息模板")
    review = click(owner, template, "正文优先")
    assert owner.ws("GET", "/template")["layout"] == "auto"
    click(owner, review, "确认修改")
    assert "正文优先" in open_page(owner, "settings").text


def test_paging_and_invalid_member_id(console):
    owner = console(92010, workspace=True)
    for _ in range(7):
        owner.ws("POST", "/invitations", {"role": "viewer"})
    page = open_page(owner, "team.invites")
    assert page.text.count("待使用") == 6
    assert click(owner, page, "下一页").text.count("待使用") == 1
    with pytest.raises(MenuError, match="记录已变更"):
        render(owner, "team.member", {"member": "../settings"}, None)

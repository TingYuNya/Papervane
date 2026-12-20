import pytest
from sqlalchemy import select

from apps.api.app.db import Subscription, SubscriptionStatus, Workspace, WorkspaceMember, WorkspaceRole
from apps.api.tests.test_platform_access import access_setup as _access_setup
from apps.api.tests.test_platform_resources import resources_setup as _resources_setup
from apps.bot.console_ui import MenuError
from apps.bot.platform import render

access_setup = _access_setup
resources_setup = _resources_setup


class Owner:
    admin = True
    space = None

    def __init__(self, client, actor):
        self.client = client
        self.user = {'id': actor}
        self.writes = []

    def api(self, method, path, payload=None, *, params=None):
        if method != 'GET':
            self.writes.append((method, path, payload))
        response = self.client.request(method, '/api/v1' + path, json=payload, params=params)
        assert response.is_success, response.status_code
        return response.json()

    def start(self):
        return render(self, 'platform', {}, None)

    def press(self, page, title=None, *, text=None):
        button = (page.prompt if text is not None else
                  next(b for row in page.rows for b in row if title in b.label))
        result = render(self, button.action, button.data, text)
        assert len(result.text) <= 3500 and sum(map(len, result.rows)) < 30
        return result


def _provision(owner):
    people = owner.press(owner.start(), '账号授权')
    search = owner.press(people, '搜索')
    results = owner.press(search, text='@target')
    assert '98002' in results.text and '98001' not in results.text
    profile = owner.press(results, '98002')
    name = owner.press(profile, '开通独立空间')
    check = owner.press(name, text='测试空间')
    assert '98002' in check.text and '测试空间' in check.text and not owner.writes
    return owner.press(check, '确认开通')


def test_user_access_confirm_and_revoke(client, access_setup):
    owner = Owner(client, access_setup[0])
    profile = _provision(owner)
    roles = owner.press(profile, '测试空间')
    warning = owner.press(roles, '改为只读成员')
    assert '失去所有权' in warning.text and '绑定请求将失效' in warning.text
    assert len(owner.writes) == 1
    changed = owner.press(warning, '确认更改')
    assert owner.writes[-1][2]['expected_role'] == 'owner'
    assert owner.writes[-1][2]['role'] == 'viewer'
    revoke = owner.press(owner.press(changed, '只读成员'), '撤回空间授权')
    assert len(owner.writes) == 2 and '数据和运行任务保留' in revoke.text
    result = owner.press(revoke, '确认撤回')
    assert '尚未加入' in result.text
    assert owner.writes[-1][2]['expected_member_id'] == owner.writes[-2][2]['expected_member_id']


def test_stale_member_and_revoked_admin_cannot_apply(client, app, access_setup):
    actor, target = access_setup
    owner = Owner(client, actor)
    roles = owner.press(_provision(owner), '测试空间')
    warning = owner.press(roles, '撤回空间授权')
    with app.state.database.session_factory() as db:
        member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == target))
        member.role = WorkspaceRole.admin
        db.commit()
    with pytest.raises(MenuError, match='已变化'):
        owner.press(warning, '确认撤回')
    owner.admin = False
    with pytest.raises(MenuError, match='仅平台所有者'):
        owner.press(warning, '确认撤回')
    assert len(owner.writes) == 1


def test_code_limit_idempotency_disclosure_and_revocation(client, access_setup):
    owner = Owner(client, access_setup[0])
    codes = owner.press(owner.start(), '空间开通码')
    form = owner.press(codes, '生成开通码')
    for wrong in ('0 1', '5 31', '1001 7', '3 8 ' + '字' * 81, '1 7 ' + 'x' * 43, '5', '5 7\n备注'):
        with pytest.raises(MenuError):
            owner.press(form, text=wrong)
    check = owner.press(form, text='3 7 新用户')
    assert not owner.writes and '3 人' in check.text
    result = owner.press(check, '确认生成')
    secret = result.text.splitlines()[-1]
    assert secret.startswith('rdw_') and secret not in repr(result.rows)
    duplicate = owner.press(check, '确认生成')
    assert '无法再次显示' in duplicate.text and secret not in duplicate.text
    records = owner.press(result, '返回开通码')
    assert records.text.count('新用户') == 1 and secret not in repr(records)
    warning = owner.press(records, '撤销')
    assert '新用户' in warning.text and len(owner.writes) == 2
    done = owner.press(warning, '确认撤销')
    assert '已撤销' in owner.press(done, '返回开通码').text


@pytest.mark.parametrize('change', [True, False])
def test_resource_drill_pause_and_lost_ownership(client, app, resources_setup, change):
    wid, channel, source, rule, actor = resources_setup
    owner = Owner(client, actor)
    users = owner.press(owner.start(), '用户')
    spaces = owner.press(users, '拥有的空间')
    assert '今日发送 未知' in spaces.text and wid in spaces.text
    for title, obj in [('频道', channel), ('X 来源', source), ('转发规则', rule)]:
        assert obj['id'] in owner.press(spaces, title).text
    check = owner.press(spaces, '暂停')
    assert wid in check.text and '无法撤回' in check.text and not owner.writes
    if change:
        with app.state.database.session_factory() as db:
            member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.workspace_id == wid))
            member.role = WorkspaceRole.admin
            db.commit()
        with pytest.raises(MenuError, match='找不到原记录'):
            owner.press(check, '确认暂停')
        assert not owner.writes
    else:
        assert '已暂停' in owner.press(check, '确认暂停').text
        assert owner.writes[-1][2]['expected_owner_user_id'] == actor
    with app.state.database.session_factory() as db:
        assert db.get(Subscription, rule['id']).status == (SubscriptionStatus.active if change else SubscriptionStatus.paused)


def test_resource_search_and_pagination(client, app, access_setup):
    owner = Owner(client, access_setup[0])
    with app.state.database.session_factory() as db:
        db.add_all(Workspace(id=f'team-{i}', name='练习 ' + str(i)) for i in range(7))
        db.commit()
    spaces = owner.press(owner.start(), '工作空间')
    first = owner.press(owner.press(spaces, '搜索'), text='练习')
    second = owner.press(first, '下一页')
    assert 'team-4' in first.text and 'team-5' not in first.text
    assert 'team-4' not in second.text and 'team-5' in second.text
    assert owner.press(second, '回到首批').text == first.text
    with pytest.raises(MenuError):
        render(owner, 'platform.user', {'uid': '../unexpected'}, None)

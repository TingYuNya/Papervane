"""Platform-owner actions for the private Telegram console."""
from __future__ import annotations

import re
from types import MappingProxyType
from uuid import uuid4

from .console_ui import Console, MenuError, Page, btn, clean, paginate

_ACCESS = '/admin/access'
_CODES = '/admin/workspace-codes'
_KINDS = MappingProxyType(dict(users='用户', workspaces='工作空间', channels='频道',
                               sources='X 来源', subscriptions='转发规则'))
_ROLES = MappingProxyType(dict(owner='空间所有者', admin='管理员', operator='操作员', viewer='只读成员'))
_ACCOUNTS = MappingProxyType(dict(owner='平台所有者', admin='空间管理员', member='空间成员', pending='等待邀请'))
_STATUS = MappingProxyType(dict(active='已启用', paused='已暂停', pending_verification='待验证',
                                permission_lost='权限丢失', disabled='已停用', invalid='已失效',
                                pending='可使用', expired='已到期', exhausted='名额已用完', revoked='已撤销'))


def _id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,36}', value):
        raise MenuError('记录编号无效，请重新选择。')
    return value


def _input(text: str | None, limit: int) -> str:
    value = (text or '').strip()
    if not value or len(value) > limit or not value.isprintable():
        raise MenuError(f'请输入 1 至 {limit} 个字，写在同一行。')
    if re.search(r'(?i)rdw_|bearer\s|\d{5,}:[\w-]{20,}|[a-z0-9_-]{40,}', value, re.ASCII):
        raise MenuError('这里无需密钥或邀请凭证。请删除敏感消息，重新输入。')
    return value


def _name(item: dict) -> str:
    name = clean(item.get('name') or '未命名', 45)
    return f"{name} @{clean(item['username'], 33).lstrip('@')}" if item.get('username') else name


def _person(item: dict) -> str:
    return f"{_name(item)} · Telegram ID {clean(item['telegram_id'], 22)}"


def _lookup(items: list, item_id: str) -> dict:
    for item in items:
        if item['id'] == item_id:
            return item
    raise MenuError('找不到原记录，可能已发生变化。请重新查询。')


def _access(c: Console, params: dict) -> dict:
    page = c.api('GET', _ACCESS, params=params)
    if page['current_user_id'] != c.user['id']:
        raise MenuError('平台身份已变化，请重新打开菜单。')
    return page


def _profile(user: dict, page: int = 0, notice: str = '') -> Page:
    uid = _id(user['id'])
    lines = [notice, _person(user), _ACCOUNTS[user['account_role']]]
    rows = []
    spaces = user['workspaces']
    if user['account_role'] == 'owner':
        lines.append('平台所有者可管理全部空间。')
    elif spaces:
        items, nav = paginate(spaces, page, 'platform.user', uid=uid)
        lines.append('选择一个空间调整权限。')
        for space in items:
            label = f"{clean(space['name'], 22)} · {_ROLES[space['role']]} · {space['id'][:6]}"
            rows.append([btn(label, 'platform.roles', uid=uid, wid=_id(space['id']),
                             member=_id(space['member_id']), previous=space['role'])])
        rows.extend(nav)
    else:
        lines.append('尚未加入任何空间。')
    if not any(space['role'] == 'owner' for space in spaces):
        rows.append([btn('开通独立空间', 'platform.provision', uid=uid)])
    rows.extend([[btn('查看拥有的空间', 'platform.list', kind='workspaces', owner_user_id=uid,
                       scope=_person(user))], [btn('返回账号授权', 'platform.list', kind='access')]])
    return Page('\n'.join(filter(None, lines)), rows)


def _permissions(c: Console, action: str, data: dict, text: str | None) -> Page:
    uid = _id(data['uid'])
    user = _lookup(_access(c, {'query': uid})['items'], uid)
    if action == 'platform.user':
        return _profile(user, data.get('page', 0))
    back = [btn('返回用户', 'platform.user', uid=uid)]
    person = _person(user)
    if action == 'platform.provision':
        if any(s['role'] == 'owner' for s in user['workspaces']):
            raise MenuError('此人已有自己的空间，无需重复开通。')
        if text is None:
            return Page(f'为 {person} 开通独立空间。\n请发送空间名称，最多 120 个字。',
                        [back], prompt=btn('', action, uid=uid))
        name = _input(text, 120)
        return Page(f'为 {person} 开通「{name}」？\n此人将拥有这个新空间的全部权限。',
                    [[btn('确认开通', 'platform.create', uid=uid, name=name)], back])
    if action == 'platform.create':
        result = c.api('POST', f'{_ACCESS}/{uid}/workspace', {'name': data['name'], 'confirmed': True})
        return _profile(result['user'], notice=f"已开通「{clean(result['workspace']['name'], 120)}」。")

    wid = _id(data['wid'])
    space = _lookup(user['workspaces'], wid)
    old = space['role']
    if user['account_role'] == 'owner' or old != data['previous'] or space['member_id'] != data['member']:
        raise MenuError('成员身份或权限已变化，请重新选择用户。')
    title = f"{person}\n「{clean(space['name'], 120)}」\n空间编号 {wid}\n当前为{_ROLES[old]}。"
    if action == 'platform.roles':
        rows = [[btn('改为' + label, 'platform.change', **data, role=role)]
                for role, label in _ROLES.items() if role != old]
        rows.extend([[btn('撤回空间授权', 'platform.change', **data, role='revoke')], back])
        return Page(title, rows)
    role = data['role']
    if role == old or role not in (*_ROLES, 'revoke'):
        raise MenuError('请选择新的空间角色。')
    revoke = role == 'revoke'
    effect = '撤回此人的空间访问权限' if revoke else '改为' + _ROLES[role]
    if action == 'platform.change':
        lines = [title, f'确认{effect}？仅影响这个空间，原有数据和运行任务保留。']
        if role == 'owner':
            lines.append('此人将获得成员管理和所有权交接权限。已有其他所有者时需先交接。')
        if old == 'owner':
            lines.append('此人将失去所有权，其他成员不会自动接任。')
        if old in ('owner', 'admin') and role not in ('owner', 'admin'):
            lines.append('此人发出的未使用邀请和待处理频道绑定请求将失效。')
        return Page('\n'.join(lines), [[btn('确认撤回' if revoke else '确认更改', 'platform.apply', **data)], back])
    path = f'{_ACCESS}/{uid}/workspaces/{wid}'
    expected = dict(expected_role=old, expected_member_id=space['member_id'])
    if revoke:
        result = c.api('POST', path + '/revoke', dict(expected, confirmed=True))
    else:
        result = c.api('PATCH', path, dict(expected, role=role))
    notice = f"已撤回「{clean(space['name'])}」的访问权限。" if revoke else f"「{clean(space['name'])}」的角色已{effect}。"
    return _profile(result['user'], notice=notice)


def _code_summary(item: dict) -> str:
    label = clean(item['label'] or '空间开通码', 80)
    expiry = item['expires_at'][:16].replace('T', ' ')
    return (f"{label} · {item['id'][:8]} · {_STATUS.get(item['status'], '状态未知')}\n"
            f"已用 {item['used_count']}/{item['max_uses']} 个名额 · {expiry} UTC 到期")


def _codes(c: Console, action: str, data: dict, text: str | None) -> Page:
    position = {key: data[key] for key in ('cursor', 'newer') if key in data}
    back = [btn('返回开通码', 'platform.codes', **position)]
    if action == 'platform.codes':
        page = c.api('GET', _CODES, params=dict(limit=6, **position))
        items = page['items']
        lines = ['空间开通码 · 按生成时间从新到旧', '持码人可创建自己的空间。要加入现有空间，请用成员邀请。']
        rows = [[btn('生成开通码', 'platform.code')]]
        if not items:
            lines.append('暂无开通码。')
        for i, item in enumerate(items, 1):
            lines.append(f'{i}. {_code_summary(item)}')
            if item['status'] == 'pending':
                rows.append([btn(f"撤销 {i} · {clean(item['label'] or '空间开通码', 24)}", 'platform.revoke',
                                 cid=_id(item['id']), request_id=item['client_request_id'], **position)])
        nav = []
        if page.get('previous_cursor'):
            nav.extend([btn('最新开通码', action), btn('上一页', action, cursor=page['previous_cursor'], newer=True)])
        if page.get('next_cursor'):
            nav.append(btn('下一页', action, cursor=page['next_cursor']))
        if nav:
            rows.append(nav)
        return Page('\n\n'.join(lines), rows + [[btn('平台管理', 'platform')]])
    if action == 'platform.code':
        if text is None and not data.get('default'):
            return Page('请依次发送名额、有效天数、备注，用空格分隔。\n'
                        '名额 1 至 1000，有效期 1 至 30 天，备注可不填，最多 80 个字。\n例如「5 7 首批用户」。',
                        [[btn('用默认值 · 1 人 7 天', action, default=True)], back], prompt=btn('', action))
        parts = ['1', '7'] if data.get('default') else _input(text, 100).split(maxsplit=2)
        if (len(parts) < 2 or not all(x.isdecimal() for x in parts[:2])
                or not 1 <= int(parts[0]) <= 1000 or not 1 <= int(parts[1]) <= 30):
            raise MenuError('请输入名额和天数，例如「5 7」。名额 1 至 1000，天数 1 至 30。')
        note = _input(parts[2], 80) if len(parts) > 2 else ''
        config = dict(max_uses=int(parts[0]), expires_in_days=int(parts[1]),
                      label=note, client_request_id=str(uuid4()))
        return Page(f"生成「{note or '空间开通码'}」？\n最多 {parts[0]} 人使用，{parts[1]} 天有效。"
                    '\n任何拿到此码的人都可能占用名额，请只发给可信用户。',
                    [[btn('确认生成', 'platform.issue', config=config)], back])
    if action == 'platform.issue':
        result = c.api('POST', _CODES, data['config'])
        code = result.get('code')
        hint = (f'仅这条消息显示原码，请复制后妥善保管并删除消息。\n\n{code}' if code
                else '该请求已处理，无法再次显示原码。若未收到，请撤销后重新生成。')
        return Page(_code_summary(result['code_record']) + '\n' + hint, [back], copy_text=code)
    cid = _id(data['cid'])
    params = {'client_request_id': data['request_id']}
    item = _lookup(c.api('GET', _CODES, params=params)['items'], cid)
    if item['status'] != 'pending':
        return Page('此码已不可用。\n' + _code_summary(item), [back])
    if action == 'platform.revoke':
        return Page(_code_summary(item) + '\n确认撤销全部剩余名额？已开通的空间不受影响。',
                    [[btn('确认撤销', 'platform.disable', **data)], back])
    c.api('POST', f'{_CODES}/{cid}/revoke', {'confirmed': True})
    return Page('已撤销开通码，已开通的空间不受影响。', [back])


def _resource(kind: str, item: dict, number: int, data: dict) -> tuple[str, list]:
    uid = _id(item['id'])
    name = _name(item)
    title = f'{number}. {name}'
    buttons = []
    if kind == 'access':
        title = f"{number}. {_person(item)}"
        detail = f"{_ACCOUNTS[item['account_role']]} · 已加入 {len(item['workspaces'])} 个空间"
        buttons.append(btn(f"{number}. {clean(name, 20)} · {item['telegram_id']}", 'platform.user', uid=uid))
    elif kind == 'users':
        title = f"{number}. {_person(item)}"
        detail = f"拥有 {item['owned_workspaces']} 个空间"
        buttons.append(btn(f"{number}. {clean(name, 20)} 拥有的空间", 'platform.list',
                           kind='workspaces', owner_user_id=uid, scope=_person(item)))
    elif kind == 'workspaces':
        title += ' · 个人空间' if item['personal'] else ' · 团队空间'
        sent = item['today_sent'] if item['today_sent'] is not None else '未知'
        detail = (f"可发布频道 {item['active_channels']} · 启用规则 {item['active_subscriptions']}"
                  f" · 今日发送 {sent}")
        for sub in ('channels', 'sources', 'subscriptions'):
            buttons.append(btn(f'{number}·{_KINDS[sub]}', 'platform.list', kind=sub, workspace_id=uid, scope=name))
        if item['active_subscriptions']:
            buttons.append(btn(f'{number}·暂停', 'platform.pause', wid=uid,
                               owner=data.get('owner_user_id'), scope=data.get('scope')))
    else:
        title += ' · ' + _STATUS.get(item['status'], '状态未知')
        if kind == 'sources':
            detail = f"关联空间 {item['workspace_count']} · 启用规则 {item['active_subscriptions']}"
        else:
            detail = f"空间「{clean(item['workspace_name'])}」"
            if kind == 'channels':
                detail += f" · 启用规则 {item['active_subscriptions']} · 连续失败 {item['consecutive_failures']}"
    number_line = '' if kind == 'access' else f'\n编号 {uid}'
    return f'{title}\n{detail}{number_line}', buttons


def _list(c: Console, data: dict, text: str | None) -> Page:
    kind = data['kind']
    if kind not in _KINDS and kind != 'access':
        raise MenuError('请选择资源类型。')
    scope = {key: data[key] for key in ('kind', 'owner_user_id', 'workspace_id', 'scope') if data.get(key)}
    if text is not None:
        query = _input(text, 120).removeprefix('@').strip()
        if not query:
            raise MenuError('请输入完整用户名或搜索词。')
        data = dict(scope, query=query)
    params = {key: data[key] for key in ('owner_user_id', 'workspace_id', 'query', 'cursor') if data.get(key)}
    params['limit'] = 5
    lines, rows = [], []
    if kind == 'access':
        page = _access(c, params)
        lines.append(f"账号授权 · {page['owner_count']} 位平台所有者\n点选用户查看权限或开通独立空间。")
    else:
        page = c.api('GET', f'/admin/resources/{kind}', params=params)
        lines.append('平台资源 · ' + _KINDS[kind])
        if kind == 'workspaces':
            lines.append(f"今日发送统计按 {page['day_utc']} UTC 已记录的成功发送计算。")
        if data.get('owner_user_id'):
            lines.append(f"仅列出 {data['scope']} 拥有的空间。")
        if data.get('workspace_id'):
            lines.append(f"仅列出空间「{data['scope']}」的资源。")
    if data.get('query'):
        lines.append('搜索「' + clean(data['query']) + '」')
    if not page['items']:
        lines.append('未找到用户，请确认对方已私聊机器人。' if kind == 'access' else '没有匹配的资源。')
    for i, item in enumerate(page['items'], 1):
        line, buttons = _resource(kind, item, i, data)
        lines.append(line)
        if buttons:
            rows.append(buttons)
    nav = []
    if data.get('cursor'):
        nav.append(btn('回到首批', 'platform.list', **dict(scope, query=data.get('query'))))
    if page.get('next_cursor'):
        nav.append(btn('下一页', 'platform.list', **dict(data, cursor=page['next_cursor'])))
    if nav:
        rows.append(nav)
    rows.append([btn('搜索', 'platform.search', **scope), btn('刷新', 'platform.list', **data)])
    if data.get('query') or data.get('scope'):
        rows.append([btn('清除筛选', 'platform.list', kind=kind)])
    rows.append([btn('平台管理', 'platform')])
    return Page('\n\n'.join(lines), rows)


def _pause(c: Console, action: str, data: dict) -> Page:
    wid = _id(data['wid'])
    params = {'query': wid}
    if data.get('owner'):
        params['owner_user_id'] = _id(data['owner'])
    item = c.api('GET', f'/admin/control-targets/workspace/{wid}')
    if data.get('owner') and data['owner'] not in item['owner_user_ids']:
        raise MenuError('找不到原记录，空间所有者可能已变化。请重新查询。')
    count, name = item['active_subscriptions'], clean(item['name'], 120)
    back = [btn('查看该空间', 'platform.list', kind='workspaces', **params, scope=data.get('scope'))]
    if not count:
        return Page(f'「{name}」当前没有启用的规则。', [back])
    if action == 'platform.pause':
        owner = f"\n所有者 {data['scope']}" if data.get('owner') else ''
        return Page(f'暂停「{name}」的全部 {count} 条启用规则？\n空间编号 {wid}{owner}\n'
                    '历史记录保留，规则不会自动恢复。已经开始发送的消息可能继续发出，无法撤回。',
                    [[btn('已核对，确认暂停', 'platform.stop', **data, version=item['pause_version'])], back])
    if data.get('version') != item['pause_version']:
        raise MenuError('空间信息或启用规则已变化，请重新核对后再暂停。')
    payload = dict(target_type='workspace', target_id=wid, confirmed=True,
                   expected_active_subscriptions=count, expected_pause_version=data['version'])
    if data.get('owner'):
        payload['expected_owner_user_id'] = params['owner_user_id']
    result = c.api('POST', '/admin/pause-subscriptions', payload)
    return Page(f"已暂停「{name}」的 {result['paused_count']} 条规则。", [back])


def render(c: Console, action: str, data: dict, text: str | None) -> Page:
    if not c.admin:
        raise MenuError('仅平台所有者可管理平台。')
    if action == 'platform':
        return Page('平台管理\n选择账号授权、开通码，或按类型查看全平台资源。', [
            [btn('账号授权', 'platform.list', kind='access'), btn('空间开通码', 'platform.codes')],
            [btn('私钥管理', 'keys.manage')],
            [btn(_KINDS[k], 'platform.list', kind=k) for k in ('users', 'workspaces')],
            [btn(_KINDS[k], 'platform.list', kind=k) for k in ('channels', 'sources', 'subscriptions')],
            [btn('运行状态与平台策略', 'ops')],
        ])
    if action == 'platform.search':
        hint = '姓名、@用户名或 Telegram ID' if data['kind'] in ('users', 'access') else '名称、用户名或编号'
        return Page(f'请发送{hint}，最多 120 个字。', prompt=btn('', 'platform.list', **data))
    if action == 'platform.list':
        return _list(c, data, text)
    if action in ('platform.user', 'platform.provision', 'platform.create', 'platform.roles',
                  'platform.change', 'platform.apply'):
        return _permissions(c, action, data, text)
    if action in ('platform.codes', 'platform.code', 'platform.issue', 'platform.revoke', 'platform.disable'):
        return _codes(c, action, data, text)
    if action in ('platform.pause', 'platform.stop'):
        return _pause(c, action, data)
    raise MenuError('请重新打开平台管理。')

"""Private chat controls for membership, invitations and workspace settings."""

import re
from datetime import datetime
from types import MappingProxyType
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .console_ui import Console, MenuError, Page, btn, clean, paginate

_ROLES = MappingProxyType({"owner": "所有者", "admin": "管理员", "operator": "操作员", "viewer": "只读成员"})
_RIGHTS = MappingProxyType({
    "owner": "可管理空间设置、成员角色和所有权。",
    "admin": "可管理来源、频道和规则，邀请成员及修改模板。",
    "operator": "可暂停规则、重试明确失败的投递。恢复规则需要管理员操作。",
    "viewer": "可查看空间配置、成员和转发日志。",
})
_STATES = MappingProxyType({
    "pending": "待使用", "accepted": "已加入", "revoked": "已撤销", "expired": "已过期", "invalid": "已失效",
})
_LAYOUTS = MappingProxyType({"auto": "自动排版", "text_first": "正文优先"})
_FIELDS = MappingProxyType({"name": "空间名称", "timezone": "时区", "layout": "消息模板"})


def _input(text: str | None, field: str, limit: int = 120) -> str:
    value = (text or "").strip()
    if not value or len(value) > limit or not value.isprintable():
        raise MenuError(f"请用一行输入{field}，长度为 1 到 {limit} 个字符。")
    if re.search(r"(?i)rdw_|bearer\s|[A-Za-z0-9_-]{43,}|\d{5,}:[\w-]{20,}", value, re.ASCII):
        raise MenuError(f"这里只填写{field}，请勿粘贴邀请码、开通码或密钥。")
    return value


def _join(c: Console, action: str, data: dict, text: str | None) -> Page:
    if c.admin and (action in {"join", "join.invitation", "join.accept"}
                    or (action == "join.ready" and "name" not in data)):
        rows = [[btn("用开通码创建空间", "join.name")]]
        if c.spaces:
            rows.insert(0, [btn("切换空间", "spaces")])
        return Page("平台所有者可管理所有空间，无需使用邀请码。" +
                    ("请直接切换空间。" if c.spaces else "当前还没有空间，可用开通码创建。"), rows)
    if action == "join":
        return Page(
            "加入或开通空间\n管理员给的邀请码用来加入团队。平台所有者给的开通码用来创建自己的空间。",
            [[btn("用邀请码加入团队", "join.invitation")], [btn("用开通码创建空间", "join.name")]],
        )
    if action == "join.invitation":
        return Page(
            "使用一次性邀请码后，团队成员可看到你的 Telegram 名称、用户名和数字 ID。"
            "请先向邀请人核对空间和角色，再继续。",
            [[btn("确认加入，输入邀请码", "join.ready")], [btn("返回", "join")]],
        )
    if action == "join.name":
        return Page("先发送新空间名称（最多 120 字），下一步再输入开通码。", prompt=btn("", "join.review"))
    if action == "join.review":
        name = _input(text, "空间名称")
        return Page(
            f"创建「{name}」将使用一个开通名额，你将成为所有者。重复使用同一码会返回原空间。",
            [[btn("确认开通，输入开通码", "join.ready", name=name)], [btn("重新命名", "join.name")]],
        )
    if action == "join.ready":
        # Ask for the code last so it never enters a button, saved prompt or acknowledgment.
        if "name" in data:
            return Page(f"请只发送开通码，收到后立即开通「{data['name']}」。", prompt=btn("", "join.redeem", **data))
        return Page("请只发送邀请码，收到后立即加入对应团队。", prompt=btn("", "join.accept"))
    if action not in ("join.accept", "join.redeem"):
        raise MenuError("请重新选择加入方式。")
    code = (text or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", code):
        raise MenuError("请重新选择加入方式，只粘贴完整的码，不含说明文字、空格或链接。")
    if action == "join.redeem":
        if not code.startswith("rdw_"):
            raise MenuError("这不是空间开通码。请核对开通码，或选择用邀请码加入团队。")
        result = c.api("POST", "/workspace-codes/redeem", {"code": code, "name": data["name"]})
    else:
        if code.startswith("rdw_") and len(code) == 47:
            raise MenuError("这是空间开通码，请选择用开通码创建空间。")
        result = c.api("POST", "/invitations/accept", {"code": code})
    space = result["current_workspace"]
    return Page(
        f"已进入「{clean(space['name'], 120)}」\n你的角色为{_ROLES[space['role']]}。{_RIGHTS[space['role']]}",
        [[btn("空间列表", "spaces")]],
    )


def _member_name(member: dict) -> str:
    name = f"{member['first_name']} {member['last_name'] or ''}".strip()
    return clean(name or member["username"] or str(member["telegram_id"]), 44)


def _members(c: Console, data: dict) -> Page:
    people = c.ws("GET", "/members")
    query = data.get("query", "")
    if query:
        people = [m for m in people if query.casefold() in
                  f"{m['first_name']} {m['last_name'] or ''} @{m['username'] or ''} {m['telegram_id']}".casefold()]
    page = data.get("page", 0)
    items, nav = paginate(people, page, "team", query=query)
    heading = "匹配成员" if query else "团队成员"
    rows = []
    for member in items:
        role = "平台所有者" if member["is_platform_admin"] else _ROLES[member["role"]]
        rows.append([btn(f"{role} · {_member_name(member)}", "team.member",
                         member=member["id"], page=page, query=query)])
    rows.extend(nav)
    rows.append([btn("搜索成员", "team.search"), btn("全部成员", "team")] if query else [btn("搜索成员", "team.search")])
    if c.manager:
        rows.append([btn("邀请成员", "team.new"), btn("邀请记录", "team.invites")])
    rows.append([btn("切换空间", "spaces") if c.admin else btn("加入其他空间", "join"), btn("空间设置", "settings")])
    access = ("你是平台所有者，可管理所有空间。" if c.admin else
              f"你是{_ROLES[c.space['role']]}。{_RIGHTS[c.space['role']]}")
    return Page(f"{clean(c.space['name'])} · {heading} {len(people)} 人\n{access}", rows)


def _record(items: list, item_id: str) -> dict:
    if isinstance(item_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,36}", item_id):
        for item in items:
            if item["id"] == item_id:
                return item
    raise MenuError("记录已变更或不在列表中，请返回刷新。")


def _sync_space(c: Console, **changes) -> None:
    # Auth responses include the selected workspace both separately and in the list.
    c.space.update(changes)
    for space in c.spaces:
        if space["id"] == c.space["id"]:
            space.update(changes)


def _member(c: Console, action: str, data: dict) -> Page:
    member = _record(c.ws("GET", "/members"), data["member"])
    role = member["role"]
    identity = f"{_member_name(member)} · ID {member['telegram_id']}"
    if member["username"]:
        identity += f" · @{clean(member['username'])}"
    heading = f"{clean(c.space['name'], 120)}\n{identity}\n"
    context = {"page": data.get("page", 0), "query": data.get("query", "")}
    back = [btn("返回成员列表", "team", **context)]
    if member["is_platform_admin"]:
        if action != "team.member":
            return Page(heading + "此人现为平台所有者，本次操作未执行。", [back])
        return Page(heading + f"平台所有者，可管理所有空间。\n此空间的成员记录为{_ROLES[role]}。"
                    "成员角色不影响平台权限，无法在此修改。", [back])
    heading += f"当前为{_ROLES[role]}。"
    editable = c.owner and role != "owner" and member["user_id"] != c.user["id"]
    if action == "team.member":
        rows = []
        if editable:
            state = {"member": member["id"], "expected": role, **context}
            rows.append([btn(f"改为{_ROLES[r]}", "team.review", target=r, **state)
                         for r in ("viewer", "operator", "admin") if r != role])
            rows.append([btn("转移所有权", "team.review", target="owner", **state),
                         btn("移除成员", "team.review", target="remove", **state)])
        return Page(heading + _RIGHTS[role], [*rows, back])
    if not editable or role != data["expected"]:
        raise MenuError("权限或成员角色已变化，请刷新后重新核对。")
    target = data["target"]
    if target == "remove":
        note = "移除后，此人将失去成员权限，未完成的邀请和频道绑定申请将失效。"
        label = "确认移除成员"
    elif target == "owner":
        note = "此人将获得全部空间权限，原所有者将变为管理员。之后需由新所有者或平台所有者操作才能转回。"
        if c.admin:
            note += "你的平台所有者权限不变。"
        label = "确认转移所有权"
    elif target in ("admin", "operator", "viewer") and target != role:
        note = f"改为{_ROLES[target]}后，{_RIGHTS[target]}"
        if role == "admin":
            note += "此人未完成的邀请和频道绑定申请将失效。"
        label = f"确认改为{_ROLES[target]}"
    else:
        raise MenuError("请选择有效的成员角色。")
    if action == "team.review":
        return Page(f"{heading}\n{note}", [[btn(label, "team.commit", **data)], back])
    if target == "owner":
        c.ws("POST", "/ownership", {"member_id": member["id"], "confirmation": "转移所有权"},
             params={"expected_role": role})
        if not c.admin:
            _sync_space(c, role="admin")
        message = f"所有权已转给 {identity}。"
    elif target == "remove":
        c.ws("DELETE", f"/members/{member['id']}", params={"expected_role": role})
        message = f"已移除 {identity}。"
    else:
        c.ws("PATCH", f"/members/{member['id']}", {"role": target, "expected_role": role})
        message = f"{identity} 已改为{_ROLES[target]}。"
    return Page(message, [back])


def _expiry(c: Console, item: dict) -> str:
    value = datetime.fromisoformat(item["expires_at"])
    try:
        return value.astimezone(ZoneInfo(c.space["timezone"])).strftime("%Y-%m-%d %H:%M %Z")
    except (ZoneInfoNotFoundError, ValueError):
        return value.isoformat(timespec="minutes")


def _invites(c: Console, action: str, data: dict) -> Page:
    space = clean(c.space["name"], 120)
    trail = data.get("trail", [])
    if action == "team.invites":
        params = {"limit": 6}
        if trail:
            params["cursor"] = trail[-1]
        result = c.ws("GET", "/invitations", params=params)
        items = result["items"]
        lines = [f"{space} · 邀请记录 · 第 {len(trail) + 1} 页"]
        rows = []
        if not items:
            lines.append("还没有邀请。")
        for item in items:
            ref = item["id"][:8]
            lines.append(f"#{ref} · {_ROLES[item['role']]} · {_STATES[item['status']]}\n到期时间 {_expiry(c, item)}")
            if item["status"] == "pending":
                rows.append([btn(f"撤销 #{ref}", "team.revoke", invitation=item["id"],
                                 request_id=item["client_request_id"], trail=trail)])
        nav = []
        if trail:
            nav.append(btn("上一页", action, trail=trail[:-1]))
        if result["next_cursor"]:
            nav.append(btn("下一页", action, trail=[*trail, result["next_cursor"]]))
        if nav:
            rows.append(nav)
        rows.append([btn("邀请成员", "team.new"), btn("成员列表", "team")])
        return Page("\n\n".join(lines), rows)
    invitations = c.ws("GET", "/invitations", params={"client_request_id": data["request_id"]})["items"]
    item = _record(invitations, data["invitation"])
    if item["status"] != "pending":
        raise MenuError("邀请状态已变化，请刷新邀请记录。已加入的成员可在成员列表管理。")
    back = [btn("返回邀请记录", "team.invites", trail=trail)]
    if action == "team.revoke":
        return Page(
            f"撤销「{space}」的{_ROLES[item['role']]}邀请 #{item['id'][:8]}？\n"
            f"到期时间 {_expiry(c, item)}。撤销后原邀请码立即失效。",
            [[btn("确认撤销", "team.confirm_revoke", **data)], back],
        )
    c.ws("POST", f"/invitations/{item['id']}/revoke", {"confirmed": True})
    return Page(f"已撤销邀请 #{item['id'][:8]}。", [back])


def _create_invite(c: Console, action: str, data: dict) -> Page:
    space = clean(c.space["name"], 120)
    back = [btn("返回邀请记录", "team.invites")]
    if action == "team.new":
        return Page(
            f"邀请成员加入「{space}」\n只读成员{_RIGHTS['viewer']}\n操作员{_RIGHTS['operator']}\n"
            "需要管理员时，请先邀请，待加入后由所有者调整角色。",
            [[btn(_ROLES[r], "team.days", role=r) for r in ("viewer", "operator")], back],
        )
    role = data["role"]
    if role not in ("viewer", "operator"):
        raise MenuError("只能邀请只读成员或操作员。")
    if action == "team.days":
        days = [btn(f"{day} 天", "team.confirm_invite", role=role, days=day) for day in range(1, 8)]
        return Page(f"{space} · {_ROLES[role]}\n请选择邀请码有效期。", [days[:4], days[4:], back])
    days = data["days"]
    if not 1 <= days <= 7:
        raise MenuError("有效期应为 1 到 7 天。")
    if action == "team.confirm_invite":
        return Page(
            f"为「{space}」生成{_ROLES[role]}邀请码，有效期 {days} 天。"
            "任何拿到码的人都能抢先加入，请只私发给受邀人。",
            [[btn("确认生成", "team.create", request_id=str(uuid4()), role=role, days=days)], back],
        )
    result = c.ws("POST", "/invitations", {
        "client_request_id": data["request_id"], "role": role, "expires_in_days": days,
    })
    item = result["invitation"]
    label = f"{space} · {_ROLES[role]}邀请 #{item['id'][:8]}"
    if not result["code"]:
        return Page(f"{label} 已生成过，无法再次查看原码。如未收到，请先撤销再生成。", [back])
    return Page(
        f"{label}\n到期时间 {_expiry(c, item)}\n\n{result['code']}\n\n"
        "请仅将上面一行私发给受邀人，让对方在机器人私聊中选「用邀请码加入团队」。"
        "此码只能使用一次，复制后请删除本条消息。",
        [[btn("撤销这条邀请", "team.revoke", invitation=item["id"], request_id=item["client_request_id"])], back],
        copy_text=result["code"],
    )


def _validate_setting(field: str, value: str) -> str:
    if field == "layout":
        if value not in _LAYOUTS:
            raise MenuError("请选择自动排版或正文优先。")
        return value
    if field == "name":
        return _input(value, "空间名称")
    zone = _input(value, "时区", 64)
    try:
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise MenuError("时区无效，请从常用时区中选择，或输入城市时区，例如 Asia/Shanghai。") from exc
    return zone


def _settings(c: Console, action: str, data: dict, text: str | None) -> Page:
    if action == "settings":
        info = c.ws("GET", "/settings")
        layout = c.ws("GET", "/template")["layout"]
        rows = []
        if c.owner:
            rows.append([btn("改名称", "settings.edit", field="name", before=info["name"]),
                         btn("改时区", "settings.edit", field="timezone", before=info["timezone"])])
        if c.manager:
            rows.append([btn("修改消息模板", "settings.edit", field="layout", before=layout)])
        rows.append([btn("管理员私钥", "keys.settings")])
        rows.extend([[btn("成员与邀请", "team"), btn("空间诊断", "diagnostics")], [btn("加入或开通空间", "join")]])
        return Page(
            f"空间设置\n名称  {clean(info['name'], 120)}\n时区  {clean(info['timezone'], 64)}\n消息模板  {_LAYOUTS[layout]}",
            rows,
        )
    field = data["field"]
    if field not in _FIELDS or not (c.manager if field == "layout" else c.owner):
        raise MenuError("当前角色不能修改这项设置，请联系空间所有者。")
    back = [btn("返回设置", "settings")]
    before = data["before"]
    if action == "settings.edit":
        if field == "layout":
            return Page(
                f"当前模板为{_LAYOUTS[before]}。\n自动排版会尽量把短正文放在图片或视频下方。"
                "\n正文优先会先发正文，再发图片或视频。",
                [[btn(name, "settings.review", value=key, **data) for key, name in _LAYOUTS.items() if key != before], back],
            )
        prompt = btn("", "settings.review", **data)
        if field == "name":
            return Page("请发送新的空间名称，最多 120 字。", [back], prompt=prompt)
        zones = ("Asia/Shanghai", "Asia/Tokyo", "UTC", "Europe/London", "America/New_York", "America/Los_Angeles")
        choices = [btn(zone, "settings.review", value=zone, **data) for zone in zones]
        return Page("请选择时区，也可以直接发送城市时区，例如 Asia/Singapore。",
                    [choices[:2], choices[2:4], choices[4:], back], prompt=prompt)
    value = _validate_setting(field, data.get("value", text))
    if value == before:
        return Page(f"{_FIELDS[field]}没有变化。", [back])
    if action == "settings.review":
        old, new = (_LAYOUTS[before], _LAYOUTS[value]) if field == "layout" else (clean(before, 120), value)
        note = "新建投递会使用这个模板。" if field == "layout" else ""
        return Page(
            f"「{clean(c.space['name'], 120)}」的{_FIELDS[field]}将从「{old}」改为「{new}」。{note}",
            [[btn("确认修改", "settings.save", field=field, value=value, before=before)], back],
        )
    path = "/template" if field == "layout" else "/settings"
    if c.ws("GET", path)[field] != before:
        raise MenuError("其他人已修改这项设置，请重新打开设置核对。")
    updated = c.ws("PATCH", path, {field: value}, params={"expected_" + field: before})[field]
    if field != "layout":
        _sync_space(c, **{field: updated})
    shown = _LAYOUTS[updated] if field == "layout" else clean(updated, 120)
    return Page(f"{_FIELDS[field]}已改为「{shown}」。", [back])


def render(c: Console, action: str, data: dict, text: str | None) -> Page:
    if action == "join" or action.startswith("join."):
        return _join(c, action, data, text)
    if not c.space:
        raise MenuError("请先选择或加入一个空间。")
    if action in ("settings", "settings.edit", "settings.review", "settings.save"):
        return _settings(c, action, data, text)
    if action == "team.search":
        return Page("请发送姓名、用户名或 Telegram 数字 ID。", prompt=btn("", "team.query"))
    if action == "team.query":
        return _members(c, {"query": _input(text, "搜索内容", 60)})
    if action == "team":
        return _members(c, data)
    if action in ("team.member", "team.review", "team.commit"):
        return _member(c, action, data)
    if not c.manager:
        raise MenuError("只有空间所有者和管理员可以管理邀请。")
    if action in ("team.invites", "team.revoke", "team.confirm_revoke"):
        return _invites(c, action, data)
    if action in ("team.new", "team.days", "team.confirm_invite", "team.create"):
        return _create_invite(c, action, data)
    raise MenuError("请返回重新选择操作。")

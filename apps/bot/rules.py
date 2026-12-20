"""Private-chat forwarding rules. Only server-issued buttons carry drafts."""

from __future__ import annotations

import re

from .console_api import UNCONFIRMED
from .console_ui import Console, MenuError, Page, btn, clean, paginate
from .records import preview_parts

_TYPES = (("include_originals", "原帖"), ("include_quotes", "引用"),
          ("include_replies", "回复"), ("include_reposts", "转帖"))
_OPTIONS = _TYPES + (("require_image", "必须有照片"), ("require_video", "必须有视频"),
                     ("include_images", "发送时附带媒体"))
_PRESETS = (("全部帖子", "all"), ("原帖与引用", "default"), ("仅原帖", "pure"), ("含照片", "photo"))
_LIMIT = 10
_STALE = "内容已变化，请回到规则列表重新核对。"


def _preset(name: str) -> dict:
    return {"include_originals": True, "include_quotes": name != "pure", "include_replies": name == "all",
            "include_reposts": name == "all", "include_images": True, "require_image": name == "photo",
            "require_video": False}


def _describe(options: dict) -> str:
    types = "、".join(label for key, label in _TYPES if options[key])
    required = "和".join(label for key, label in (("require_image", "照片"), ("require_video", "视频"))
                        if options[key])
    condition = f"必须有{required}" if required else "不限媒体类型"
    content = "附带媒体" if options["include_images"] else "只发文字和链接"
    return f"{types or '请至少选择一种帖子类型'}\n{condition} · {content}"


def _path(rule_id: str) -> str:
    if not isinstance(rule_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,36}", rule_id):
        raise MenuError("规则编号无效，请重新选择。")
    return f"/subscriptions/{rule_id}"


def _label(rule: dict) -> str:
    return f"@{clean(rule['x_source_username'], 15)} → {_channel(rule['channel_id'], rule['channel_title'])}"


def _snapshot(rule: dict) -> dict:
    return {key: rule[key] for key in ("id", "updated_at", "status", "channel_id", "channel_title",
                                       "x_source_id", "x_source_username", *(k for k, _ in _OPTIONS))}


def _can_pause(c: Console) -> bool:
    return c.manager or c.space["role"] == "operator"


def _filters(data: dict) -> dict:
    return {k: data[k] for k in ("status", "channel_id", "x_source_id", "query") if data.get(k)}


def _matches(rule: dict, filters: dict) -> bool:
    query = filters.get("query", "").casefold().removeprefix("@")
    haystack = f"{rule['x_source_username']} {rule['channel_title']} {_describe(rule)}"
    return query in haystack.casefold() and all(
        rule[k] == value for k, value in filters.items() if k != "query"
    )


def _list(c: Console, data: dict) -> Page:
    filters = _filters(data)
    rules = c.ws("GET", "/subscriptions")
    found = [r for r in rules if _matches(r, filters)]
    page = data.get("page", 0)
    # Pickers have their own pagination. Keep their return destination separate.
    back = {**filters, "page": page}
    items, nav = paginate(found, page, "rules", **filters)
    active = sum(r["status"] == "active" for r in found)
    lines = [f"转发规则 · {len(found)} 条 · 运行中 {active} · 已暂停 {len(found) - active}"]
    limited = sum(bool(r.get("route_limited")) for r in found)
    if limited:
        lines.append(f"其中 {limited} 条超出创建者的线路名额，暂不接收新帖。")
    if filters:
        selected = []
        if "status" in filters:
            selected.append("运行中" if filters["status"] == "active" else "已暂停")
        for field, key, prefix in (("channel_id", "channel_title", "频道 "), ("x_source_id", "x_source_username", "@")):
            if field in filters:
                name = next((clean(r[key]) for r in rules if r[field] == filters[field]), "无规则")
                selected.append(prefix + name)
        if "query" in filters:
            selected.append(f"搜索「{clean(filters['query'])}」")
        lines.append("筛选 · " + " / ".join(selected))
    if not found:
        lines.append("没有匹配的规则，请调整筛选。" if filters else "还没有规则。请先添加 X 账号并绑定频道。")
    rows = []
    if c.manager and ("channel_id" not in filters or c.can_target(filters["channel_id"])):
        initial = {k: filters[k] for k in ("channel_id", "x_source_id") if k in filters}
        rows.append([btn("＋ 新建规则", "rules.new", back=back, **initial)])
    for r in items:
        mark = "▶" if r["status"] == "active" else "⏸"
        if r.get("route_limited"):
            mark += " 超额"
        rows.append([btn(f"{mark} {_label(r)}", "rules.view", rule_id=r["id"], back=back)])
    rows += nav
    rows.append([btn("运行中", "rules", **{**filters, "status": "active"}),
                 btn("已暂停", "rules", **{**filters, "status": "paused"}),
                 btn("全部状态", "rules", **{**filters, "status": None})])
    rows.append([btn("按来源", "rules.filter", field="x_source_id", back=back),
                 btn("按频道", "rules.filter", field="channel_id", back=back),
                 btn("搜索", "rules.search", back=back)])
    if filters:
        rows.append([btn("清除筛选", "rules")])
    batch = []
    if active and _can_pause(c):
        batch.append(btn("批量暂停", "rules.select", operation="paused", back=back, page=page))
    if c.manager and any(r["status"] != "active" and c.can_target(r["channel_id"]) for r in found):
        batch.append(btn("批量恢复", "rules.select", operation="active", back=back, page=page))
    if batch:
        rows.append(batch)
    rows.append([btn("X 账号", "sources"), btn("频道", "channels"), btn("转发日志", "records")])
    return Page("\n".join(lines), rows)


def _filter(c: Console, data: dict) -> Page:
    field, back = data["field"], data["back"]
    filters = _filters(back)
    source = field == "x_source_id"
    name = "来源" if source else "频道"
    choices = {r[field]: "@" + clean(r["x_source_username"]) if source else _channel(r["channel_id"], r["channel_title"])
               for r in c.ws("GET", "/subscriptions")}
    items, nav = paginate(list(choices.items()), data.get("page", 0), "rules.filter",
                          field=field, back=back)
    rows = [[btn(title, "rules", **{**filters, field: key})] for key, title in items]
    return Page(f"按{name}筛选", rows + nav + [[btn("全部" + name, "rules", **{**filters, field: None}),
                                                btn("返回", "rules", **back)]])


def _detail(c: Console, data: dict) -> Page:
    rule = c.ws("GET", _path(data["rule_id"]))
    active = rule["status"] == "active"
    status = "运行中" if active else "已暂停"
    if rule.get("route_limited"):
        status += " · 超额，暂不接收新帖。普通账号只保留最早 3 条线路的名额，暂停仍占名额。"
    source_id, channel_id = rule["x_source_id"], rule["channel_id"]
    back = data.get("back", {})
    rows = []
    if c.manager and c.can_target(channel_id):
        rows.append([btn("编辑规则", "rules.edit", rule_id=rule["id"], back=back),
                     btn("历史预览", "rules.edit", rule_id=rule["id"], preview=True, back=back)])
    actions = []
    if active and _can_pause(c):
        actions.append(btn("暂停规则", "rules.confirm", operation="paused", targets=[_snapshot(rule)], back=back))
    if not active and c.manager and c.can_target(channel_id):
        actions.append(btn("恢复规则", "rules.confirm", operation="active", targets=[_snapshot(rule)], back=back))
    if c.manager:
        actions.append(btn("删除规则", "rules.confirm", operation="delete", targets=[_snapshot(rule)], back=back))
    if actions:
        rows.append(actions)
    rows += [[btn("X 账号", "sources.view", source_id=source_id),
              btn("频道", "channels.view", channel_id=channel_id)],
             [btn("转发日志", "records", source_id=source_id, channel_id=channel_id),
              btn("规则列表", "rules", **back)]]
    return Page(f"{_label(rule)}\n{status} · {_describe(rule)}", rows)


def _select(c: Console, data: dict) -> Page:
    op, back = data["operation"], data["back"]
    filters = _filters(back)
    targets = {r["id"]: r for r in data.get("targets", [])}
    rules = [r for r in c.ws("GET", "/subscriptions") if r["status"] != op and _matches(r, filters)
             and (op != "active" or c.can_target(r["channel_id"]))]
    state = {"operation": op, "back": back}
    page = data.get("page", 0)
    items, nav = paginate(rules, page, "rules.select", targets=list(targets.values()), **state)
    rows = []
    for r in items:
        picked = r["id"] in targets
        if not picked and len(targets) >= _LIMIT:
            continue
        changed = targets.copy()
        if picked:
            del changed[r["id"]]
        else:
            changed[r["id"]] = _snapshot(r)
        rows.append([btn(("✓ " if picked else "○ ") + _label(r), "rules.select", page=page,
                         targets=list(changed.values()), **state)])
    rows += nav
    if items or targets:
        merged = {**targets, **{r["id"]: _snapshot(r) for r in items if r["id"] not in targets}}
        controls = [btn("清空选择", "rules.select", page=page, **state)]
        if len(targets) < len(merged) <= _LIMIT:
            controls.insert(0, btn("全选本页", "rules.select", page=page, targets=list(merged.values()), **state))
        rows.append(controls)
    if targets and len(targets) <= _LIMIT:
        rows.append([btn("核对所选规则", "rules.confirm", targets=list(targets.values()),
                         page=page, batch=True, **state)])
    rows.append([btn("返回列表", "rules", **back)])
    label = "暂停" if op == "paused" else "恢复"
    return Page(f"批量{label} · 已选 {len(targets)} 条\n每次最多 {_LIMIT} 条，请点选后核对。", rows)


def _confirm(data: dict) -> Page:
    op, targets = data["operation"], data["targets"]
    label, warning = {
        "paused": ("暂停", "暂停期间处理的待发任务会跳过，恢复后不会补发。"),
        "active": ("恢复", "恢复后自动转发新帖，此前跳过的任务不会补发。"),
        "delete": ("删除", "删除后无法撤销，未发送的任务将跳过，已发消息会保留。"),
    }[op]
    lines = [f"确定{label}以下 {len(targets)} 条规则？", *map(_label, targets), warning]
    back = (btn("重新选择", "rules.select", **data) if data.get("batch") else
            btn("返回规则", "rules.view", rule_id=targets[0]["id"], back=data.get("back", {})))
    return Page("\n".join(lines), [[btn("确认" + label, "rules.apply", **data)], [back]])


def _apply(c: Console, data: dict) -> Page:
    op = data["operation"]
    done = {"paused": "已暂停", "active": "已恢复", "delete": "已删除"}[op]
    lines = ["规则处理结果"]
    for before in data["targets"]:
        try:
            path = _path(before["id"])
            if _snapshot(c.ws("GET", path)) != before:
                result = "已变化，跳过"
            elif op == "delete":
                c.ws("DELETE", path, params={"expected_updated_at": before["updated_at"]})
                result = done
            else:
                if op == "active":
                    c.require_target(before["channel_id"])
                current = c.ws("PATCH", path, {"status": op}, params={"expected_updated_at": before["updated_at"]})
                result = done if current["status"] == op else "请核对最新状态"
                if op == "active" and current.get("route_limited"):
                    result += "，线路超额，暂不接收新帖"
        except MenuError as error:
            result = clean(str(error), 78)
        lines.append(f"{_label(before)} · {result}")
    return Page("\n".join(lines), [[btn("查看规则列表", "rules", **data.get("back", {}))]])


def _source_ready(source: dict) -> bool:
    return source["source_status"] == "active" and source["workspace_status"] == "enabled"


def _new(c: Console, data: dict) -> Page:
    sources = [s for s in c.ws("GET", "/x-sources") if _source_ready(s)]
    channel_id = data.get("channel_id")
    back = data.get("back", _filters(data))
    if data.get("x_source_id"):
        source = next((s for s in sources if s["id"] == data["x_source_id"]), None)
        if not source:
            raise MenuError("这个账号尚未验证或已停用，请先到 X 账号检查。")
        draft = {"x_source_id": source["id"], "username": source["username"], "options": _preset("all"),
                 "channels": {}, "back": back, "from_home": data.get("from_home", False)}
        if c.guided and draft["from_home"]:
            return _quick_destination(c, draft, channel_id, data.get("page", 0))
        return _channels(c, {"draft": draft, "toggle": channel_id})
    from_home = data.get("from_home", False)
    if from_home:
        channels = {ch["id"]: ch["title"] for ch in c.ws("GET", "/channels")
                    if ch["status"] == "active" and ch["bot_can_post"] and c.can_target(ch["id"])}
        targets = set(channels) if not channel_id else set(channels) & {channel_id}
        if not targets:
            return Page("当前没有可以发帖的频道。请先绑定频道或恢复发布权限。",
                        [[btn("绑定频道", "connect"), btn("频道管理", "channels")]])
        if not sources:
            return Page("暂无可用的 X 账号。请检查账号状态，或添加其他账号。",
                        [[btn("检查 X 账号", "sources"), btn("添加 X 账号", "sources.add")]])
        used = {}
        for rule in c.ws("GET", "/subscriptions"):
            used.setdefault(rule["x_source_id"], set()).add(rule["channel_id"])
        sources = [s for s in sources if not targets.issubset(used.get(s["id"], set()))]
        if not sources:
            return Page("新建转发\n现有账号和频道已经配对。可以添加账号、绑定新频道，或修改已有规则。",
                        [[btn("添加 X 账号", "sources.add"), btn("绑定频道", "connect")],
                         [btn("转发规则", "rules")]])
    items, nav = paginate(sources, data.get("page", 0), "rules.new", channel_id=channel_id, back=back,
                          from_home=from_home)
    rows = [[btn("@" + clean(s["username"]), "rules.new", x_source_id=s["id"], channel_id=channel_id,
                 back=back, from_home=from_home)]
            for s in items]
    title = "新建规则 · 选择 X 账号" if sources else "请先添加并启用一个已验证的 X 账号。"
    if from_home:
        if channel_id:
            name = clean(channels[channel_id], 40)
            return Page(f"📤 转发到「{name}」\n选择 X 账号，确认后才会启用。",
                        rows + nav + [[btn("添加 X 账号", "sources.add", destination=channel_id, title=name)]])
        return Page("新建转发 · 选择 X 账号\n只列出还有频道可选的账号，保存前不会发帖。",
                    rows + nav + [[btn("添加 X 账号", "sources.add"), btn("绑定频道", "connect")]])
    return Page(title, rows + nav + [[btn("管理 X 账号", "sources"), btn("返回规则", "rules", **back)]])


def _quick_destination(c: Console, draft: dict, target: str | None, page: int) -> Page:
    choices = _available(c, draft["x_source_id"])
    if target and target not in choices:
        return Page("该频道已配置或无法发帖，请重新核对转发方向。",
                    [[btn("转发规则", "rules"), btn("频道管理", "channels")]])
    if not choices:
        return Page("这个账号已有转发规则，或暂无可发帖的频道。",
                    [[btn("转发规则", "rules"), btn("绑定频道", "connect")]])
    if target or len(choices) == 1:
        key = target or next(iter(choices))
        return _review({**draft, "channels": {key: choices[key]}}, c.admin)
    params = {"from_home": True, "x_source_id": draft["x_source_id"]}
    shown, nav = paginate(list(choices.items()), page, "rules.new", **params)
    rows = [[btn("📡 " + _channel(k, title), "rules.new", channel_id=k, **params)] for k, title in shown]
    return Page(f"📤 @{clean(draft['username'])} → 选择接收频道",
                rows + nav + [[btn("绑定频道", "connect"), btn("另选账号", "rules.new", from_home=True)]])


def _available(c: Console, source_id: str) -> dict:
    used = {r["channel_id"] for r in c.ws("GET", "/subscriptions") if r["x_source_id"] == source_id}
    return {ch["id"]: ch["title"] for ch in c.ws("GET", "/channels")
            if ch["status"] == "active" and ch["bot_can_post"] and ch["id"] not in used and c.can_target(ch["id"])}


def _channel(key: str, title: str) -> str:
    return f"{clean(key[:8], 8)} · {clean(title, 32)}"


def _channels(c: Console, data: dict) -> Page:
    draft, page = data["draft"], data.get("page", 0)
    choices = _available(c, draft["x_source_id"])
    picked = dict(draft["channels"])
    lines = [f"@{clean(draft['username'])} · 选择频道（可多选）",
             "仅显示允许发帖且尚未配置此来源的频道。"]
    if not c.admin:
        lines.append("最多 3 条线路，每个频道占 1 条。暂停保留名额，删除后可换绑。")
    key = data.get("toggle")
    if key in picked:
        del picked[key]
    elif key and key not in choices:
        lines.append("指定频道不可用或已有规则，请核对频道和规则列表。")
    elif key and not c.admin and len(picked) >= 3:
        lines.append("一次最多选择 3 个频道。")
    elif key and len(picked) >= _LIMIT:
        lines.append(f"一次最多选择 {_LIMIT} 个频道。")
    elif key:
        picked[key] = choices[key]
    if any(choices.get(k) != title for k, title in picked.items()):
        raise MenuError(_STALE)
    draft = {**draft, "channels": picked}
    items, nav = paginate(list(choices.items()), page, "rules.channels", draft=draft)
    rows = [[btn(("✓ " if k in picked else "○ ") + _channel(k, title), "rules.channels",
                 draft=draft, toggle=k, page=page)] for k, title in items]
    if not choices:
        lines.append("没有可选频道。可先绑定频道，或在列表中编辑已有规则。")
    rows += nav
    if picked:
        rows.append([btn(f"已选 {len(picked)} 个 · 设置转发内容", "rules.editor", draft=draft)])
    back = draft.get("back", {})
    rows += [[btn("另选账号", "rules.new", back=back, channel_id=back.get("channel_id"),
                  from_home=draft.get("from_home", False)),
              btn("管理频道", "channels")], [btn("返回规则", "rules", **back)]]
    return Page("\n".join(lines), rows)


def _summary(draft: dict) -> str:
    destinations = "、".join(_channel(k, title) for k, title in draft["channels"].items())
    return f"@{clean(draft['username'])} → {destinations}\n{_describe(draft['options'])}"


def _editor(draft: dict) -> Page:
    options = draft["options"]
    title = "编辑规则" if "original" in draft else "新建规则"
    lines = [title + " · 未保存", _summary(draft), "",
             "前两排预设会重置下方选项。✓ 表示已选。",
             "照片和视频都勾选时，两者必须同时出现。动图不算照片或视频。"]
    presets = [btn(label, "rules.editor", draft={**draft, "options": _preset(name)})
               for label, name in _PRESETS]
    switches = [btn(("✓ " if options[key] else "○ ") + label, "rules.editor",
                    draft={**draft, "options": {**options, key: not options[key]}})
                for key, label in _OPTIONS]
    rows = [presets[:2], presets[2:], switches[:2], switches[2:4], switches[4:6], switches[6:]]
    if any(options[key] for key, _ in _TYPES):
        rows.append([btn("历史预览", "rules.samples", draft=draft),
                     btn("核对并保存", "rules.review", draft=draft)])
    if "original" in draft:
        rows.append([btn("放弃编辑", "rules.view", rule_id=draft["original"]["id"],
                         back=draft.get("back", {}))])
    else:
        rows.append([btn("重选频道", "rules.channels", draft=draft),
                     btn("放弃新建", "rules", **draft.get("back", {}))])
    return Page("\n".join(lines), rows)


def _review(draft: dict, platform_admin: bool) -> Page:
    if "original" in draft:
        warning = "保存后只改变转发内容，运行或暂停状态保持不变。"
        label = "确认保存"
    else:
        warning = "每个频道会创建一条独立规则并立即运行，符合条件的新帖会自动发布。"
        if not platform_admin:
            warning += "\n跨空间共 3 条线路，每 5 分钟可换绑一次。\n同一账号跨频道每 5 分钟转发一帖，其余排队。"
        label = "确认创建并运行"
    return Page(f"{_summary(draft)}\n\n{warning}", [[btn(label, "rules.save", draft=draft)],
                                                   [btn("继续编辑", "rules.editor", draft=draft)]])


def _rule_draft(draft: dict) -> dict:
    return {"x_source_id": draft["x_source_id"], **draft["options"]}


def _save(c: Console, draft: dict) -> Page:
    before = draft.get("original")
    if before:
        path = _path(before["id"])
        if _snapshot(c.ws("GET", path)) != before:
            raise MenuError(_STALE)
        changed = {k: v for k, v in draft["options"].items() if v != before[k]}
        if changed:
            c.require_target(before["channel_id"])
            c.ws("PATCH", path, changed, params={"expected_updated_at": before["updated_at"]})
        return Page(("已保存" if changed else "配置没有变化") + " · " + _label(before),
                    [[btn("查看规则", "rules.view", rule_id=before["id"], back=draft.get("back", {})),
                      btn("规则列表", "rules", **draft.get("back", {}))]])
    sources = c.ws("GET", "/x-sources")
    if not any(s["id"] == draft["x_source_id"] and s["username"] == draft["username"] and _source_ready(s)
               for s in sources):
        raise MenuError(_STALE)
    choices = _available(c, draft["x_source_id"])
    lines = [f"@{clean(draft['username'])} · 创建结果"]
    for key, title in draft["channels"].items():
        if choices.get(key) != title:
            result = "频道已变化或已有规则，跳过"
        else:
            try:
                c.require_target(key)
                saved = c.ws("POST", "/subscriptions", {**_rule_draft(draft), "channel_id": key})
                result = "已创建并运行" if saved["status"] == "active" else "请核对状态"
            except MenuError as error:
                result = clean(str(error), 78)
        lines.append(f"{_channel(key, title)} · {result}")
    return Page("\n".join(lines), [[btn("核对该账号的规则", "rules", x_source_id=draft["x_source_id"])]])


def _samples(c: Console, data: dict) -> Page:
    draft = data["draft"]
    channels = draft["channels"]
    back = btn("继续编辑", "rules.editor", draft=draft)
    if len(channels) > 1 and "channel_id" not in data:
        rows = [[btn(_channel(k, title), "rules.samples", draft=draft, channel_id=k)]
                for k, title in channels.items()]
        return Page("选择预览频道，各频道的排版可能不同。", rows + [[back]])
    key = data.get("channel_id") or next(iter(channels))
    context = {"draft": draft, "channel_id": key}
    params = {"source_id": draft["x_source_id"], "limit": 6}
    if data.get("cursor"):
        params["cursor"] = data["cursor"]
    try:
        result = c.ws("GET", "/deliveries/page", params=params)
    except MenuError as error:
        detail = "" if str(error) == UNCONFIRMED else clean(str(error), 160) + "\n"
        return Page(f"{detail}历史样本暂时不可用，草稿仍保留。", [[back]])
    rows = []
    for item in result["items"]:
        if item["x_source_id"] != draft["x_source_id"]:
            continue
        sample = clean(item.get("post_text"), 30) or "媒体帖"
        label = f"{sample} · {clean(item['x_post_id'], 22)}"
        pending = item["status"] == "uncertain" and item["channel_id"] == key
        rows.append([btn(label, "rules.preview", delivery_id=item["id"], pending=pending,
                         cursor=data.get("cursor"), **context)])
    title = f"@{clean(draft['username'])} → {_channel(key, channels[key])}\n"
    title += ("选择历史帖子预览，不会发送。" if rows else "暂无历史帖子，首次投递后可再来预览。")
    if result.get("next_cursor"):
        rows.append([btn("更早的帖子", "rules.samples", cursor=result["next_cursor"], **context)])
    if data.get("cursor"):
        rows.append([btn("回到最新", "rules.samples", **context)])
    if len(channels) > 1:
        rows.append([btn("更换预览频道", "rules.samples", draft=draft)])
    return Page(title, rows + [[back]])


def _preview(c: Console, data: dict) -> Page:
    draft, key = data["draft"], data["channel_id"]
    payload = {**_rule_draft(draft), "channel_id": key, "sample_delivery_id": data["delivery_id"]}
    back = [btn("更换样本", "rules.samples", draft=draft, channel_id=key, cursor=data.get("cursor")),
            btn("继续编辑", "rules.editor", draft=draft)]
    try:
        result = c.ws("POST", "/subscriptions/preview", payload)
    except MenuError as error:
        # Preview is a read-only POST. A transport error cannot mean a possible send.
        reason = "预览暂时不可用。" if str(error) == UNCONFIRMED else clean(str(error), 160)
        return Page(f"{reason}\n未发送，草稿仍保留。", [back])
    lines = [f"仅预览 · {_channel(key, draft['channels'][key])} · 未发送"]
    rows = []
    if not result["matched"]:
        reason = {"image_required": "没有照片", "video_required": "没有视频",
                  "post_type_filtered": "未选中这种帖子类型"}
        lines.append("将被过滤 · " + reason.get(result["reason"], "不符合条件"))
    else:
        layout = "自动合并" if result["template_layout"] == "auto" else "正文优先"
        lines.append(f"符合规则 · {layout} · 发送时可能跳过不可用的媒体")
        names = {"text": "正文", "album": "媒体组", "photo": "照片", "video": "视频",
                 "animation": "动图", "animated_gif": "动图"}
        parts = []
        for index, message in enumerate(result["messages"], 1):
            label = names.get(message["kind"], "消息")
            if message["kind"] == "album":
                label += " · " + "、".join(names.get(k, "附件") for k in message["media_types"])
            if message.get("original_link"):
                label += " · 附原帖链接"
            body = message.get("text") or ""
            for excerpt in preview_parts(body, 2400):
                parts.append(f"第 {index} 条 · {label}\n{excerpt}")
        state = {k: v for k, v in data.items() if k != "page"}
        items, nav = paginate(parts, data.get("page", 0), "rules.preview", size=1, **state)
        if len(parts) > 1:
            lines.append(f"预览第 {data.get('page', 0) + 1}/{len(parts)} 页")
        lines.extend(items)
        rows += nav
        if data.get("pending"):
            lines.append("此帖在这个频道仍待核对，暂不能试发。")
        else:
            rows.append([btn("预览试发", "trial", channel_id=key, delivery_id=data["delivery_id"],
                             rule_draft=_rule_draft(draft), editor=draft)])
    url = result.get("post_url") or ""
    if re.fullmatch(r"https://x\.com/(?:[A-Za-z0-9_]{1,15}|i/web)/status/[0-9]{1,32}", url):
        lines.append("原帖 " + url)
    rows.append(back)
    return Page("\n".join(lines), rows)


def render(c: Console, action: str, data: dict, text: str | None) -> Page:
    if action == "rules":
        return _list(c, data)
    if action == "rules.filter":
        return _filter(c, data)
    if action == "rules.search":
        query = (text or "").strip()
        if not 1 <= len(query) <= 40:
            hint = "请输入账号、频道名称或内容类型（最多 40 字），请勿发送密钥。"
            if text is not None:
                hint = "请重新发送 1 至 40 个字的搜索词。"
            return Page(hint, [[btn("返回列表", "rules", **data["back"])]], prompt=btn("", action, **data))
        return _list(c, {**_filters(data["back"]), "query": clean(query, 40)})
    if action == "rules.view":
        return _detail(c, data)
    if action in ("rules.select", "rules.confirm", "rules.apply"):
        if not (c.manager or (_can_pause(c) and data["operation"] == "paused")):
            raise MenuError("当前角色无权执行此操作。")
        if action == "rules.select":
            return _select(c, data)
        if not 1 <= len(data["targets"]) <= _LIMIT:
            raise MenuError(f"每次请选择 1 至 {_LIMIT} 条规则。")
        return _confirm(data) if action == "rules.confirm" else _apply(c, data)
    if not c.manager:
        raise MenuError("仅空间所有者和管理员可以管理或预览规则。")
    if action == "rules.new":
        return _new(c, data)
    if action == "rules.channels":
        return _channels(c, data)
    if action == "rules.edit":
        r = c.ws("GET", _path(data["rule_id"]))
        draft = {"x_source_id": r["x_source_id"], "username": r["x_source_username"],
                 "channels": {r["channel_id"]: r["channel_title"]}, "original": _snapshot(r),
                 "options": {k: r[k] for k, _ in _OPTIONS}, "back": data.get("back", {})}
        return _samples(c, {"draft": draft}) if data.get("preview") else _editor(draft)
    if action == "rules.editor":
        return _editor(data["draft"])
    if action in ("rules.samples", "rules.preview", "rules.review", "rules.save"):
        draft = data["draft"]
        if not 1 <= len(draft["channels"]) <= _LIMIT or not any(draft["options"][k] for k, _ in _TYPES):
            raise MenuError("请至少选择一个频道和一种帖子类型。")
        if action == "rules.samples":
            return _samples(c, data)
        if action == "rules.preview":
            return _preview(c, data)
        return _review(draft, c.admin) if action == "rules.review" else _save(c, draft)
    raise MenuError("请重新打开转发规则。")

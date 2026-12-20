"""Private Bot menus for workspace sources, channels and notification preferences."""
from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apps.api.app.api.resources import XSourceCreate

from .console_ui import Console, MenuError, Page, btn, clean, paginate


_CHANGED = "资料或权限已变化，请从列表重新打开并核对。"
_CANCEL = ("将暂停相关规则，永久跳过排队任务，保留历史记录。"
           "已开始处理的消息仍可能发出，结果不确定时请到频道核对。")
_LOOKUP = "将查询公开账号信息。使用付费接口的空间可能产生费用。"


def _resource_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,36}", value):
        raise MenuError("无法识别目标，请从列表重新选择。")
    return value


def _date(value: str | None, zone: str) -> str:
    if not value:
        return "暂无"
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M")
    except (ValueError, ZoneInfoNotFoundError, OverflowError):
        return "时间待核对"


def _source_status(item: dict) -> str:
    if item["source_status"] != "active":
        return {"pending_verification": "待验证", "invalid": "账号无效",
                "disabled": "平台停用"}.get(item["source_status"], "待核对")
    if item["workspace_status"] != "enabled":
        return "已停用"
    return "采集异常" if item.get("collection_issue") else "可用"


def _channel_status(item: dict) -> str:
    if item["status"] == "active":
        return "可发布" if item["bot_can_post"] else "无发布权限"
    return {"pending_verification": "待绑定", "permission_lost": "权限丢失",
            "disabled": "已解绑"}.get(item["status"], "待核对")


def _list(c: Console, root: str, data: dict, text: str | None) -> Page:
    channels = root == "channels"
    title = "Telegram 频道" if channels else "X 账号"
    status = _channel_status if channels else _source_status
    ready = "可发布" if channels else "可用"
    query = data.get("query", "")
    if text is not None:
        query = text.strip().removeprefix("@")
        if not re.fullmatch(r"[\w .·-]{1,32}", query):
            raise MenuError("请用 1 至 32 个字搜索名称或用户名，不要发送密码或密钥。")
    mode = data.get("mode", "全部")
    items = c.ws("GET", "/channels" if channels else "/x-sources")
    matches = []
    for item in items:
        state = status(item)
        category = state if state == ready or (channels and state == "已解绑") else "待处理"
        name = item["title" if channels else "display_name"]
        if mode not in ("全部", category) or query.casefold() not in f"{name} {item['username'] or ''}".casefold():
            continue
        matches.append(item)
    back = {"mode": mode, "query": query, "page": data.get("page", 0)}
    shown, nav = paginate(matches, action=root, **back)
    rows = []
    if c.manager:
        rows.append([btn("绑定频道", "connect") if channels else btn("添加 X 账号", "sources.add", back=back)])
    modes = ["全部", ready, "待处理"] + (["已解绑"] if channels else [])
    rows.append([btn(m, root, mode=m, query=query) for m in modes])
    tools = [btn("搜索", root + ".search", **back)]
    if query or mode != "全部":
        tools.append(btn("清除筛选", root))
    rows.append(tools)
    for item in shown:
        label = _channel_label(item, limit=17) if channels else "@" + clean(item["username"], 15)
        target = {"channel_id" if channels else "source_id": item["id"]}
        rows.append([btn(f"{label} · {status(item)}", root + ".view", **target, back=back)])
    summary = f"{title} · {mode} · {len(matches)} / {len(items)}"
    if not items:
        summary += "\n" + ("请先把机器人设为频道管理员，并授予发布消息权限。" if channels
                             else "添加公开 X 账号后，在「转发规则」中选择目标频道。")
    elif not matches:
        summary += "\n未找到匹配项，请换个关键词或清除筛选。"
    return Page(summary, rows + nav)


def _add_source(c: Console, action: str, data: dict, text: str | None) -> Page:
    origin = data.get("back", {})
    back = btn("返回列表", "sources", **origin)
    target = data.get("destination")
    prompt = btn("", "sources.enter", back=origin, destination=target)
    if action == "sources.add":
        title = f"📤 转发到「{clean(data['title'], 40)}」\n" if target else ""
        return Page(title + "请发送一个公开 X 账号的 @用户名 或主页链接。请勿发送密码或密钥。",
                    [[back]], prompt=prompt)
    try:
        username = XSourceCreate(username=text if action == "sources.enter" else data.get("username")).username
    except ValueError:
        return Page("请发送 1 至 15 位英文字母、数字或下划线组成的用户名，"
                    "也可以发 X 账号主页链接。帖子链接不能用来添加账号。",
                    [[back]], prompt=prompt)
    existing = next((s for s in c.ws("GET", "/x-sources") if s["username"].lower() == username), None)
    if existing:
        if c.guided and _source_status(existing) == "可用":
            return _start_forward(c, existing, target)
        return _source_page(c, existing, "这个账号已在当前空间。", origin)
    if action == "sources.enter":
        return Page(f"添加 @{username}？\n{_LOOKUP}\n添加后还需要设置转发规则。",
                    [[btn("确认添加", "sources.create", username=username, back=origin, destination=target)], [back]])
    item = c.ws("POST", "/x-sources", {"username": username})
    if c.guided and _source_status(item) == "可用":
        return _start_forward(c, item, target)
    return _source_page(c, item, "已添加。请选择转发规则和目标频道。", origin)


def _start_forward(c: Console, item: dict, target: str | None) -> Page:
    from . import rules
    return rules.render(c, "rules.new", {"x_source_id": item["id"], "channel_id": target, "from_home": True}, None)


def _source_revision(item: dict) -> str:
    fields = ("id", "username", "x_user_id", "source_status", "workspace_status")
    values = [item.get(key) for key in fields]
    # SQLite returns naive UTC on a later read, but the mutation response has a timezone.
    for key in ("created_at", "updated_at"):
        if item.get(key):
            stamp = datetime.fromisoformat(item[key])
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            values.append(stamp.astimezone(timezone.utc).isoformat())
    return sha256(repr(values).encode()).hexdigest()


def _source_page(c: Console, item: dict, notice: str = "", back: dict | None = None) -> Page:
    source_id = item["id"]
    name = "@" + clean(item["username"], 15)
    enabled = item["workspace_status"] == "enabled"
    lines = [notice, f"{name} · {clean(item['display_name'])}", _source_status(item)]
    if issue := item.get("collection_issue"):
        lines.append({
            "history_gap": "来源只返回了部分历史，请检查备用来源能否补全。",
            "backfill": "还有较早的帖子待补采，下一轮会继续。",
            "source_unavailable": "暂时读不到帖子，请检查账号和备用来源。",
            "rate_limited": "来源暂时限制访问频率，系统会稍后再试。",
            "storage_error": "部分内容尚未保存，请联系管理员检查数据库。",
        }.get(issue, "采集遇到问题，请检查空间诊断。"))
        if item.get("collection_issue_since"):
            lines.append("开始时间 " + _date(item["collection_issue_since"], c.space["timezone"])
                         + " " + clean(c.space["timezone"]))
    rows = [[btn("转发规则", "rules", x_source_id=source_id), btn("转发日志", "records", source_id=source_id)]]
    if c.manager:
        state = {"source_id": source_id, "revision": _source_revision(item), "back": back or {}}
        if enabled and item["source_status"] == "active":
            rows.insert(0, [btn("新建规则", "rules.new", x_source_id=source_id)])
        if item["source_status"] != "disabled":
            rows.append([btn("重新验证", "sources.verify", **state),
                         btn("停用" if enabled else "启用", "sources.toggle", **state)])
        rows.append([btn("取消关注", "sources.unfollow", **state)])
    rows.append([btn("返回账号列表", "sources", **(back or {}))])
    return Page("\n".join(filter(None, lines)), rows)


def _source(c: Console, action: str, data: dict) -> Page:
    source_id = _resource_id(data.get("source_id"))
    back = data.get("back", {})
    path = f"/x-sources/{source_id}"
    item = c.ws("GET", path)
    if action == "sources.view":
        return _source_page(c, item, back=back)
    if data.get("revision") != _source_revision(item):
        raise MenuError(_CHANGED)
    enable = item["workspace_status"] != "enabled"
    label, warning = {
        "sources.verify": ("重新验证", _LOOKUP),
        "sources.toggle": ("启用", "原先暂停的规则需要手动恢复。") if enable else
                          ("停用", "当前空间的相关规则将暂停，重新启用后需手动恢复。"),
        "sources.unfollow": ("取消关注", _CANCEL),
    }[action]
    name = "@" + clean(item["username"], 15)
    if data.get("confirmed") is not True:
        return Page(f"{label} {name}？\n{warning}", [
            [btn("确认" + label, action, **{**data, "confirmed": True})],
            [btn("返回账号", "sources.view", source_id=source_id, back=back)]])
    if action == "sources.unfollow":
        result = c.ws("POST", path + "/unfollow", {"confirmed": True}, params={"expected_updated_at": item["updated_at"]})
        return _removed(f"已取消关注 {name}", result, "sources", back, source_id=source_id)
    if action == "sources.verify":
        return _source_page(c, c.ws("POST", path + "/verify"), "已重新验证。", back)
    updated = c.ws("PATCH", path, {"enabled": enable}, params={"expected_updated_at": item["updated_at"]})
    return _source_page(c, updated, "已启用，暂停的规则需要手动恢复。" if enable else "已停用，相关规则已暂停。", back)


def _removed(message: str, result: dict, root: str, back: dict, **context) -> Page:
    return Page(f"{message}。\n已暂停 {result['paused_subscriptions']} 条规则，"
                f"取消 {result['skipped_deliveries']} 条排队任务。",
                [[btn("返回列表", root, **back), btn("转发日志", "records", **context)]])


def _channel_label(item: dict, limit: int = 36) -> str:
    suffix = "@" + clean(item["username"], 32) if item["username"] else item["id"][:8]
    return f"{clean(item['title'], limit)} · {suffix}"


def _layout(value: str | None) -> str:
    return {None: "跟随空间", "auto": "自动排版", "text_first": "正文优先"}[value]


def _audience(ids: list | None) -> str:
    if ids is None:
        return "所有符合条件的管理员（含今后新增）"
    return f"指定 {len(ids)} 人" if ids else "不通知频道管理员"


def _channel_state(details: dict, back: dict | None) -> dict:
    item = details["channel"]
    # Never carry a complete channel or its delivery history between clicks.
    options = sorted((o["user_id"], o["username"], o["first_name"]) for o in details["alert_recipient_options"])
    revision = sha256(repr((item, options)).encode()).hexdigest()
    return {"channel_id": item["id"], "revision": revision, "back": back or {}}


def _channel_page(c: Console, details: dict, back: dict | None = None) -> Page:
    item = details["channel"]
    zone = item["timezone"]
    channel_id = item["id"]
    state = _channel_state(details, back)
    status = _channel_status(item)
    lines = [
        _channel_label(item), f"{status} · 连续失败 {details['consecutive_failures']} 次",
        f"启用规则 {details['active_subscription_count']} / {details['subscription_count']}",
        f"消息模板 · {_layout(item['template_layout'])}",
        f"频道时区 · {clean(zone, 64)}", "最近成功发送 " + _date(details["last_sent_at"], zone),
        "上次权限检查 " + _date(item["last_permission_checked_at"], zone),
    ]
    if item.get("disconnected_at"):
        lines.append("上次解绑 " + _date(item["disconnected_at"], zone))
    rows = [[btn("转发规则", "rules", channel_id=channel_id), btn("转发日志", "records", channel_id=channel_id)]]
    if c.manager and status == "可发布" and c.can_target(channel_id):
        actions = [btn("新建规则", "rules.new", channel_id=channel_id)]
        if details["can_manage"]:
            actions.append(btn("试发", "trial", channel_id=channel_id))
        rows.append(actions)
    if c.manager and details["can_manage"]:
        lines.append("告警接收人 · " + _audience(item["alert_recipient_user_ids"]))
        rows += [[btn("频道时区", "channels.zone", **state), btn("消息模板", "channels.layout", **state)],
                 [btn("告警接收人", "channels.alerts", **state)]]
        if item["status"] != "disabled":
            rows.append([btn("解除绑定", "channels.disconnect", **state)])
    if c.manager and (not details["can_manage"] or status != "可发布"):
        lines.append("请授予机器人发布权限，并通过绑定验证你的频道管理员身份。")
        rows.append([btn("重新绑定并验证", "connect")])
    if c.manager and details.get("can_remove"):
        rows.append([btn("移除频道记录", "channels.remove", **state)])
    labels = {"queued": "排队中", "processing": "处理中", "sent": "已发送",
              "failed": "失败", "skipped": "已跳过", "uncertain": "待核对"}
    for delivery in details["recent_deliveries"][:5]:
        summary = f"{labels.get(delivery['status'], '待核对')} · @{clean(delivery['x_source_username'], 15)}"
        rows.append([btn(f"{summary} · {clean(delivery['post_text'], 15)}", "records",
                         delivery_id=delivery["id"], back={"channel_id": channel_id})])
    rows.append([btn("返回频道列表", "channels", **(back or {}))])
    return Page("\n".join(lines), rows)


def _recipients(details: dict, data: dict, state: dict) -> Page:
    item = details["channel"]
    options = sorted(details["alert_recipient_options"], key=lambda o: o["user_id"])
    eligible = {o["user_id"] for o in options}
    previous = item["alert_recipient_user_ids"]
    chosen = set(data.get("selected", previous or [])) & eligible
    full = False
    if toggle := data.get("toggle"):
        if toggle not in eligible:
            raise MenuError(_CHANGED)
        full = toggle not in chosen and len(chosen) >= 100
        if not full:
            chosen.symmetric_difference_update({toggle})
    draft = {**state, "selected": sorted(chosen)}
    shown, nav = paginate(options, data.get("page", 0), "channels.alerts", **draft)
    lines = [_channel_label(item), "当前设置 · " + _audience(previous),
             "仅列出同时有空间和频道管理权限的接收人。平台全局告警另行设置。"]
    rows = [[btn("通知全部", "channels.audience", **state, selected=None),
             btn("关闭频道告警", "channels.audience", **state, selected=[])]]
    if set(previous or []) - eligible:
        lines.append("旧名单中有人已失去资格，保存后会移除。")
    if full:
        lines.append("最多指定 100 人。请先取消一项，或直接选「通知全部」。")
    if options:
        lines.append(f"或勾选固定名单，已选 {len(chosen)} 人，尚未保存。")
    else:
        lines.append("暂无合格接收人。管理员可先在私聊中绑定验证频道。")
    for option in shown:
        uid = option["user_id"]
        marker = "✓" if uid in chosen else "○"
        suffix = "@" + clean(option["username"], 24) if option["username"] else uid[:8]
        label = f"{marker} {clean(option['first_name'], 16)} · {suffix}"
        rows.append([btn(label, "channels.alerts", **draft, toggle=uid, page=data.get("page", 0))])
    rows += nav
    if chosen:
        rows.append([btn("核对指定名单", "channels.audience", **draft)])
    rows.append([btn("返回频道", "channels.view", channel_id=item["id"], back=state["back"])])
    return Page("\n".join(lines), rows)


def _setting(details: dict, action: str, data: dict, text: str | None) -> tuple[dict, str]:
    if action == "channels.timezone":
        zone = (text if text is not None else data.get("zone", "")).strip()
        try:
            if not re.fullmatch(r"[a-zA-Z0-9_+/-]{1,64}", zone):
                raise ValueError
            ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError):
            raise MenuError("找不到该时区，请选择预设或输入 Asia/Shanghai 这样的时区名称。") from None
        return {"timezone": zone}, f"将频道时区改为 {zone}？只影响时间显示。"
    if action == "channels.template":
        layout = data["layout"]
        return {"template_layout": layout}, f"将消息模板改为「{_layout(layout)}」？仅影响新任务。"
    chosen = data["selected"]
    summary = "将频道告警设为「" + _audience(chosen) + "」？"
    if chosen:
        options = {o["user_id"]: o for o in details["alert_recipient_options"]}
        if len(chosen) > 100 or not set(chosen).issubset(options):
            raise MenuError(_CHANGED)
        names = []
        for uid in chosen:
            person = options[uid]
            if person["username"] and len(chosen) <= 60:
                names.append(clean(person["first_name"], 10) + " · @" + clean(person["username"], 32))
            else:
                names.append(clean(person["first_name"], 10) + " · " + uid[:8])
        summary += "\n" + "\n".join(names)
    return {"alert_recipient_user_ids": chosen}, summary


def _channel(c: Console, action: str, data: dict, text: str | None) -> Page:
    channel_id = _resource_id(data.get("channel_id"))
    path = f"/channels/{channel_id}"
    details = c.ws("GET", path + "/details")
    if action == "channels.view":
        return _channel_page(c, details, data.get("back"))
    item = details["channel"]
    state = _channel_state(details, data.get("back"))
    if state["revision"] != data.get("revision"):
        raise MenuError(_CHANGED)
    if not details["can_manage"] and not (action == "channels.remove" and item["status"] == "pending_verification"):
        raise MenuError("请先绑定频道，验证你的频道管理员身份。")
    name = _channel_label(item)
    back = btn("返回频道", "channels.view", channel_id=channel_id, back=state["back"])
    if action == "channels.alerts":
        return _recipients(details, data, state)
    if action == "channels.zone":
        return Page(f"{name}\n当前时区 {clean(item['timezone'], 64)}。选一个时区或输入其他城市时区，如 Europe/London。",
                    [[btn("上海", "channels.timezone", **state, zone="Asia/Shanghai"),
                      btn("UTC", "channels.timezone", **state, zone="UTC")], [back]],
                    prompt=btn("", "channels.timezone", **state))
    if action == "channels.layout":
        return Page(f"{name}\n当前模板 · {_layout(item['template_layout'])}",
                    [[btn(_layout(value), "channels.template", **state, layout=value)]
                     for value in (None, "auto", "text_first")] + [[back]])
    if action in {"channels.disconnect", "channels.remove"}:
        remove = action == "channels.remove"
        if (remove and not details.get("can_remove")) or (not remove and item["status"] == "disabled"):
            raise MenuError(_CHANGED)
        label = "移除频道记录" if remove else "解除绑定"
        warning = "仅从当前空间移除记录，Telegram 频道会保留。该操作无法撤销。" if remove else _CANCEL
        if data.get("confirmed") is not True:
            return Page(f"{name}\n确认{label}？{warning}", [
                [btn("确认" + label, action, **state, confirmed=True)], [back]])
        if remove:
            c.ws("DELETE", path, params={"expected_updated_at": item["updated_at"]})
            return Page(f"已移除频道记录 · {name}", [[btn("频道列表", "channels", **state["back"])]])
        result = c.ws("POST", path + "/disconnect", {"confirmed": True}, params={"expected_updated_at": item["updated_at"]})
        return _removed(f"已解除绑定 · {name}", result, "channels", state["back"], channel_id=channel_id)
    patch, summary = _setting(details, action, data, text)
    if data.get("confirmed") is not True:
        choice = {**data, "confirmed": True}
        if "timezone" in patch:
            choice["zone"] = patch["timezone"]
        return Page(f"{name}\n{summary}", [[btn("确认保存", action, **choice)], [back]])
    c.ws("PATCH", path, patch, params={"expected_updated_at": item["updated_at"]})
    return Page(f"频道设置已保存 · {name}", [[back]])


def render(c: Console, action: str, data: dict, text: str | None) -> Page:
    root = action.partition(".")[0]
    if root not in {"channels", "sources"}:
        raise MenuError("请重新选择功能。")
    if action == root + ".search":
        return Page("请发送名称或用户名中的一部分，最多 32 个字。请勿发送密码或密钥。",
                    [[btn("返回列表", root, **data)]],
                    prompt=btn("", root, mode=data.get("mode", "全部")))
    if action == root:
        return _list(c, root, data, text)
    if action != root + ".view" and not c.manager:
        raise MenuError("请联系空间所有者或管理员操作。")
    if action in {"sources.add", "sources.enter", "sources.create"}:
        return _add_source(c, action, data, text)
    if action in {"sources.view", "sources.toggle", "sources.verify", "sources.unfollow"}:
        return _source(c, action, data)
    if action in {"channels.view", "channels.disconnect", "channels.remove", "channels.zone", "channels.layout",
                  "channels.timezone", "channels.template", "channels.alerts", "channels.audience"}:
        return _channel(c, action, data, text)
    raise MenuError("请重新选择功能。")

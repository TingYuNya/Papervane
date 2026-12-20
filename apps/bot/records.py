"""Workspace delivery history, manual reconciliation and private trial previews."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import re
from zoneinfo import ZoneInfo

from apps.worker.sender import split_text

from .console_ui import Console, MenuError, Page, btn, clean, paginate


STATUS = {
    "uncertain": "待核对", "failed": "失败", "skipped": "已跳过",
    "queued": "排队中", "processing": "处理中", "sent": "已发送",
    "prepared": "待确认", "sending": "发送中", "expired": "已过期",
}
MEDIA = {"photo": "图片", "video": "视频", "animation": "动图", "animated_gif": "动图"}
LOG_STATES = {"sent": "成功", "failed": "失败", "skipped": "跳过", "uncertain": "待核对",
              "queued": "排队中", "processing": "处理中"}
FILTERS = ("channel_id", "source_id", "updated_day", "status", "search")
TRIAL_FIELDS = ("channel_id", "delivery_id", "rule_draft")
STALE = "记录或权限已变化，请重新打开记录并核对频道。"


def _id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", value) or value == "page":
        raise MenuError("记录编号无效，请从列表重新选择。")
    return value


def _timestamp(value: str) -> datetime:
    stamp = datetime.fromisoformat(value)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _when(c: Console, value: str) -> str:
    return _timestamp(value).astimezone(ZoneInfo(c.space["timezone"])).strftime("%Y-%m-%d %H:%M:%S")


def _channel(item: dict) -> str:
    title = clean(item.get("channel_title") or item.get("title"), 36)
    name = item.get("channel_username") or item.get("username")
    identifier = "@" + clean(name, 32) if name else _id(item.get("channel_id") or item["id"])[:8]
    return f"{identifier} · {title}"


def _links(item: dict) -> list[str]:
    post = item.get("x_post_url") or item.get("post_url") or ""
    message = item.get("telegram_message_url") or ""
    lines = []
    if re.fullmatch(r"https://x\.com/(?:[A-Za-z0-9_]{1,15}|i/web)/status/[0-9]{1,32}", post):
        lines.append("原帖 " + post)
    if re.fullmatch(r"https://t\.me/(?:[A-Za-z0-9_]{1,32}|c/[0-9]{1,20})/[0-9]{1,20}", message):
        lines.append("频道消息 " + message)
    return lines


def _media(types) -> str:
    counts = Counter(MEDIA.get(kind, "其他附件") for kind in types)
    return "、".join(f"{name} × {count}" for name, count in counts.items()) or "无附件"


def preview_parts(value: str, units: int) -> tuple[str, ...]:
    # Preserve layout and joined emoji while removing direction overrides and control bytes.
    value = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]", "", value)
    return split_text(value, units) or ("",)


def _body(value: str, part: int, rows: list, action: str, data: dict) -> str:
    parts = preview_parts(value, 2000)
    total = len(parts)
    part = min(max(part, 0), total - 1)
    content = parts[part]
    if total > 1:
        rows.append([btn(label, action, **data, part=n)
                     for label, n in (("上一段", part - 1), ("下一段", part + 1)) if 0 <= n < total])
    label = f"正文 {part + 1}/{total}" if total > 1 else "正文"
    return f"\n{label}\n「{content or '无文字'}」"


def _choose(c: Console, action: str, data: dict) -> Page:
    trial = action == "trial"
    channel = trial or action == "records.channels"
    items = c.ws("GET", "/channels" if channel else "/x-sources")
    context = {k: data[k] for k in (TRIAL_FIELDS if trial else FILTERS) if data.get(k)}
    trail = data.get("trail", [])
    if trial:
        items = [item for item in items if item["status"] == "active" and item["bot_can_post"]
                 and c.can_target(item["id"])]
    page, nav = paginate(items, data.get("page", 0), action, **context, trail=trail)
    rows = []
    for item in page:
        key = "channel_id" if channel else "source_id"
        label = _channel(item) if channel else f"@{clean(item['username'])} · {clean(item['display_name'], 24)}"
        rows.append([btn(label, "trial" if trial else "records", **{**context, key: item["id"]})])
    rows.extend(nav)
    title = "选择试发频道，预览后需另行确认。" if trial else "按频道筛选" if channel else "按 X 账号筛选"
    if not items:
        title += "\n请先连接频道并授予机器人发布权限。" if trial else "\n暂无可选项。"
        rows.append([btn("管理频道", "channels") if channel else btn("管理来源", "sources")])
    if trial:
        rows.append([btn("我的试发记录", "trial.history")])
    rows.append([btn("返回日志", "records", **({} if trial else {**context, "trail": trail}))])
    return Page(title, rows)


def _search(c: Console, action: str, data: dict, text: str | None) -> Page:
    day = action == "records.date"
    root = "trial" if action.startswith("trial.") else "records"
    hint = (f"请输入日期，如 2026-12-01。按 {c.space['timezone']} 的最后更新时间筛选，包含未发送的记录。"
            if day else "输入正文关键词、账号、频道名或帖子编号，最多 200 字。请勿输入密钥。")
    term = (text or "").strip()
    if day:
        try:
            valid = bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", term)) and 1970 <= date.fromisoformat(term).year <= 9998
        except ValueError:
            valid = False
    else:
        valid = 0 < len(term) <= 200 and clean(term, 200) == term and not re.search(
            r"(?i)\b(?:bearer\s+|(?:token|api[_-]?key|password)\s*[:=]|[0-9]{6,}:[a-z0-9_-]{20,}|sk-[a-z0-9_-]{16,})", term
        )
    if not valid:
        return Page(("" if text is None else "输入无效。") + hint,
                    [[btn("返回", root, **data)]], prompt=btn("", action, **data))
    return render(c, root, {**data, "updated_day" if day else "search": term, "trail": []}, None)


def _list(c: Console, data: dict, *, trial: bool = False) -> Page:
    root = "trial" if trial else "records"
    context = {k: data[k] for k in ((*TRIAL_FIELDS, "search") if trial else FILTERS) if data.get(k)}
    params = {"search": context.get("search", "")} if trial else context.copy()
    if trial and context.get("rule_draft"):
        params["source_id"] = context["rule_draft"]["x_source_id"]
    trail = data.get("trail", [])
    if trail:
        params.update(trail[-1])
    page = c.ws("GET", "/deliveries/page" if trial else "/deliveries/log", params={**params, "limit": 6})
    lines = ["选择历史帖子生成预览，不会立即发送。" if trial else "转发日志 · 每条任务显示最新状态"]
    rows = []
    if trial:
        lines.append("试发到 " + _channel(c.ws("GET", "/channels/" + _id(context["channel_id"]))))
    else:
        counts = page["counts"]
        selected = context.get("status")
        zone = c.space["timezone"]
        lines.append(f"按更新时间倒序 · {zone} · {context.get('updated_day', '全部日期')}")
        visible_count = counts[selected] if selected else sum(counts.values())
        lines.append(f"共 {visible_count} 条 · " + (f"只看{LOG_STATES[selected]}" if selected else "全部状态"))
        tabs = [btn(("✓ " if key == selected else "") + f"{label} {counts[key]}", "records.status",
                    **{**context, "status": key, "trail": []}) for key, label in LOG_STATES.items()]
        rows.extend([tabs[:3], tabs[3:]])
        if selected:
            rows.append([btn("全部状态", "records.status", **{k: v for k, v in {**context, "trail": []}.items()
                                                                       if k != "status"})])
        for key, field, label in (("channel_id", "channel_title", "频道 "), ("source_id", "x_source_username", "账号 @")):
            if context.get(key):
                lines.append(label + (clean(page["items"][0][field], 36) if page["items"] else context[key][:8]))
    if context.get("search"):
        lines.append("搜索 " + clean(context["search"], 70))
    for n, record in enumerate(page["items"], 1):
        state = STATUS[record["status"]] if trial else LOG_STATES[record["status"]]
        label = f"{n} · {state} · @{clean(record['x_source_username'], 16)}"
        excerpt = clean(record["post_text"], 65) or _media(m["type"] for m in record["media"])
        lines.append(f"\n{label} → {clean(record['channel_title'], 22)}")
        if not trial:
            lines.append(_when(c, record["updated_at"]))
            if record["error_message"]:
                lines.append(clean(record["error_message"], 64))
        lines.append(excerpt)
        if trial and record["status"] == "uncertain" and record["channel_id"] == context["channel_id"]:
            lines.append("请先核对原频道，暂不能向它试发此帖。")
            rows.append([btn(f"{n} · 查看待核对记录", "records.detail", delivery_id=record["id"])])
            continue
        target = ({"channel_id": context["channel_id"], "rule_draft": context.get("rule_draft")}
                  if trial else {"back": {**context, "trail": trail}})
        rows.append([btn(label, "trial" if trial else "records.detail", delivery_id=record["id"], **target)])
    if not page["items"]:
        lines.append("\n暂无匹配记录。可更改筛选条件，或等首次投递后再来。")
    nav = []
    if trail:
        nav.append(btn("上一页", root, **context, trail=trail[:-1]))
    if page["next_cursor"]:
        boundary = {"cursor": page["next_cursor"]}
        if not trial:
            boundary["before"] = page["next_before"]
        nav.append(btn("下一页", root, **context, trail=[*trail, boundary]))
    if nav:
        rows.append(nav)
    rows.append([btn("搜索", root + ".search", **context, trail=trail),
                 btn("回到最新" if trail else "刷新", root, **context)])
    if trial:
        if context.get("search"):
            rows.append([btn("清除搜索", root, **{k: v for k, v in context.items() if k != "search"})])
        rows.append([btn("更换频道", root), btn("我的试发记录", "trial.history")])
    else:
        today = datetime.now(ZoneInfo(c.space["timezone"])).date()
        days = [btn(label, "records", **{**context, "updated_day": (today - timedelta(days=delta)).isoformat(),
                                          "trail": []})
                for delta, label in enumerate(("今天", "昨天"))]
        rows.append([*days, btn("其他日期", "records.date", **context, trail=trail)])
        if context.get("updated_day"):
            rows.append([btn("全部日期", "records", **{k: v for k, v in context.items() if k != "updated_day"})])
        rows.append([btn("按频道", "records.channels", **context, trail=trail),
                     btn("按账号", "records.sources", **context, trail=trail)])
        if context or trail:
            rows.append([btn("查看全部", "records")])
        if c.manager:
            rows.append([btn("试发", "trial"), btn("我的试发记录", "trial.history")])
    return Page("\n".join(lines), rows)


def _decisions(c: Console, record: dict) -> dict:
    if record["status"] == "uncertain" and c.manager:
        choices = {"confirm_sent": "标记为已发送"} if record["can_confirm_sent"] else {}
    elif record["status"] == "failed" and (c.manager or c.space["role"] == "operator"):
        choices = {}
    else:
        return {}
    if (record["can_retry"] and record["telegram_message_id"] is None and not record["sent_at"]
            and c.can_target(record["channel_id"])):
        choices["retry"] = "核对后重试"
    return choices


def _receipts(record: dict) -> list[str]:
    parts = record.get("receipt_parts")
    if not parts:
        return []
    received = sum(sum(mid is not None for mid in part["message_ids"]) for part in parts)
    lines = [f"🧾 已记录 {len(parts)} 段响应 · {received} 个消息编号"]
    for index, part in enumerate(parts[:6], 1):
        ids = [mid for mid in part["message_ids"] if mid is not None]
        first = f" · 首条 #{ids[0]}" if ids else ""
        mark = "✅" if part["complete"] else "⚠️"
        lines.append(f"{mark} 第 {index} 段 {len(ids)}/{part['expected']}{first}")
    if len(parts) > 6:
        lines.append("仅列前 6 段，请到频道核对其余消息。")
    return lines


def _detail(c: Console, record: dict, data: dict, notice: str = "") -> Page:
    kind = "、".join(label for key, label in (("is_reply", "回复"), ("is_quote", "引用"), ("is_repost", "转帖"))
                    if record[key]) or "原帖"
    lines = [notice + f"转发详情 · {LOG_STATES[record['status']]} · {kind}",
             f"@{clean(record['x_source_username'])} → {_channel(record)}"]
    if record["error_message"]:
        lines.append(clean(record["error_message"], 160))
    if record["status"] == "uncertain":
        lines.append("先在频道逐条核对。只收到部分时请人工补齐，切勿整条重发。")
    for key, label in (("x_created_at", "发帖"), ("received_at", "收到"), ("created_at", "创建"),
                       ("enqueued_at", "入队"), ("updated_at", "更新"), ("next_attempt_at", "下次尝试"),
                       ("sent_at", "发出"), ("reviewed_at", "人工核对")):
        if record.get(key):
            lines.append(f"{label}  {_when(c, record[key])}")
    lines.append(f"{c.space['timezone']} · 已尝试 {record['attempt_count']} 次")
    if record["sent_at"] and record["received_at"]:
        duration = _timestamp(record["sent_at"]) - _timestamp(record["received_at"])
        if duration.total_seconds() >= 0:
            lines.append(f"收到至发出共 {duration.total_seconds():.1f} 秒")
    lines += [f"投递编号 {_id(record['id'])}", *_links(record)]
    lines.extend(_receipts(record))
    lines.append(_media(m["type"] for m in record["media"]) + ("" if record["include_images"] else " · 仅发文字"))
    context = {"delivery_id": record["id"], "back": data.get("back", {})}
    rows = []
    lines.append(_body(record["post_text"], data.get("part", 0), rows, "records.detail", context))
    for decision, label in _decisions(c, record).items():
        rows.append([btn(label, "records.review", **context, decision=decision, version=record["review_version"])])
    if c.manager and record["status"] != "uncertain" and record.get("content_available", True):
        rows.append([btn("用这条帖子试发", "trial", delivery_id=record["id"])])
    rows.append([btn("刷新", "records.detail", **context), btn("返回日志", "records", **context["back"])])
    return Page("\n".join(lines), rows)


def _review(c: Console, action: str, data: dict) -> Page:
    path = "/deliveries/" + _id(data["delivery_id"])
    record = c.ws("GET", path)
    decision = data["decision"]
    if (record["id"] != data["delivery_id"] or decision not in _decisions(c, record)
            or not data.get("version") or record["review_version"] != data["version"]):
        raise MenuError(STALE)
    retry = decision == "retry"
    if action == "records.review":
        warning = ("只有确认频道里一条都没有，才能重新排队。部分已发送也会造成重复。"
                   if retry else "请确认频道里已完整收到所有消息。仅更新记录，不会再次发送。")
        heading = f"核对频道 {_channel(record)}\n@{clean(record['x_source_username'])} · 帖子 {clean(record['x_post_id'])}"
        return Page("\n".join([heading, *_links(record), warning]),
                    [[btn("确认完全未发送，重新排队" if retry else "确认已完整收到", "records.apply", **data)],
                     [btn("取消", "records.detail", delivery_id=record["id"], back=data.get("back", {}))]])
    if retry:
        c.require_target(record["channel_id"])
    result = c.ws("POST", path + "/review", {"action": decision, "confirm_original_not_sent": retry,
                                            "expected_review_version": data["version"]})
    return _detail(c, result, data, "已提交重试。\n" if retry else "已标记为已发送。\n")


def _history(c: Console, offset: int) -> Page:
    size = 7
    items = c.ws("GET", "/test-deliveries", params={"offset": offset, "limit": size + 1})
    lines = [f"我的试发记录 · 第 {offset // size + 1} 页", "选择待核对的记录查看详情。核对不会重新发送。"]
    rows = []
    for item in items[:size]:
        label = f"{STATUS[item['status']]} · {_when(c, item['created_at'])} · {clean(item['channel_title'], 18)}"
        rows.append([btn(label, "trial.view", trial_id=item["id"], offset=offset)])
    if not rows:
        lines.append("本页暂无记录。" if offset else "还没有试发记录。")
    nav = []
    if offset:
        nav.append(btn("上一页", "trial.history", offset=offset - size))
    if len(items) > size:
        nav.append(btn("下一页", "trial.history", offset=offset + size))
    if nav:
        rows.append(nav)
    rows.append([btn("刷新", "trial.history", offset=offset), btn("新建试发", "trial")])
    return Page("\n".join(lines), rows)


def _snapshot(item: dict) -> str:
    keys = ("id", "channel_id", "channel_title", "source_delivery_id", "rule_draft", "messages",
            "media", "post_url", "expires_at", "template_layout")
    return sha256(json.dumps([item[k] for k in keys], sort_keys=True).encode()).hexdigest()


def _verify_target(c: Console, item: dict, data: dict) -> str:
    channel = c.ws("GET", "/channels/" + _id(item["channel_id"]))
    target = _channel(channel)
    if (channel["id"] != item["channel_id"] or channel["title"] != item["channel_title"]
            or channel["status"] != "active" or not channel["bot_can_post"]
            or _snapshot(item) != data["snapshot"] or data.get("target", target) != target):
        raise MenuError("试发内容或频道已变化，请重新预览。")
    return target


def _preview(c: Console, item: dict, data: dict, *, confirm: bool = False) -> Page:
    active = (data.get("snapshot") and item["status"] == "prepared" and item["can_send"]
              and c.can_target(item["channel_id"])
              and _timestamp(item["expires_at"]) > datetime.now(timezone.utc))
    context = {"trial_id": _id(item["id"]), "offset": data.get("offset", 0)}
    target = _channel(item)
    if active:
        target = _verify_target(c, item, data)
        context["target"] = target
        context["snapshot"] = data["snapshot"]
    messages = item["messages"]
    count = sum(len(m["media_types"]) if m["kind"] == "album" else 1 for m in messages)
    lines = [f"试发 · {STATUS[item['status']]}\n目标频道 {target}",
             ("规则草稿" if item["rule_draft"] else "已保存的模板") +
             (" · 文字优先" if item["template_layout"] == "text_first" else " · 自动排版"),
             f"预计 {count} 条消息 · {_media(item['media_types'])}", *_links(item)]
    lines.extend(_receipts(item))
    rows = []
    if item["error_message"]:
        lines.append(clean(item["error_message"], 160))
    if item["status"] in {"sending", "uncertain"}:
        lines.append("请先查询状态并到频道核对，勿重复发送。")
    if active:
        lines.append(f"有效至 {_when(c, item['expires_at'])} · {c.space['timezone']}")
        if confirm:
            lines += [f"帖子摘要「{clean(item['post_text'], 120)}」",
                      "确认后会在上述频道真实发布，所有订阅者可见，消息不会自动删除。"]
            return Page("\n".join(lines), [[btn("确认向该频道真实发送", "trial.send", **context)],
                                           [btn("取消，返回预览", "trial.view", **context)]])
        lines.append("尚未发送。请核对下方预览，附件不可用时可能只发文字。")
    elif item["status"] == "prepared" and not item["error_message"]:
        lines.append("此记录只供查看。需要试发请重新生成预览。")
    if messages:
        index = min(max(data.get("index", 0), 0), len(messages) - 1)
        message = messages[index]
        lines.append(f"预览 {index + 1}/{len(messages)} · {_media(message['media_types'])}" +
                     (" · 含原帖链接" if message["original_link"] else ""))
        lines.append(_body(message["text"], data.get("part", 0), rows, "trial.view", {**context, "index": index}))
        if len(messages) > 1:
            rows.append([btn(label, "trial.view", **context, index=n)
                         for label, n in (("上条消息", index - 1), ("下条消息", index + 1)) if 0 <= n < len(messages)])
        if active:
            rows.append([btn("核对试发频道", "trial.confirm", **context)])
    if item["status"] == "uncertain":
        lines.append("只收到部分时，请手动补齐后再确认完整收到。")
        options = [btn("已完整收到", "trial.review", **context, decision="confirm_sent")]
        if item.get("can_confirm_not_sent"):
            options.append(btn("一条都没收到", "trial.review", **context, decision="confirm_not_sent"))
        rows.append(options)
    rows.append([btn("查询状态", "trial.view", **context),
                 btn("我的试发记录", "trial.history", offset=context["offset"])])
    return Page("\n".join(lines), rows)


def _review_trial(c: Console, path: str, item: dict, action: str, data: dict) -> Page:
    decision = data["decision"]
    if (item["status"] != "uncertain" or decision not in {"confirm_sent", "confirm_not_sent"}
            or (decision == "confirm_not_sent" and not item["can_confirm_not_sent"])):
        raise MenuError(STALE)
    if action == "trial.review":
        label = "确认已完整收到" if decision == "confirm_sent" else "确认一条都没收到"
        return Page("\n".join([
            f"核对试发频道 {_channel(item)}", f"试发时间 {_when(c, item['started_at'] or item['created_at'])}",
            *_links(item), f"帖子摘要「{clean(item['post_text'], 120)}」",
            "请在频道核对全部消息。只更新试发记录，不会再次发送。",
        ]), [[btn(label, "trial.apply", **data)],
             [btn("取消", "trial.view", trial_id=item["id"], offset=data["offset"])]])
    result = c.ws("POST", path + "/review", {"action": decision, "confirmed": True})
    return _preview(c, result, data)


def _trial(c: Console, action: str, data: dict) -> Page:
    if action == "trial.history":
        return _history(c, data.get("offset", 0))
    if action == "trial":
        if not data.get("channel_id"):
            return _choose(c, action, data)
        if not c.can_target(data["channel_id"]):
            raise MenuError("请先在「频道管理」绑定你有发布权限的频道。")
        if not data.get("delivery_id"):
            return _list(c, data, trial=True)
        payload = {"source_delivery_id": _id(data["delivery_id"]), "channel_id": _id(data["channel_id"]),
                   "rule_draft": data.get("rule_draft")}
        item = c.ws("POST", "/test-deliveries", payload)
        if any(item[key] != value for key, value in payload.items()):
            raise MenuError("帖子、规则或目标频道不匹配，请重新预览。")
        return _preview(c, item, {"snapshot": _snapshot(item)})
    if action not in {"trial.view", "trial.confirm", "trial.send", "trial.review", "trial.apply"}:
        raise MenuError("请重新打开试发。")
    path = "/test-deliveries/" + _id(data["trial_id"])
    item = c.ws("GET", path)
    if item["id"] != data["trial_id"]:
        raise MenuError(STALE)
    if action in {"trial.review", "trial.apply"}:
        return _review_trial(c, path, item, action, data)
    if action != "trial.send":
        return _preview(c, item, data, confirm=action == "trial.confirm")
    if not data.get("snapshot") or item["status"] != "prepared" or not item["can_send"]:
        return _preview(c, item, {})
    if _timestamp(item["expires_at"]) <= datetime.now(timezone.utc) or not data.get("target"):
        raise MenuError("试发预览已过期或内容已变，请重新预览。")
    _verify_target(c, item, data)
    c.require_target(item["channel_id"])
    try:
        result = c.ws("POST", path + "/send", {"confirmed": True})
        if result["status"] == "prepared" or result["id"] != item["id"] or result["channel_id"] != item["channel_id"]:
            raise MenuError(STALE)
    except MenuError as exc:
        return Page(f"{clean(exc, 160)}\n请先查询状态并核对频道，勿重复发送。",
                    [[btn("查询状态", "trial.view", trial_id=item["id"])], [btn("我的试发记录", "trial.history")]])
    return _preview(c, result, {})


def _trial_with_editor(c: Console, action: str, data: dict) -> Page:
    # The editor's full selection belongs to this one private menu. Never persist it
    # in the trial snapshot or send it as a field of the rule draft to the API.
    editor = data["editor"]
    try:
        page = _trial(c, action, data)
    except MenuError as exc:
        page = Page(str(exc))
    for row in page.rows:
        for button in row:
            if button.action.startswith("trial."):
                button.data["editor"] = editor
    page.rows.append([btn("继续编辑规则", "rules.editor", draft=editor)])
    return page


def render(c: Console, action: str, data: dict, text: str | None) -> Page:
    if action.split(".")[0] == "trial" and not c.manager:
        raise MenuError("仅空间所有者和管理员可以试发。")
    if action in {"records.search", "records.date", "trial.search"}:
        return _search(c, action, data, text)
    if action.split(".")[0] == "trial":
        if data.get("editor"):
            return _trial_with_editor(c, action, data)
        return _trial(c, action, data)
    if action in {"records.review", "records.apply"}:
        return _review(c, action, data)
    if action == "records.detail" or (action == "records" and data.get("delivery_id")):
        return _detail(c, c.ws("GET", "/deliveries/" + _id(data["delivery_id"])), data)
    if action in {"records.channels", "records.sources"}:
        return _choose(c, action, data)
    if action in {"records", "records.status"}:
        return _list(c, data)
    raise MenuError("请重新打开转发日志。")

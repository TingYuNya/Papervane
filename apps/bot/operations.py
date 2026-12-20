"""Private chat pages for workspace diagnostics and platform operations."""

import re
from datetime import datetime, timezone

from .console_ui import Console, MenuError, Page, btn, clean, paginate


def _time(value):
    if not value:
        return "暂无"
    try:
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is not None:
            stamp = stamp.astimezone(timezone.utc)
        return stamp.strftime("%Y-%m-%d %H:%M")
    except (ValueError, TypeError, OverflowError):
        return "未知"


def _number(value, suffix=""):
    return f"{value}{suffix}" if value is not None else "—"


def _state(key):
    return {
        "fresh": "近期有响应", "stale": "数据已过时", "disconnected": "未连接",
        "connected": "已连接", "polling": "轮询中", "unavailable": "暂时无法判断",
        "never_observed": "暂无记录", "stopped": "已停止",
    }.get(key, "未知")


def _deliveries(counts):
    return (
        f"排队 {counts['queued']} · 处理中 {counts['processing']} · 已发送 {counts['sent']}\n"
        f"待核对 {counts['uncertain']} · 失败 {counts['failed']} · 跳过 {counts['skipped']}"
    )


def _diagnostics(c):
    info = c.ws("GET", "/overview")
    services = info["services"]
    channels = c.ws("GET", "/channels")
    sources = c.ws("GET", "/x-sources")
    rules = c.ws("GET", "/subscriptions")
    active = sum(rule["status"] == "active" for rule in rules)
    problems = [
        f"频道「{clean(item['title'], 34)}」需核验发布权限"
        for item in channels if item["status"] != "disabled"
        and (item["status"] != "active" or not item["bot_can_post"])
    ]
    problems.extend(
        f"来源 @{clean(item['username'], 20)} 需检查采集状态"
        for item in sources if item["workspace_status"] == "enabled"
        and (item["source_status"] != "active" or item.get("collection_issue"))
    )
    lines = [
        f"空间诊断 · {clean(c.space['name'])}",
        f"频道 {len(channels)} · 来源 {len(sources)} · 启用规则 {active}/{len(rules)}",
        f"采集{_state(services['collector'])} · 投递{_state(services['worker'])}",
        f"采样于 {_time(services['observed_at'])} UTC，服务有响应不保证投递成功。",
        f"\n{info['day']}（{clean(info['timezone'])}）已发 {info['sent_today']} 条",
        "全部投递", _deliveries(info["delivery_counts"]),
    ]
    if info["sent_without_time"]:
        lines.append(f"另有 {info['sent_without_time']} 条发送时间未知，未计入当日。")
    if info["delivery_counts"]["uncertain"]:
        lines.append("结果未知时请先到频道核对，避免重复发送。")
    if problems:
        lines.extend([f"\n有 {len(problems)} 项需要检查", *problems[:6]])
        if len(problems) > 6:
            lines.append("请到频道和来源查看其余问题。")
    return Page("\n".join(lines), [
        [btn("待核对", "records", status="uncertain"), btn("发送失败", "records", status="failed"),
         btn("已跳过", "records", status="skipped")],
        [btn("频道", "channels"), btn("来源", "sources"), btn("规则", "rules")],
        [btn("空间统计", "diagnostics.metrics"), btn("X 凭据", "diagnostics.key")],
        [btn("刷新诊断", "diagnostics")],
    ])


def _key(c, action, data):
    if action != "diagnostics.key" and not c.manager:
        raise MenuError("只有空间所有者或管理员能删除凭据。")
    current = c.ws("GET", "/x-credential")
    name = clean(c.space["name"])
    stamp = current["updated_at"]
    if action != "diagnostics.key":
        if not current["configured"] or not stamp or data.get("stamp") != stamp:
            raise MenuError("空间凭据已变化，请重新查看后再操作。")
        if action == "diagnostics.key.remove":
            return Page(
                f"删除「{name}」的 X 凭据？\n此空间使用官方接口的采集可能中断。"
                "仅移除空间保存的副本，无法撤销此操作。",
                [[btn("确认删除空间凭据", "diagnostics.key.delete", stamp=stamp)],
                 [btn("保留凭据", "diagnostics.key")]],
            )
        c.ws("DELETE", "/x-credential", params={"expected_updated_at": stamp})
        return Page(f"已删除「{name}」保存的 X 凭据。", [[btn("查看凭据状态", "diagnostics.key")]])

    mode = {
        "official_api": "X 官方接口，需要空间凭据，可能产生费用",
        "no_api_public": "公开时间线，无需凭据",
        "no_api_rss": "RSS 订阅，无需凭据",
        "hybrid": "混合采集，载入凭据后可能使用收费的官方接口",
    }.get(current["mode"], "采集方式未知")
    status = f"已配置，更新于 {_time(stamp)} UTC" if current["configured"] else "未配置"
    rows = []
    if c.manager:
        rows.append([btn("载入本机凭据", "import_key")])
        if current["configured"]:
            rows.append([btn("删除空间凭据", "diagnostics.key.remove", stamp=stamp)])
    rows.append([btn("返回空间诊断", "diagnostics")])
    return Page(
        f"「{name}」的 X 凭据\n{mode}\n{status}\n"
        "这里只显示配置状态。凭据请由维护人员在服务器上配置，切勿发到聊天里。", rows,
    )


def _ops(c, action, data):
    info = c.api("GET", "/admin/overview")
    if action in ("ops.errors", "ops.audit"):
        audit = action == "ops.audit"
        items = info["audit_logs" if audit else "recent_errors"]
        subset, rows = paginate(items, data.get("page", 0), action)
        lines = ["平台操作记录" if audit else "平台投递异常", "最近 20 条 · UTC"]
        if not items:
            lines.append("暂无记录。")
        for number, item in enumerate(subset, 1):
            if audit:
                action_name = _audit_label(item["action"])
                lines.append(f"\n{_time(item['created_at'])} · {action_name}")
                # Never include session, invitation or credential identifiers.
                if item.get("actor_user_id"):
                    lines.append(f"操作人 {clean(item['actor_user_id'], 8)}")
                if item.get("target_type") in ("workspace", "telegram_channel", "subscription", "x_source"):
                    lines.append(f"对象 {clean(item.get('target_id') or '—', 8)}")
            else:
                state = "待核对" if item["status"] == "uncertain" else "发送失败"
                lines.append(f"\n{number} · {state} · {clean(item['channel_title'])} · {_time(item['updated_at'])}")
                if item.get("error_code"):
                    from apps.api.app.api.deliveries import ERROR_MESSAGES
                    lines.append(ERROR_MESSAGES.get(item["error_code"], "请核对转发日志。"))
                if c.space and item["workspace_id"] == c.space["id"]:
                    rows.append([btn(f"{number} · {state} · {clean(item['channel_title'], 18)}", "records",
                                     delivery_id=item["id"])])
            if item.get("workspace_id"):
                lines.append(f"空间 {clean(item['workspace_id'], 8)}")
        return Page("\n".join(lines), rows + [[btn("返回平台运行", "ops")]])

    counts = info["counts"]
    lines = [
        "平台运行 · 所有空间",
        f"用户 {counts['users']} · 空间 {counts['workspaces']} · 频道 {counts['channels']}",
        f"来源 {counts['x_sources']} · 规则 {counts['subscriptions']}",
        "\n全部投递", _deliveries(info["deliveries"]),
    ]
    if info["oldest_queued_at"]:
        lines.append(f"最早排队于 {_time(info['oldest_queued_at'])} UTC")
    return Page("\n".join(lines), [
        [btn("平台限额", "ops.policy"), btn("紧急暂停", "ops.targets")],
        [btn("运行与告警", "ops.alerts"), btn("通知记录", "ops.notifications")],
        [btn("平台统计", "ops.metrics"), btn("投递异常", "ops.errors")],
        [btn("凭据健康", "ops.health"), btn("X 官方用量", "ops.usage")],
        [btn("操作记录", "ops.audit"), btn("空间与授权", "platform")],
        [btn("刷新概况", "ops")],
    ])


def _audit_label(action):
    if action.startswith("platform.policy.update."):
        return "更新平台限额"
    if action == "auth.telegram.joined":
        return "首次使用 · 频道和群聊验证通过"
    if action.startswith("platform.subscriptions.pause.count_"):
        count = action.rsplit("_", 1)[-1]
        return f"紧急暂停 {count} 条规则" if count.isdecimal() and len(count) <= 10 else "紧急暂停"
    names = {
        "workspace.code": "空间开通码", "workspace.access": "空间授权", "workspace.invitation": "成员邀请",
        "workspace.settings": "空间设置", "workspace.template": "消息模板", "workspace.member": "成员",
        "workspace_x_credential": "空间 X 凭据", "platform.admin": "平台管理权", "channel": "频道",
        "x_source": "来源", "subscription": "规则", "delivery": "投递", "test_delivery": "试发",
        "workspace": "空间", "auth": "账号", "auth.telegram_mini_app": "Telegram",
        "auth.telegram_browser": "Telegram", "auth.demo": "演示账号",
    }
    verbs = {
        "created": "创建", "updated": "更新", "deleted": "删除", "redeemed": "使用", "accepted": "接受",
        "granted": "授予", "revoked": "撤销", "login": "登录", "logout": "登出", "provisioned": "开通",
        "role_changed": "调整角色", "update": "更新", "delete": "删除", "disconnect": "断开",
        "verification_failed": "验证失败", "verify": "验证", "add_verified": "已验证并添加",
        "unfollow": "取消关注", "remove": "移除", "create_active": "创建并启用", "create_paused": "创建并暂停",
        "confirm_sent": "人工确认已发送", "retry_requested": "要求重试", "set": "设置", "rotate": "更换",
        "telegram_bound": "绑定成功", "telegram_reverified": "复核权限", "permission_lost": "失去权限",
        "permission_restored": "恢复权限", "binding_requested": "申请绑定", "create_pending_verification": "登记待验证",
    }
    subject, _, verb = action.rpartition(".")
    return f"{names.get(subject, '其他操作')} · {verbs.get(verb, '变更')}"


def _policy(c, action, data, text):
    fields = {"active_subscription_limit": "启用规则总上限", "x_daily_request_limit": "每日 X 请求上限"}
    field = data.get("field")
    back = [btn("返回平台限额", "ops.policy")]
    if action != "ops.policy" and field not in fields:
        raise MenuError("请重新选择限额。")
    if action == "ops.policy.save":
        updated = c.api("PATCH", "/admin/policy", data["payload"])
        return Page(f"已将全平台{fields[field]}设为 {updated[field] or '不限'}。", [back])

    current = c.api("GET", "/admin/policy")
    daily = current["x_requests"]
    if action == "ops.policy":
        return Page(
            f"全平台限额\n启用规则 {current['active_subscriptions']} / {current['active_subscription_limit'] or '不限'}\n"
            f"X 请求 {daily['attempts']} / {current['x_daily_request_limit'] or '不限'}（{daily['date']} UTC）\n"
            "0 表示不限。调低规则上限不会自动暂停现有规则。请求次数按本地记录统计，不能等同于官方账单。",
            [[btn(f"改{label}", "ops.policy.edit", field=key, version=current["version"])] for key, label in fields.items()]
            + [[btn("返回平台运行", "ops")]],
        )
    if current["version"] != data.get("version"):
        raise MenuError("平台限额已被修改，请重新查看后再操作。")
    if action == "ops.policy.edit":
        return Page(
            f"全平台{fields[field]}当前为 {current[field] or '不限'}。\n请输入 0 至 2147483647 的整数，0 表示不限。",
            [back], prompt=btn("", "ops.policy.enter", **data),
        )
    value = (text or "").strip()
    if not (value.isascii() and value.isdigit() and len(value) <= 10 and int(value) <= 2147483647):
        raise MenuError("限额需填 0 至 2147483647 的整数，0 表示不限。")
    if int(value) == current[field]:
        return Page("限额与当前相同，无需修改。", [back])
    payload = {key: current[key] for key in fields}
    payload.update(expected_version=current["version"])
    payload[field] = int(value)
    impact = ("达到上限会阻止新增与恢复规则，现有规则继续运行。" if field == "active_subscription_limit"
              else "达到上限会限制后续 X 请求，可能中断采集。每日 UTC 零点重新计数。")
    if not payload[field]:
        impact = "将取消这项限制，请留意用量。"
    return Page(
        f"确认调整全平台{fields[field]}？\n{current[field] or '不限'} → {payload[field] or '不限'}\n{impact}",
        [[btn("确认修改", "ops.policy.save", field=field, payload=payload)], back],
    )


def _targets(c, action, data, text):
    if action == "ops.search":
        return Page("输入空间或频道的名称片段，或平台资源列表中的完整编号。最多 120 字，请勿发送凭据。",
                    [[btn("返回", "ops.targets")]],
                    prompt=btn("", "ops.targets"))
    query = (text if text is not None else data.get("query", "")).strip()
    if len(query) > 120 or not query.isprintable() or (text is not None and not query):
        raise MenuError("请输入空间或频道的名称或完整编号，限 120 字且不能换行。")
    if re.search(r"[A-Za-z0-9_-]{43,}|\d{5,}:[\w-]{20,}|(?i:bearer\s+)", query):
        raise MenuError("这里只填写空间或频道的名称或完整编号，切勿发送密钥。")
    if action == "ops.targets":
        result = c.api("GET", "/admin/control-targets", params={"query": query, "limit": 100})
        targets = [("channel", item) for item in result["channels"]] + [("workspace", item) for item in result["workspaces"]]
        subset, nav = paginate(targets, data.get("page", 0), action, query=query)
        lines = ["紧急暂停 · 选择整个空间或单个频道", "只列出有启用规则的暂停按钮。"]
        rows = []
        for kind, item in subset:
            label = _target_name(kind, item)
            count = item["active_subscriptions"]
            tag = clean(item["id"], 8)
            lines.append(f"{label} · {tag} · {count} 条")
            if count:
                rows.append([btn(f"{clean(label, 19)} · {tag}", "ops.pause", kind=kind, item=item, query=query)])
        if not targets:
            lines.append("未查到目标，请换个名称或核对完整编号。")
        if result["truncated"]:
            lines.append("频道和空间各最多显示 100 个，同名时可按平台资源里的完整编号查找。")
        return Page("\n".join(lines), rows + nav + [[btn("按名称或编号查找", "ops.search"), btn("全部目标", "ops.targets")],
                                                 [btn("返回平台运行", "ops")]])

    kind, selected = data["kind"], data["item"]
    item = c.api("GET", f"/admin/control-targets/{kind}/{selected['id']}")
    if not item["active_subscriptions"] or any(item.get(key) != value for key, value in selected.items()):
        raise MenuError("暂停目标或启用规则已变化，请重新查找目标。")
    label = _target_name(kind, item)
    back = [btn("返回目标列表", "ops.targets", query=query)]
    if action == "ops.pause":
        return Page(
            f"确认紧急暂停？\n{label}\n编号 {item['id']}\n"
            f"将暂停此目标下全部启用规则，当前共 {item['active_subscriptions']} 条。"
            "已发出的消息无法撤回，恢复时需逐条启用。",
            [[btn("确认暂停全部相关规则", "ops.pause.save", kind=kind, item=item, query=query)], back],
        )
    response = c.api("POST", "/admin/pause-subscriptions",
                     {"target_type": kind, "target_id": item["id"], "confirmed": True,
                      "expected_active_subscriptions": item["active_subscriptions"],
                      "expected_pause_version": selected["pause_version"]})
    return Page(f"{label}已暂停 {response['paused_count']} 条规则。", [back])


def _target_name(kind, item):
    if kind == "channel":
        return f"频道「{clean(item['title'])}」· 空间「{clean(item['workspace_name'])}」"
    return f"空间「{clean(item['name'])}」"


def _metrics(c, action, data):
    admin = action == "ops.metrics"
    days = data.get("days", 7)
    if days not in (7, 30):
        raise MenuError("请选择 7 天或 30 天。")
    result = (c.api if admin else c.ws)("GET", "/admin/metrics" if admin else "/metrics", params={"days": str(days)})
    scope = "全平台" if admin else clean(c.space["name"])
    lines = [f"{scope} · 近 {days} 天（UTC）", "统计可能不完整，— 表示未观测到。"]
    labels = {
        "received": "收到", "deduped": "去重", "filtered": "过滤", "worker_publish_started": "发起",
        "worker_publish_success": "成功", "worker_publish_rejected": "拒绝", "worker_publish_unknown": "未知",
        "worker_publish_403": "无权限", "worker_publish_429": "限流", "media_failure": "媒体失败",
        "login_success": "登录成功", "login_rejected": "登录拒绝", "login_unavailable": "登录不可用",
        "frontend_runtime": "界面错误", "frontend_unhandled_rejection": "未处理异常",
    } if admin else {"generated": "生成", "sent": "发出", "filtered": "过滤"}
    totals = result["counters"]
    keys = list(labels)
    for start in range(0, len(keys), 3):
        lines.append(" · ".join(f"{labels[key]} {_number(totals[key])}" for key in keys[start:start + 3]))
    if admin:
        lines.extend([
            "发送按正式投递请求计数，一条帖子可能分多次发送。",
            f"发送成功率 {_number(result['worker_publish_success']['rate_percent'], '%')} · "
            f"登录失败率 {_number(result['login_failure']['rate_percent'], '%')}",
        ])
        for key, label in [("api_latency", "接口"), ("delivery_latency", "投递")]:
            sample = result["latencies"][key]
            limits = ["超过一天" if sample[p + "_overflow"] else _number(sample[p + "_upper_ms"], " 毫秒")
                      for p in ("p50", "p95")]
            lines.append(f"{label}耗时上界估算 · 50% {limits[0]} · 95% {limits[1]}")
    daily_keys = ("received", "deduped", "filtered", "worker_publish_success") if admin else keys
    lines.append("\n日期 · " + " / ".join(labels[k] for k in daily_keys))
    subset, nav = paginate(result["daily"][::-1], data.get("page", 0), action, size=7, days=days)
    for day in subset:
        lines.append(day["day"] + " · " + " / ".join(_number(day["counters"][k]) for k in daily_keys))
    return Page("\n".join(lines), nav + [[btn("近 7 天", action, days=7), btn("近 30 天", action, days=30)],
                                        [btn("返回平台运行", "ops") if admin else btn("返回空间诊断", "diagnostics")]])


def _alert(code):
    return {
        "stream_inactive": ("采集活动中断", "检查采集进程和来源连接。"),
        "worker_unresponsive": ("投递服务无响应", "检查投递进程和队列。"),
        "worker_cycle_slow": ("投递处理过慢", "检查卡住的投递和队列。"),
        "queue_overdue": ("可投递任务排队超过 5 分钟", "检查投递服务及限流情况。"),
        "x_authentication_rejected": ("X 认证被拒绝", "检查 X 凭据与应用权限。"),
        "telegram_authentication_rejected": ("机器人认证被拒绝", "检查机器人凭据，告警私信可能无法送达。"),
        "source_invalid": ("频道来源不可用", "重新验证来源，检查规则是否需要恢复。"),
        "channel_permission_lost": ("频道发布权限丢失", "恢复机器人发布权限，重新核验频道，再启用规则。"),
        "channel_failures": ("频道连续投递失败", "检查失败原因，结果未知时先到频道核对。"),
    }.get(code, ("其他告警", "请联系维护人员核查。"))


def _channel_alert(c, data):
    channel, event = (data.get(k) for k in ("channel_id", "event_id"))
    if not all(isinstance(v, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,36}", v) for v in (channel, event)):
        raise MenuError("告警编号无效，请重新打开通知。")
    item = c.ws("GET", f"/channels/{channel}/alerts/{event}")
    issue, tip = _alert(item["code"])
    state = "尚未解除" if item["active"] else (
        "不再适用" if item["resolution"] == "not_required" else "已解除")
    lines = [f"{clean(item['channel_title'])} · {issue}（{state}）", "时间均为 UTC",
             f"首次 {_time(item['first_observed_at'])} · 最近 {_time(item['last_observed_at'])}"]
    if item["resolved_at"]:
        lines.append(f"解除于 {_time(item['resolved_at'])}")
    if type(item["detail"].get("count")) is int:
        lines.append(f"涉及 {item['detail']['count']} 项")
    if item["active"]:
        lines.append(tip)
    return Page("\n".join(lines), [
        [btn("频道记录", "records", channel_id=channel), btn("频道管理", "channels")],
        [btn("检查来源", "sources"), btn("检查规则", "rules", channel_id=channel)],
        [btn("刷新告警", "diagnostics.alert", channel_id=channel, event_id=event)],
    ])


def _alerts(c, data):
    snapshot = c.api("GET", "/admin/telemetry")
    alerts, queue, requests = snapshot["alerts"], snapshot["queue"], snapshot["x_requests"]
    state = {"ok": "已读取", "stream_missing": "未建立", "group_missing": "未建立消费组"}
    lines = [
        f"平台监控 · {_time(snapshot['observed_at'])} UTC",
        f"采集{_state(snapshot['collector']['availability'])} · 投递{_state(snapshot['worker']['availability'])}",
        f"队列{state.get(queue['status'], '无法读取')} · 未读 {_number(queue['unread'])} · "
        f"待确认 {_number(queue['pending'])} · 留存 {_number(queue['retained'])}",
        f"今日 X 请求 {_number(requests['observed_attempts'])} · 响应错误 {_number(requests['http_errors'])} · "
        f"网络错误 {_number(requests['network_errors'])}",
        "— 表示没有可靠数据。服务有响应不保证投递成功。",
    ]
    checks = {"stream": "采集", "worker": "投递", "queue": "排队", "channel_failures": "连续失败",
              "source_invalid": "来源", "channel_permission_lost": "权限",
              "x_credentials": "X 认证", "telegram_credentials": "机器人认证"}
    unknown = [label for key, label in checks.items() if alerts["checks"].get(key) == "unknown"]
    if alerts["status"] == "unavailable":
        lines.append("暂时无法读取告警，请稍后刷新。")
    elif unknown:
        lines.append("无法判断的项目有 " + "、".join(unknown))
    elif not alerts["items"] and alerts["status"] == "ok":
        lines.append("本次检查未触发告警。")
    if alerts["truncated"]:
        lines.append("仅展示部分告警，请结合对应空间的记录排查。")
    subset, rows = paginate(alerts["items"], data.get("page", 0), "ops.alerts")
    for item in subset:
        title, tip = _alert(item["code"])
        lines.append(f"\n{title} · {_time(item.get('since'))} UTC")
        if item.get("workspace_id"):
            lines.append(f"空间 {clean(item['workspace_id'], 8)} · {clean(item.get('channel_title') or '空间级告警')}")
        if item.get("instance_id"):
            lines.append(f"进程 {clean(item['instance_id'], 8)}")
        if item.get("count"):
            lines.append(f"涉及 {item['count']} 项")
        lines.append(tip)
        if c.space and item.get("workspace_id") == c.space["id"] and item.get("channel_id"):
            rows.append([btn(f"记录 · {clean(item['channel_title'], 22)}", "records", channel_id=item["channel_id"])])
    return Page("\n".join(lines), rows + [
        [btn("查看进程", "ops.instances"), btn("通知记录", "ops.notifications")],
        [btn("刷新告警", "ops.alerts"), btn("返回平台运行", "ops")],
    ])


def _instances(c, data):
    snapshot = c.api("GET", "/admin/telemetry")
    kinds = {"collector": "采集", "worker": "投递"}
    phases = {"starting": "启动中", "maintenance": "同步规则与补采", "idle_no_rules": "无启用规则",
              "streaming": "实时采集", "polling": "处理中", "idle": "空闲", "backoff": "等待重试", "stopped": "停止"}
    items = [(kind, item) for kind in kinds for item in snapshot[kind]["instances"]]
    lines = ["服务进程 · UTC" if items else "暂无进程记录，无法确认服务是否正常。"]
    if any(snapshot[k]["instances_truncated"] for k in kinds):
        lines.append("每类最多显示最近 20 个进程。")
    subset, nav = paginate(items, data.get("page", 0), "ops.instances")
    for kind, item in subset:
        lines.append(f"\n{kinds[kind]} {clean(item['instance_id'], 8)} · {phases.get(item['phase'], '未知')}")
        lines.append(f"启动 {_time(item['started_at'])} · 心跳 {_time(item['last_heartbeat_at'])}")
        if kind == "worker":
            lines.append(f"{_state(item['heartbeat_status'])} · 上次处理完成 {_time(item['last_cycle_completed_at'])}")
        elif item["collector_mode"] == "polling":
            lines.append(f"上次轮询完成 {_time(item['last_poll_completed_at'])}")
        else:
            lines.append(f"实时流{_state(item['stream_status'])} · 上次活动 {_time(item['last_stream_activity_at'])}")
        if item.get("workspace_id"):
            lines.append(f"空间 {clean(item['workspace_id'], 8)}")
        if item.get("last_error"):
            error = item["last_error"]
            lines.append(f"最近错误 {_time(error['at'])} · 响应状态 {_number(error['http_status'])}")
    return Page("\n".join(lines), nav + [[btn("刷新进程", "ops.instances"), btn("返回监控", "ops.alerts")]])


def _notifications(c, data):
    result = c.api("GET", "/admin/alert-notifications")
    config = {"disabled": "未启用", "ready": "配置就绪", "missing_bot": "缺少机器人",
              "missing_url": "缺少平台入口", "missing_recipients": "缺少接收人"}
    scan = {"never": "尚未扫描", "ok": "已完成", "partial": "部分检查无法判断", "unavailable": "无法读取"}
    states = {"pending": "待通知", "sending": "发送中", "sent": "已发送", "failed": "失败",
              "uncertain": "结果未知", "skipped": "已跳过"}
    errors = {"transition_ineligible": "接收人或条件变化", "telegram_rejected": "Telegram 拒绝通知",
              "send_unknown": "连接异常", "invalid_send_response": "无法确认响应", "send_interrupted": "发送中断"}
    lines = [
        f"告警通知 · {config.get(result['configuration_status'], '状态未知')}",
        f"平台接收人符合资格 {result['eligible_recipient_count']} / 配置 {result['configured_recipient_count']}",
        f"最近检查 {_time(result['last_scan_at'])} UTC · {scan.get(result['last_scan_status'], '未知')}",
        f"未解除 {result['active_count']} 项 · 最近 20 条通知",
    ]
    if not result["items"]:
        lines.append("暂无通知记录。")
    subset, nav = paginate(result["items"], data.get("page", 0), "ops.notifications")
    for item in subset:
        phase = "触发" if item["phase"] == "firing" else ("不再适用" if item["resolution"] == "not_required" else "解除")
        lines.append(f"\n{_time(item['created_at'])} · {phase} · {_alert(item['code'])[0]}")
        if item["channel_title"]:
            lines.append(clean(item["channel_title"]))
        lines.append(f"通知 {clean(item['recipient_name'], 30)} · {states.get(item['status'], '未知')}")
        if item["error_code"]:
            lines.append(errors.get(item["error_code"], "请核查通知状态。"))
    return Page("\n".join(lines), nav + [[btn("刷新通知", "ops.notifications"), btn("返回平台运行", "ops")]])


def _health(c):
    info = c.api("GET", "/admin/credential-health")
    status = {"healthy": "有成功记录", "unknown": "未知", "not_configured": "未配置",
              "authentication_rejected": "认证被拒绝，尚未恢复"}
    results = {"success": "请求成功", "authentication_rejected": "认证失败", "access_denied": "访问被拒绝",
               "rate_limited": "遭到限流", "unavailable": "未获得响应"}
    lines = ["平台凭据 · UTC", "仅显示已有请求结果，不主动验证。过去成功不保证当前可用。"]
    for item in info["items"]:
        provider = "X 官方接口" if item["provider"] == "x" else "Telegram 机器人"
        lines.append(f"\n{provider} · {status.get(item['status'], '未知')}")
        if item.get("scope") == "workspace_credentials":
            lines.append("已配置空间凭据，未汇总各空间的请求结果。")
        if item["observation_status"] == "stale":
            lines.append("记录已过时。")
        lines.append(f"最近 {_time(item['observed_at'])} · {results.get(item['last_result'], '暂无记录')}")
        lines.append(f"上次成功 {_time(item['last_success_at'])} · 上次认证失败 {_time(item['rejected_at'])}")
        if item["status"] == "authentication_rejected":
            lines.append("请维护人员检查服务器凭据和应用权限。")
    return Page("\n".join(lines), [[btn("刷新状态", "ops.health"), btn("返回平台运行", "ops")]])


def _usage(c, action):
    if action == "ops.usage.ask":
        return Page("确认查询全平台的 X 官方用量和余额？\n将使用服务器上的官方凭据，可能消耗请求额度。"
                    "5 分钟内重复查询会优先复用缓存。",
                    [[btn("确认查询", "ops.usage.refresh")], [btn("只看缓存", "ops.usage")]])
    info = (c.api("POST", "/admin/x-usage/refresh") if action == "ops.usage.refresh"
            else c.api("GET", "/admin/x-usage"))
    status = {"never": "尚未采样", "fresh": "近期采样", "partial": "数据不全", "stale": "旧数据",
              "error": "读取失败", "refreshing": "正在采样"}
    errors = {"access_denied": "请检查官方接口权限", "rate_limited": "已限流，请稍后重试",
              "local_request_limit": "已达本地每日上限", "invalid_response": "官方返回格式异常"}
    lines = ["X 官方用量与余额 · UTC", "— 表示未知。旧数据仅供参考，不能据此判断当前余额。"]
    rows = [[btn("重读缓存", "ops.usage"), btn("返回平台运行", "ops")]]
    if info["configuration_status"] != "ready":
        lines.append("服务器未启用官方采样或缺少凭据。")
    elif info["refreshing"]:
        lines.append("正在查询，请稍后重读缓存。")
    else:
        rows.insert(0, [btn("向 X 查询用量", "ops.usage.ask")])
    for key, label in (("tweets", "项目帖子"), ("credits", "余额（美元）")):
        item = info["items"][key]
        lines.append(f"\n{label} · {status.get(item['status'], '未知')} · {_time(item['fetched_at'])}")
        if item["error_code"]:
            lines.append(errors.get(item["error_code"], "查询未完成，请稍后重试。"))
        if item["next_attempt_at"]:
            lines.append(f"下次可查询 {_time(item['next_attempt_at'])}")
        values = item["data"] or {}
        if key == "tweets":
            lines.append(f"已用 {_number(values.get('project_usage'))} / 额度 {_number(values.get('project_cap'))}"
                         f" · 每月重置日 {_number(values.get('cap_reset_day'))}")
            for day in (values.get("daily_project_usage") or [])[-14:]:
                lines.append(f"{_time(day['date'])[:10]} · {_number(day['usage'])}")
        else:
            lines.append(f"总计 {_number(values.get('total_balance'))} · 预付 {_number(values.get('prepaid_balance'))}"
                         f" · 免费 {_number(values.get('free_balance'))}")
            for grant in (values.get("free_grants") or [])[:10]:
                lines.append(f"免费额度 {_number(grant['amount'])} · 到期 {_time(grant['expires_at'])}")
    thresholds = info["thresholds"]
    lines.append(f"\n提醒阈值 · 帖子 {_number(thresholds['tweet_usage_percent'], '%')} · "
                 f"余额 {_number(thresholds['credit_balance_usd'], ' 美元')}")
    for alert in info["alerts"]:
        lines.append(clean(alert["message"]))
    return Page("\n".join(lines), rows)


def render(c: Console, action: str, data: dict, text: str | None) -> Page:
    if action.partition(".")[0] == "ops" and not c.admin:
        raise MenuError("只有平台管理员能查看或修改平台运行设置。")
    if action.partition(".")[0] == "diagnostics" and not c.space:
        raise MenuError("请先选择工作空间。")
    if action == "diagnostics":
        return _diagnostics(c)
    if action == "diagnostics.alert":
        return _channel_alert(c, data)
    if action in ("diagnostics.key", "diagnostics.key.remove", "diagnostics.key.delete"):
        return _key(c, action, data)
    if action in ("ops", "ops.audit", "ops.errors"):
        return _ops(c, action, data)
    if action in ("ops.policy", "ops.policy.edit", "ops.policy.enter", "ops.policy.save"):
        return _policy(c, action, data, text)
    if action in ("ops.targets", "ops.search", "ops.pause", "ops.pause.save"):
        return _targets(c, action, data, text)
    if action in ("ops.metrics", "diagnostics.metrics"):
        return _metrics(c, action, data)
    if action == "ops.alerts":
        return _alerts(c, data)
    if action == "ops.instances":
        return _instances(c, data)
    if action == "ops.notifications":
        return _notifications(c, data)
    if action == "ops.health":
        return _health(c)
    if action in ("ops.usage", "ops.usage.ask", "ops.usage.refresh"):
        return _usage(c, action)
    raise MenuError("请重新打开运行管理或空间诊断。")

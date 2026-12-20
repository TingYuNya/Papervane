"""Private Telegram pages for one-use platform administrator keys."""
from datetime import UTC, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from apps import forward_keys as service

from .console_ui import Console, MenuError, Page, btn

_DAYS = (1, 7, 30, 90)
_LIMIT = 6
_STATUS = {"pending": "待兑换", "active": "已生效", "expired": "已到期", "revoked": "已撤销"}
_RIGHTS = "完整平台管理员权限，可管理所有用户和空间、继续发放私钥，转发免 5 分钟冷却。"
_REFRESH = "网页需重新登录，未完成的频道选择需重新发起。"


def _time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M 北京时间")


def _duration(days: int | None) -> str:
    return f"{days} 天" if days is not None else "永久"


def _expiry(expires_at: datetime | None) -> str:
    return f"有效至 {_time(expires_at)}" if expires_at else "永久有效"


def _settings(db: Session, c: Console) -> Page:
    state = service.forward_status(db, c.user["id"])
    back = [btn("返回空间设置", "settings") if c.space else btn("返回工作空间", "workspace")]
    if state["admin"]:
        return Page(f"你是平台管理员，{_expiry(state['expires_at'])}。\n{_RIGHTS}",
                    [[btn("私钥管理", "keys.manage")], back])
    return Page(
        "管理员私钥 · 普通用户\n同一账号跨频道每 5 分钟转发一帖，其他帖子排队。\n"
        f"兑换后，本人账号将获得{_RIGHTS}\n{_REFRESH}\n\n"
        "确认接受后，请在这里直接发送平台管理员给你的私钥，发送即兑换。"
        f"仅限 {service.KEY_PREFIX} 开头的私钥，切勿发送钱包私钥、密码或机器人令牌。"
        "机器人会尝试删除输入，请检查聊天记录并手动清理残留消息。",
        [back], prompt=btn("", "keys.redeem"),
    )


def _manage(db: Session, uid: str, offset: int) -> Page:
    state = service.forward_status(db, uid)
    page = service.list_keys(db, uid, offset=offset, limit=_LIMIT)
    lines = ["私钥管理 · 每把仅可兑换一次", "选择要授予的管理员期限，从兑换时开始计算。"]
    choices = [btn(_duration(days), "keys.review", days=days) for days in _DAYS]
    if not state["expires_at"]:
        choices.append(btn("永久", "keys.review", days=None))
    else:
        lines.append(f"你的授权和发出的私钥最晚于 {_time(state['expires_at'])} 失效。")
    rows = [choices[:2], choices[2:]]
    lines.append(f"\n发放记录 · 第 {offset // _LIMIT + 1} 页")
    if not page["items"]:
        lines.append("暂无记录。")
    for item in page["items"]:
        kid, status = item["id"], item["status"]
        who = item["redeemed_by_telegram_id"]
        label = f"#{kid[:8]} · {_duration(item['duration_days'])} · {_STATUS[status]}"
        lines.append(label + (f" · 用户 {who}" if who else ""))
        if status in {"pending", "active"}:
            lines.append("兑换截止 " + _time(item["redeem_before"]) if status == "pending"
                         else _expiry(item["expires_at"]))
            rows.append([btn(f"撤销 {label}", "keys.revoke", kid=kid, status=status, who=who, offset=offset)])
    nav = []
    if offset:
        nav.append(btn("上一页", "keys.manage", offset=offset - _LIMIT))
    if page["has_more"]:
        nav.append(btn("下一页", "keys.manage", offset=offset + _LIMIT))
    if nav:
        rows.append(nav)
    rows.append([btn("返回平台管理", "platform")])
    return Page("\n".join(lines), rows)


def _admin(db: Session, c: Console, action: str, data: dict, text: str | None) -> Page:
    uid = c.user["id"]
    offset = data.get("offset", 0)
    if action == "keys.manage":
        return _manage(db, uid, offset)
    back = [btn("返回私钥管理", "keys.manage", offset=offset)]
    if action == "keys.target":
        return Page("请单独发送领取人的 Telegram 数字 ID。请与本人核对，不要输入用户名、手机号或私钥。",
                    [back], prompt=btn("", "keys.recipient", days=data["days"]))
    if action in {"keys.review", "keys.recipient"}:
        days = data["days"]
        recipient = None
        if action == "keys.recipient":
            value = (text or "").strip()
            if (not 1 <= len(value) <= 16 or not value.isascii() or not value.isdecimal()
                    or value.startswith("0") or int(value) >= 2**52 or int(value) == c.user["telegram_id"]):
                raise MenuError("请重新发放，填写对方的 Telegram 数字 ID，不能填写自己的 ID。")
            recipient = int(value)
        state = service.forward_status(db, uid)
        limit = state["expires_at"]
        if not state["admin"] or (days is None and limit) or (days is not None and days not in _DAYS):
            raise MenuError("你不能发放该期限的私钥，请重新查看私钥管理。")
        cap = f"兑换和授权均不晚于你的到期时间 {_time(limit)}。" if limit else ""
        who = f"仅 Telegram 用户 {recipient}" if recipient else "第一个兑换者"
        rows = [] if recipient else [[btn("🔒 指定领取人", "keys.target", days=days)]]
        rows += [[btn("确认生成", "keys.create", days=days, request_id=str(uuid4()), recipient=recipient)], back]
        return Page(
            f"确认生成管理员私钥（{_duration(days)}）？\n"
            f"{who}将获得{_RIGHTS}\n"
            f"限 7 天内兑换一次，权限从兑换时生效。{cap}\n请仅私发给可信任的人。",
            rows,
        )
    if action == "keys.create":
        result = service.create_key(db, uid, data["days"], data["request_id"],
                                    recipient=data.get("recipient"), expected_grant=c.authority)
        item = result["record"]
        label = f"管理员私钥 #{item['id'][:8]} · {_duration(item['duration_days'])}"
        if data.get("recipient"):
            label += f"\n仅 Telegram 用户 {data['recipient']} 可以兑换。"
        if not result["code"]:
            return Page(f"{label} 已生成，无法再次查看。若未收到，请撤销后再生成。", [back])
        return Page(
            f"{label}\n兑换截止 {_time(item['redeem_before'])}。\n"
            "仅本条消息可复制私钥，复制后请删除消息。请让对方在「工作空间」→「空间设置」→"
            "「管理员私钥」中兑换。无空间时选「个人设置 · 管理员私钥」。若无法复制，请撤销并更新 Telegram 后重新生成。",
            [[btn("撤销这把私钥", "keys.revoke", kid=item["id"], status="pending", who=None)], back],
            copy_text=result["code"],
        )
    if action == "keys.revoke":
        person = f"（用户 {data['who']}）" if data["who"] else ""
        return Page(
            f"撤销私钥 #{data['kid'][:8]}{person}？\n"
            "该私钥及其派生的所有私钥和管理员权限都将失效。此操作不可恢复。",
            [[btn("确认撤销", "keys.disable", **data)], back],
        )
    if action == "keys.disable":
        service.revoke_key(db, uid, data["kid"], expected_status=data["status"])
        refresh = "\n受影响的用户需重新登录网页，未完成的频道选择需重新发起。" if data["who"] else ""
        return Page(f"已撤销私钥 #{data['kid'][:8]}。{refresh}", [back])
    raise MenuError("请重新打开私钥管理。")


def render(db: Session, c: Console, action: str, data: dict, text: str | None) -> Page:
    try:
        if action == "keys.settings":
            return _settings(db, c)
        if action == "keys.redeem":
            result = service.redeem_key(db, c.user["id"], text or "")
            return Page(f"已获得平台管理员权限，{_expiry(result['expires_at'])}。若私钥消息仍在，请手动删除。\n{_REFRESH}\n"
                        "点下方「主菜单」刷新身份，再从「更多功能」进入「平台管理」。")
        if not c.admin:
            raise MenuError("只有平台管理员可以管理私钥。")
        return _admin(db, c, action, data, text)
    except service.ForwardKeyError as exc:
        raise MenuError(str(exc)) from None

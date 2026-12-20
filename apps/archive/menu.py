"""Private, owner-only Telegram menu. Callback capabilities live for one page."""
from datetime import date, datetime, timedelta, timezone
import json
import re
import secrets
import sqlite3
import time

from apps.bot.telegram_api import TelegramApiError
from .engine import target

BJ = timezone(timedelta(hours=8))
KINDS = {"all": "全部", "original": "原帖", "replied_to": "回复", "retweeted": "转帖", "quoted": "引用"}
PHASE = {"scan": "扫描中", "preview": "待确认", "run": "发送中", "done": "已完成", "cancel": "已取消"}
STATE = {"ready": "排队", "sending": "发送中", "sent": "成功", "failed": "失败", "unknown": "待核对",
         "skip": "跳过", "cancel": "已取消"}


def interval(text, now=None):
    if not re.fullmatch(r"\d{4}-\d\d-\d\d +\d{4}-\d\d-\d\d", text):
        raise ValueError
    first, last = (date.fromisoformat(d) for d in text.split())
    now = (now or datetime.now(BJ)).astimezone(BJ)
    if not date(2006, 3, 21) <= first <= last <= now.date():
        raise ValueError
    start = datetime.combine(first, datetime.min.time(), BJ)
    end = min(datetime.combine(last + timedelta(days=1), datetime.min.time(), BJ), now - timedelta(seconds=30))
    if end <= start:
        raise ValueError
    return tuple(d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") for d in (start, end))


def local(iso):
    return datetime.fromisoformat(iso).astimezone(BJ).strftime("%Y-%m-%d %H:%M")


def status(job):
    if job["phase"] == "done" and job["note"]:
        return "已结束 · 待核对"
    return ("暂停 · " if job["paused"] and job["phase"] in ("scan", "run") else "") + PHASE[job["phase"]]


def receipt_summary(item):
    first, parts = item["receipt"], item["receipt_parts"]
    if not isinstance(parts, list) or not parts:
        return f"首条回执 #{first} · 总数未知" if first else ""
    ids = []
    for part in parts:
        if not isinstance(part, dict) or not isinstance(part.get("message_ids"), list):
            return "回执明细异常，请核对频道"
        ids.extend(n for n in part["message_ids"] if type(n) is int and 0 < n <= 2**63 - 1)
    summary = f"已收 {len(ids)} 条回执"
    if ids:
        summary += " · " + "、".join(f"#{n}" for n in ids[:5]) + ("…" if len(ids) > 5 else "")
    if not all(part.get("complete") is True for part in parts):
        summary += " · 回执不全"
    return summary


class Menu:
    def __init__(self, engine, pages):
        self.engine, self.pages = engine, pages
        self.bot = next(iter(engine.bots.values()))
        self.owner, self.store = engine.owner, engine.store
        self.draft, self.actions, self.field = {}, {}, None
        self.expiry = 0

    def page(self, title, choices=(), field=None):
        self.actions = {}
        self.expiry = time.monotonic() + 600
        self.field = field
        rows = []
        for label, *action in choices:
            nonce = secrets.token_urlsafe(12)
            self.actions[nonce] = action
            rows.append([{"text": label, "callback_data": nonce}])
        self.bot.api.call("sendMessage", chat_id=self.owner, text=title, reply_markup={"inline_keyboard": rows},
                          link_preview_options={"is_disabled": True})

    def home(self, tip=""):
        self.draft = {}
        missing = self.engine.configured - len(self.engine.bots)
        if missing:
            tip = (tip + f"\n有 {missing} 个发送机器人正在核验或不可用。持续异常请检查配置并重启。").strip()
        self.page((tip + "\n" if tip else "") + "📦 Papervane · 自托管历史搬运",
                  [("➕ 新建搬运", "new", 0), ("📋 任务与日志", "list", 0)])

    def handle(self, update):
        query = update.get("callback_query")
        message = (query or {}).get("message") if query else update.get("message")
        if not isinstance(message, dict):
            return
        actor = (query or message).get("from", {})
        chat = message.get("chat", {})
        if (chat.get("type") != "private" or chat.get("id") != self.owner or actor.get("id") != self.owner
                or actor.get("is_bot") is not False):
            return
        if query:
            if message.get("from", {}).get("id") != self.bot.id:
                return
            action = self.actions.get(query.get("data"))
            if not action or time.monotonic() >= self.expiry:
                self.bot.api.call("answerCallbackQuery", callback_query_id=query["id"], text="按钮已失效，请使用最新菜单")
                return
            self.actions, self.field = {}, None
            # Stop requests take effect even when Telegram cannot dismiss its spinner.
            if action[0] in ("pause", "cancel"):
                self.store.action(action[1], action[0])
                action = ["detail", action[1]]
            try:
                self.bot.api.call("answerCallbackQuery", callback_query_id=query["id"])
            except TelegramApiError:
                if action[0] != "detail":
                    self.home("按钮应答失败，请核对任务状态。")
                    return
            self.click(*action)
        elif message.get("text"):
            text = message["text"].strip()
            if not self.field or time.monotonic() >= self.expiry or text in ("开始", "/start", "取消"):
                self.home()
            else:
                self.input(text)

    def input(self, text):
        back = [("🏠 放弃并返回", "home")]
        if self.field == "channel":
            if not re.fullmatch(r"@[a-zA-Z0-9_]{5,32}|-100[0-9]{5,13}", text):
                self.page("请输入频道 @用户名 或 -100 开头的频道 ID。", back, self.field)
                return
            try:
                cid = target(self.engine.bots[self.draft["bot"]], self.owner,
                             text if text.startswith("@") else int(text))
            except (PermissionError, TelegramApiError):
                self.page("无法核验，请确认你与所选机器人均为可发帖的频道管理员，重新输入频道。", back, self.field)
                return
            self.draft["channel"] = cid
            self.page(f"📡 已确认频道 {cid}\n请输入公开 X 账号，例如 @example", back, "username")
        elif self.field == "username":
            if not re.fullmatch(r"@?[a-zA-Z0-9_]{1,15}", text):
                self.page("请输入 X 用户名，限 1–15 位英文字母、数字或下划线。", back, self.field)
                return
            self.draft["username"] = text.removeprefix("@")
            self.page("📆 输入起止日期，按北京时间包含首尾两天。例如 2025-01-01 2025-01-31", back, "dates")
        elif self.field == "dates":
            try:
                self.draft["start"], self.draft["end"] = interval(text)
            except ValueError:
                self.page("请按先后顺序填写两个日期，最晚到今天。例如 2025-01-01 2025-01-31", back, self.field)
                return
            self.page("选择帖子类型", [(title, "kind", k) for k, title in KINDS.items()] + back)

    def summary(self, row):
        bot = self.engine.bots.get(row["bot"])
        sender = "@" + bot.username if bot else "机器人未配置"
        return (f"@{row['username']} · {KINDS[row['kind']]} → {row['channel']}\n"
                f"{sender} · 北京时间\n{local(row['start'])} 至 {local(row['end'])} 前")

    def click(self, verb, arg=None, offset=0):
        home = [("🏠 主菜单", "home")]
        if verb == "home":
            self.home()
        elif verb == "new":
            self.draft = {}
            bots = list(self.engine.bots.values())
            rows = [("🤖 @" + bot.username, "bot", bot.id) for bot in bots[arg:arg+8]]
            if arg:
                rows.append(("上一页", "new", arg-8))
            if len(bots) > arg + 8:
                rows.append(("下一页", "new", arg+8))
            self.page("选择发帖机器人", rows + home)
        elif verb == "bot":
            self.draft["bot"] = arg
            self.page("📡 输入目标频道 @用户名 或 -100 开头的频道 ID。", [("🏠 放弃并返回", "home")], "channel")
        elif verb == "kind":
            self.draft["kind"] = arg
            rows = [("🔎 免费扫描", "create", "free")]
            if self.engine.bearer:
                rows.append(("💳 付费扫描", "pay"))
            self.page(self.summary(self.draft) + "\n免费来源可能不完整。扫描后还需确认发送。", rows + home)
        elif verb == "pay":
            row = self.store.get(arg) if arg else self.draft
            self.page(self.summary(row) + f"\n💳 X 将按用量收费。最多再查 {self.pages} 页，每页查一次账号和最多 100 帖。"
                      "筛选、取消也可能产生费用。", [("确认付费扫描", "more" if arg else "create",
                                                  arg or "paid")] + home)
        elif verb == "create":
            try:
                key = self.store.create(dict(self.draft, mode=arg), self.pages)
            except sqlite3.IntegrityError:
                self.home("该频道已有任务。请先完成或取消旧任务。")
                return
            self.draft = {}
            self.detail(key)
        elif verb == "list":
            jobs = self.store.list(arg)
            rows = [(f"#{j['id']} @{j['username']} · {status(j)}", "detail", j["id"]) for j in jobs[:6]]
            if arg:
                rows.append(("上一页", "list", arg-6))
            if len(jobs) > 6:
                rows.append(("下一页", "list", arg+6))
            self.page("📋 搬运任务" if jobs else "暂无任务", rows + home)
        elif verb == "discard":
            self.page("确认取消？已发内容保留，尚未发送的内容将清除。在途请求可能已送达。",
                      [("确认取消", "cancel", arg), ("返回", "detail", arg)])
        else:
            if verb != "detail":
                self.store.action(arg, verb, self.pages)
            self.detail(arg, offset)

    def detail(self, key, offset=0):
        j = self.store.get(key)
        stats, items = self.store.describe(key, offset)
        lines = [f"#{key} · {status(j)} · " + ("付费" if j["mode"] == "paid" else "免费"),
                 self.summary(j), f"已扫 {j['pages']} 页 · 无效或受限 {j['skipped']} 条",
                 " · ".join(f"{STATE[k]} {v}" for k, v in stats.items()), j["note"]]
        if j["phase"] == "preview":
            lines.append("将按时间从早到晚发送，请核对频道和数量。" if stats.get("ready")
                         else "没有可发送的帖子。请取消以释放频道。")
        for item in items[:8]:
            lines.append(f"{local(item['stamp'])} · {item['post']} · {STATE[item['state']]} {item['note']}")
            if summary := receipt_summary(item):
                lines.append(f"  {summary}")
            if j["phase"] == "preview" and item["body"]:
                body = json.loads(item["body"])
                excerpt = " ".join(body["text"].split())[:92]
                lines.append(f"  {excerpt} · {len(body['media'])} 个附件" if not body["capture_required"]
                             else "  将尝试公开网页截图")
        rows = []
        if j["phase"] == "preview" and stats.get("ready"):
            rows.append(("✅ 确认发送", "send", key))
        if j["phase"] in ("run", "scan"):
            if not j["paused"]:
                rows.append(("⏸ 暂停", "pause", key))
            elif j["phase"] == "scan" and j["mode"] == "paid" and not j["budget"]:
                rows.append(("💳 继续付费扫描", "pay", key))
            else:
                rows.append(("▶️ 继续", "resume", key))
        if offset:
            rows.append(("上一页记录", "detail", key, offset-8))
        if len(items) > 8:
            rows.append(("下一页记录", "detail", key, offset+8))
        rows.append(("🔄 刷新进度", "detail", key, offset))
        if j["phase"] not in ("done", "cancel"):
            rows.append(("取消任务", "discard", key))
        self.page("\n".join(filter(None, lines)), rows + [("📋 任务与日志", "list", 0), ("🏠 主菜单", "home")])

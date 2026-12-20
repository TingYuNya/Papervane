"""Bound private update work on the single Telegram poller, before SQL and external reads."""
from __future__ import annotations

import logging
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass

LOG = logging.getLogger("telegram-bot")
PREFIX = "guard."
IDLE = 900
LIMIT = 4096
LIFETIME = 90
COOLDOWN = 30


@dataclass
class Bucket:
    capacity: int
    rate: float
    last: float = 0
    tokens: float | None = None

    def take(self, now: float) -> bool:
        balance = self.capacity if self.tokens is None else self.tokens
        self.tokens = min(self.capacity, balance + max(0, now - self.last) * self.rate)
        self.last = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


@dataclass
class Challenge:
    message: int
    keys: set[str]
    answer: str
    expires: float


@dataclass
class Visitor:
    seen: float
    budget: Bucket
    known: bool = False
    blocked: bool = False
    retry_at: float = 0
    cleared_until: float = 0
    question: Challenge | None = None


class FloodGuard:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.visitors: OrderedDict[int, Visitor] = OrderedDict()
        # Separate budgets for new contacts, recent members and challenge traffic.
        self.work = (Bucket(4, 0.5), Bucket(16, 6))
        self.prompts = (Bucket(3, 1), Bucket(2, 1))
        self.answers = Bucket(4, 1)
        self.notices = Bucket(2, 1)
        self.dropped = 0
        self.next_log = 0.0

    def member(self, uid: int) -> None:
        # A scheduling hint only. Never used to authorize the user or skip the gate.
        visitor = self.visitors.get(uid)
        if visitor and not visitor.known:
            visitor.known = True
            visitor.budget = Bucket(8, 1)

    def surge(self, updates, now):
        """Challenge cold contacts early if a private inbox backlog is already visible."""
        cold = 0
        for event in updates:
            if not isinstance(event, dict):
                continue
            callback = event.get("callback_query")
            item = callback.get("message") if isinstance(callback, dict) else event.get("message")
            chat = item.get("chat") if isinstance(item, dict) else None
            if not isinstance(chat, dict) or chat.get("type") != "private" or type(chat.get("id")) is not int:
                continue
            visitor = self.visitors.get(chat["id"])
            if not visitor or not visitor.known or now - visitor.seen >= IDLE:
                cold += 1
                if cold >= 12:
                    return True
        return False

    def _drop(self, now):
        self.dropped += 1
        if now >= self.next_log:
            LOG.warning("bot flood protection dropped=%d", self.dropped)
            self.next_log = now + 30
            self.dropped = 0

    def _ask(self, bot, uid, visitor):
        # No answer or user ID is encoded in the opaque callback handles.
        a, b = 10 + secrets.randbelow(40), 2 + secrets.randbelow(9)
        start = a + b - secrets.randbelow(6)
        choices = list(range(start, start + 6))
        secrets.SystemRandom().shuffle(choices)
        buttons = [{"text": str(n), "callback_data": PREFIX + secrets.token_urlsafe(12)} for n in choices]
        result = bot.api.call(
            "sendMessage", chat_id=uid, protect_content=True,
            text=(f"🛡 操作较多，请点选 {a} + {b} 的答案。\n"
                  "90 秒内有效。答对后回到入口，刚才的操作不会执行。答错请等 30 秒再发「开始」。"),
            reply_markup={"inline_keyboard": [buttons[:3], buttons[3:]]},
        )
        mid = result.get("message_id") if isinstance(result, dict) else None
        if type(mid) is int and mid > 0:
            visitor.question = Challenge(mid, {x["callback_data"] for x in buttons},
                                         buttons[choices.index(a + b)]["callback_data"], self.clock() + LIFETIME)

    def _answer(self, bot, visitor, callback, now):
        question = visitor.question if visitor else None
        key = callback["data"]
        mid = callback["message"].get("message_id")
        if (not question or key not in question.keys or type(mid) is not int or mid != question.message
                or not self.answers.take(now)):
            self._drop(now)
            return None
        visitor.question = None
        expired = self.clock() >= question.expires
        if expired:
            notice = "验证已过期，请发「开始」重新验证。"
        elif key != question.answer:
            visitor.retry_at = self.clock() + COOLDOWN
            notice = "答案有误，请等 30 秒再发「开始」。"
        else:
            notice = "验证通过，正在返回入口。"
        bot.api.call("answerCallbackQuery", callback_query_id=callback["id"], text=notice)
        if expired or key != question.answer:
            return None
        uid = callback["from"]["id"]
        # Clear even if the subsequent membership check fails or the menu is busy.
        bot.console.cancel_selection(uid)
        visitor.blocked = False
        visitor.cleared_until = now + LIFETIME
        visitor.budget.tokens = 2
        visitor.budget.last = now
        # Never replay the triggering button, text, deep link or channel picker.
        return {"message": {"from": callback["from"], "chat": callback["message"]["chat"], "text": "开始"}}

    def screen(self, bot, event, now, surge):
        """Use receipt time for rates so a slow batch cannot refill its own buckets."""
        callback = event.get("callback_query")
        message = callback["message"] if callback else event["message"]
        uid = (callback or message)["from"]["id"]
        while self.visitors and now - next(iter(self.visitors.values())).seen >= IDLE:
            self.visitors.popitem(last=False)
        visitor = self.visitors.get(uid)
        if callback and callback["data"].startswith(PREFIX):
            return self._answer(bot, visitor, callback, now)
        if visitor is None and len(self.visitors) >= LIMIT:
            self._drop(now)
            return None
        visitor = visitor or Visitor(now, Bucket(3, 0.2))
        eligible = not surge or visitor.known or now < visitor.cleared_until
        allowed = (eligible and not visitor.blocked and visitor.budget.take(now)
                   and self.work[visitor.known].take(now))
        if not allowed:
            self._drop(now)
            visitor.blocked = True
            bot.console.dismiss(uid)
            if (visitor.retry_at > self.clock() or (visitor.question and self.clock() < visitor.question.expires)
                    or not self.prompts[visitor.known].take(now)):
                return None
        visitor.seen = now
        self.visitors[uid] = visitor
        self.visitors.move_to_end(uid)
        if not allowed:
            visitor.question = None
            self._ask(bot, uid, visitor)
            return None
        return event

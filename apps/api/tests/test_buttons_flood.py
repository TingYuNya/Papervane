"""Offline private flooding, recovery and Telegram polling checkpoints."""
import re

import pytest
from sqlalchemy import select

from apps.api.app.db import BotPollState, TelegramUser
from apps.api.tests.test_bot_service import private_message
from apps.api.tests.test_buttons_access import GateChat
from apps.api.tests.test_buttons_binding import _shared_update
from apps.bot import flood
from apps.bot.access import CHECK
from apps.bot.telegram_api import TelegramApiError


@pytest.fixture
def chat(app, settings):
    chat = GateChat(app, settings)
    chat.now = 100.0
    chat.bot.flood.clock = lambda: chat.now
    return chat


def puzzle(chat):
    page = chat.last
    assert page["protect_content"] and "🛡" in page["text"]
    a, b = re.search(r"(\d+) \+ (\d+)", page["text"]).groups()
    buttons = [x for row in page["reply_markup"]["inline_keyboard"] for x in row]
    assert len({x["callback_data"] for x in buttons}) == 6
    right = [x for x in buttons if int(x["text"]) == int(a) + int(b)]
    assert len(right) == 1
    wrong = next(x for x in buttons if x not in right)
    return right[0]["callback_data"], wrong["callback_data"], chat.serial


def burst(chat):
    for _ in range(4):
        chat.say("开始")
    return puzzle(chat)


def test_callback_bound_to_sender_message_and_one_use(chat, app):
    answer, _, mid = burst(chat)
    before = len(chat.calls), len(chat.checked)
    chat.callback(answer, mid + 1)
    chat.callback(flood.PREFIX + "fake", mid)
    chat.uid += 1
    chat.callback(answer, mid)
    chat.uid -= 1
    chat.callback(CHECK, mid)
    chat.bot.process_update(_shared_update(chat.uid, 7))
    assert before == (len(chat.calls), len(chat.checked))
    chat.callback(answer, mid)
    assert "验证加入" in chat.last["text"]
    with app.state.database.session_factory() as db:
        assert not db.scalar(select(TelegramUser))
    before = len(chat.calls), len(chat.checked)
    chat.callback(answer, mid)
    assert before == (len(chat.calls), len(chat.checked))
    chat.join()
    chat.verify()
    assert "自动转发" in chat.last["text"]


def test_wrong_answer_cooldown_and_expiration(chat):
    answer, wrong, mid = burst(chat)
    chat.callback(wrong, mid)
    assert "30 秒" in chat.calls[-1][1]["text"]
    size = len(chat.calls)
    chat.callback(answer, mid)
    chat.now += 29
    chat.say("开始")
    assert len(chat.calls) == size
    chat.now += 1
    chat.say("开始")
    fresh, _, mid = puzzle(chat)
    assert fresh != answer
    chat.now += 90
    chat.callback(fresh, mid)
    assert "过期" in chat.calls[-1][1]["text"]
    chat.say("开始")
    current, _, mid = puzzle(chat)
    chat.join()
    chat.callback(current, mid)
    assert "自动转发" in chat.last["text"]


def test_challenge_does_not_replay_an_old_menu_or_binding(chat, monkeypatch):
    chat.join()
    chat.say("开始")
    for _ in range(8):
        chat.say("🏠 主菜单")
    old, mid = chat.key("connect"), chat.view.message_id
    opened = []
    monkeypatch.setattr(chat.bot, "_handle_connect", lambda *a, **kw: opened.append(True))
    chat.callback(old, mid)
    answer, _, question = puzzle(chat)
    assert not chat.view.choices
    chat.callback(answer, question)
    assert "自动转发" in chat.last["text"]
    chat.callback(old, mid)
    assert not opened


def test_single_account_spam_has_constant_api_cost_and_redacted_logs(chat, caplog):
    burst(chat)
    before = len(chat.calls), len(chat.checked)
    for _ in range(10000):
        chat.say("private-synthetic-message")
    assert before == (len(chat.calls), len(chat.checked))
    assert len(chat.bot.flood.visitors) == 1
    assert "private-synthetic-message" not in caplog.text
    assert caplog.text.count("flood protection") == 1


def test_cold_batch_skips_lookups_coalesces_cursor_and_preserves_channel_events(chat, app, monkeypatch):
    bot = chat.bot
    bot.initialize()
    monkeypatch.setattr(bot, "check_permissions_if_due", lambda: None)
    checkpoints, changes = [], []
    save = bot._checkpoint
    monkeypatch.setattr(bot, "_checkpoint", lambda offset: (checkpoints.append(offset), save(offset)))
    monkeypatch.setattr(bot, "_handle_my_chat_member", changes.append)
    for batch in range(100):
        start = batch * 100 + 1
        chat.updates = [private_message("/start", user_id=i, update_id=i) for i in range(start, start + 100)]
        assert bot.poll_once() == 100
    assert not chat.checked
    assert len([m for m, _ in chat.calls if m == "sendMessage"]) == 3
    assert len(bot.flood.visitors) == 3
    assert checkpoints == list(range(101, 10002, 100))
    change = {"chat": {"type": "channel"}}
    chat.updates.append({"update_id": 10001, "my_chat_member": change})
    assert bot.poll_once() == 1 and changes == [change]
    assert bot.poll_once() == 0
    with app.state.database.session_factory() as db:
        assert not db.scalar(select(TelegramUser))
        assert db.get(BotPollState, "telegram-bot").next_update_id == 10002


def test_known_member_has_reserved_capacity_during_surge(chat, monkeypatch):
    chat.join()
    chat.say("开始")
    monkeypatch.setattr(chat.bot, "check_permissions_if_due", lambda: None)
    chat.bot.initialize()
    chat.updates = [private_message("/start", user_id=i, update_id=i) for i in range(1, 100)]
    chat.updates.append(private_message("📡 频道管理", user_id=chat.uid, update_id=100))
    assert chat.bot.poll_once() == 100
    assert "Telegram 频道" in chat.last["text"] and chat.last["chat_id"] == chat.uid


def test_state_bound_and_idle_recovery(chat, monkeypatch):
    monkeypatch.setattr(flood, "LIMIT", 2)
    for i in range(1, 21):
        chat.bot.process_update(private_message("/start", user_id=i))
    assert len(chat.checked) == 12 and len(chat.bot.flood.visitors) == 2
    chat.now += flood.IDLE
    chat.say("开始")
    assert list(chat.bot.flood.visitors) == [chat.uid]


def test_slow_batch_and_rejected_ack_cannot_unlock(chat, monkeypatch):
    original = chat.call

    def slow(method, **kw):
        if method == "answerCallbackQuery":
            raise TelegramApiError(method, 400, "stale")
        if method == "sendMessage":
            chat.now += 5
        return original(method, **kw)

    monkeypatch.setattr(chat, "call", slow)
    monkeypatch.setattr(chat.bot, "check_permissions_if_due", lambda: None)
    chat.bot.initialize()
    chat.updates = [private_message("/start", update_id=i) for i in range(1, 5)]
    assert chat.bot.poll_once() == 4
    answer, _, mid = puzzle(chat)
    with pytest.raises(TelegramApiError):
        chat.callback(answer, mid)
    chat.join()
    chat.say("开始")
    assert puzzle(chat)[0] != answer


def test_repeated_inline_callbacks_and_unsupported_updates_are_cheap(chat):
    for i in range(200):
        chat.bot.process_update({"callback_query": {"id": str(i), "inline_message_id": "inline", "data": "x"}})
        chat.bot.process_update(private_message(""))
        chat.callback(flood.PREFIX + "unknown", 101)
        chat.callback("invalid.callback", 101)
    assert len(chat.calls) == 2 and not chat.checked and not chat.bot.flood.visitors


def test_throttled_challenge_checkpoints_only_seen_updates(chat, app, monkeypatch):
    chat.bot.initialize()
    original = chat.call

    def throttle(method, **params):
        if method == "sendMessage":
            raise TelegramApiError(method, 429, "limited")
        return original(method, **params)

    monkeypatch.setattr(chat, "call", throttle)
    chat.updates = [private_message("/start", user_id=i, update_id=i) for i in range(1, 17)]
    with pytest.raises(TelegramApiError):
        chat.bot.poll_once()
    with app.state.database.session_factory() as db:
        assert db.get(BotPollState, "telegram-bot").next_update_id == 2
    assert not chat.checked
    monkeypatch.setattr(chat, "call", original)
    assert chat.bot.poll_once() == 15 and chat.bot.poll_once() == 0
    assert not chat.checked

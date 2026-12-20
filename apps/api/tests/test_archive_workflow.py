"""Exercise the real buttons, page/store boundary and Telegram plan with local doubles."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import secrets
import sqlite3
import threading

import pytest

from apps.archive import engine, menu
from apps.archive.__main__ import identify, settings
from apps.archive.engine import Bot, Engine
from apps.archive.menu import Menu, interval
from apps.archive.store import Store
from apps.archive.source import fetch_page
from apps.bot.telegram_api import TelegramApiError
from apps.worker.media import MediaCache
from apps.x_api import XPostEnvelope, XApiError

OWNER = 501
CHAT = -100111111
DRAFT = dict(bot=99101, username="example", channel=CHAT, kind="all", mode="free",
             start="2024-12-31T16:00:00Z", end="2025-01-31T16:00:00Z")


def post(number=1, text="example", when="2025-01-01T00:00:00Z", **extra):
    return XPostEnvelope(dict(id=str(number), author_id="5011", text=text, created_at=when, **extra), {})


class Local:
    def __init__(self):
        self.pages, self.sent, self.errors = [], [], []
        self.allowed = True

    def call(self, method, **kw):
        if method == "getChat":
            return {"id": CHAT if isinstance(kw["chat_id"], str) else kw["chat_id"], "type": "channel"}
        if method == "getChatMember":
            return {"status": "administrator", "user": {"id": kw["user_id"]}, "can_post_messages": self.allowed}
        if method == "answerCallbackQuery":
            return True
        if method == "sendMessage" and kw["chat_id"] == OWNER:
            self.pages.append(kw)
        else:
            assert kw["chat_id"] < 0 and method == "sendMessage"
            self.sent.append(kw)
            if self.errors:
                error = self.errors.pop(0)
                if error:
                    raise error
        return {"message_id": len(self.sent) + 1, "chat": {"id": kw["chat_id"]}}


@pytest.fixture
def ui(tmp_path, monkeypatch):
    api = Local()
    bots = {k: Bot(k, f"archive{k}bot", api) for k in (99101, 99102)}
    app = Engine(Store(tmp_path, OWNER), OWNER, bots, "", MediaCache(tmp_path / "cache"))
    monkeypatch.setattr(engine.source, "fetch_page", lambda j, b, **kw: ([post()], None, "5011"))
    return Menu(app, 1)


def message(ui, text, actor=OWNER):
    ui.handle({"message": {"from": {"id": actor, "is_bot": False}, "chat": {"id": actor, "type": "private"},
                           "text": text}})


def button(ui, label, *, actor=OWNER):
    page = ui.bot.api.pages[-1]
    action = next(b[0] for b in page["reply_markup"]["inline_keyboard"] if label in b[0]["text"])
    return {"callback_query": {"id": "test", "from": {"id": actor, "is_bot": False}, "data": action["callback_data"],
                               "message": {"chat": {"id": OWNER, "type": "private"}, "from": {"id": ui.bot.id}}}}


def click(ui, label):
    ui.handle(button(ui, label))


def wizard(ui):
    message(ui, "开始")
    click(ui, "新建搬运")
    click(ui, "99101")
    message(ui, "invalid")
    assert ui.field == "channel"
    message(ui, "@example")
    message(ui, "bad name")
    assert ui.field == "username"
    message(ui, "@example")
    message(ui, "2025-02-31 2025-01-01")
    assert ui.field == "dates"
    message(ui, "2025-01-01 2025-01-31")
    click(ui, "全部")


def advance(ui, key=1):
    with ui.store.connect() as db:
        db.execute("UPDATE job SET due=0 WHERE id=?", (key,))
    ui.engine.tick(key)


def test_end_to_end_buttons_and_order(ui, monkeypatch):
    def fetch(j, b, **kw):
        assert not b
        if j["cursor"]:
            assert j["author"] == "5011"
            return [post(2, "first"), post(10, "second"), post(11, "last", "2025-01-30T01:01:01Z")], None, "5011"
        return [post(11, "last", "2025-01-30T01:01:01Z"), post(1, "too late", DRAFT["end"])], "page2", "5011"
    monkeypatch.setattr(engine.source, "fetch_page", fetch)
    wizard(ui)
    token = button(ui, "免费扫描")
    ui.handle(token)
    ui.handle(token)
    assert len(ui.store.list()) == 1
    click(ui, "暂停")
    advance(ui)
    assert ui.store.get(1)["pages"] == 0
    click(ui, "继续")
    advance(ui)
    advance(ui)
    advance(ui)
    assert not ui.bot.api.sent
    click(ui, "刷新进度")
    assert "排队 3" in ui.bot.api.pages[-1]["text"]
    click(ui, "确认发送")
    advance(ui)
    click(ui, "暂停")
    advance(ui)
    assert len(ui.bot.api.sent) == 1
    click(ui, "继续")
    for _ in range(3):
        advance(ui)
    click(ui, "任务与日志")
    click(ui, "#1")
    assert "成功 3" in ui.bot.api.pages[-1]["text"]
    assert [m["text"].splitlines()[0] for m in ui.bot.api.sent] == ["first", "second", "last"]
    assert all("北京时间" in m["text"] and "在 X 查看原帖" in m["text"] and
               "reply_markup" not in m for m in ui.bot.api.sent)
    ui.store.create(DRAFT, 1)
    advance(ui, 2)
    advance(ui, 2)
    assert ui.store.describe(2)[0] == {"skip": 3}


def test_owner_only_old_and_expired_buttons(ui, monkeypatch):
    message(ui, "开始", OWNER + 1)
    assert not ui.bot.api.pages
    wizard(ui)
    ui.handle(button(ui, "免费扫描", actor=OWNER+1))
    token = button(ui, "免费扫描")
    token["callback_query"]["message"]["from"]["id"] += 1
    ui.handle(token)
    token = button(ui, "免费扫描")
    token["callback_query"]["message"]["chat"]["type"] = "group"
    ui.handle(token)
    ui.expiry = 0
    click(ui, "免费扫描")
    assert not ui.store.list()


def test_paid_confirm_required_each_batch(ui, monkeypatch):
    calls = []
    def fetch(j, b, **kw):
        calls.append(j["cursor"])
        return [post(len(calls))], "next" if len(calls) == 1 else None, "5011"
    monkeypatch.setattr(engine.source, "fetch_page", fetch)
    ui.engine.bearer = secrets.token_urlsafe()
    wizard(ui)
    click(ui, "付费扫描")
    assert not ui.store.list()
    click(ui, "确认付费扫描")
    advance(ui)
    advance(ui)
    assert calls == [None]
    click(ui, "刷新进度")
    click(ui, "继续付费扫描")
    assert calls == [None]
    click(ui, "确认付费扫描")
    advance(ui)
    assert calls == [None, "next"] and not ui.bot.api.sent
    click(ui, "刷新进度")
    click(ui, "取消任务")
    click(ui, "确认取消")
    assert ui.store.get(1)["phase"] == "cancel"
    with ui.store.connect() as db:
        assert not db.execute("SELECT body FROM item WHERE body IS NOT NULL").fetchall()


def ready(ui, **changes):
    key = ui.store.create(dict(DRAFT, **changes), 1)
    advance(ui, key)
    ui.store.action(key, "send")
    return key


def test_restart_blocks_replay_across_bots(ui, tmp_path):
    key = ready(ui)
    assert ui.store.boundary(key, "1")
    ui.store.receipt(key, "1", 600)
    recovered = Store(tmp_path, OWNER)
    assert recovered.describe(key)[0] == {"unknown": 1}
    advance(ui)
    other = ready(ui, bot=99102)
    assert recovered.describe(other)[0] == {"skip": 1}
    assert not ui.bot.api.sent
    with pytest.raises(ValueError):
        Store(tmp_path, OWNER + 1)


def test_missing_commit_without_restart_is_not_success(ui, monkeypatch):
    key = ready(ui)
    with monkeypatch.context() as patch:
        def busy(*args):
            raise sqlite3.OperationalError("busy")
        patch.setattr(ui.store, "finish", busy)
        advance(ui)
    assert ui.store.describe(key)[0] == {"sending": 1}
    ui.store.action(key, "resume")
    advance(ui)
    stats, logs = ui.store.describe(key)
    assert stats == {"unknown": 1} and logs[0]["receipt"] and not logs[0]["body"]
    assert "待核对" in menu.status(ui.store.get(key)) and len(ui.bot.api.sent) == 1


@pytest.mark.parametrize("first,second", [("201", "301"), ("301", "201"), ("301", "302")])
def test_repost_across_providers(ui, first, second):
    def append(number):
        free = number == "201"
        key = ui.store.create(dict(DRAFT, mode="free" if free else "paid"), 1)
        event = post(number, referenced_tweets=[{"type": "retweeted", "id": "201"}],
                     repost_uses_original_id=free)
        ui.store.append(ui.store.get(key), "5011", None, *engine.select_posts(DRAFT, [event]))
        return key
    key = append(first)
    ui.store.action(key, "send")
    ui.store.finish(key, first, "sent", "")
    assert ui.store.oldest(key) is None
    expected = "skip" if "201" in (first, second) else "ready"
    assert ui.store.describe(append(second))[0] == {expected: 1}


def test_slow_secondary_identity_does_not_hold_controller_or_another_sender(ui, monkeypatch):
    from apps.archive import __main__ as main
    waiting, release, registered = threading.Event(), threading.Event(), threading.Event()
    def lookup(token):
        uid = int(token.partition(":")[0])
        if uid == 99103:
            waiting.set()
            assert release.wait(5)
            raise TimeoutError
        registered.set()
        return Bot(uid, "healthybot", ui.bot.api)
    monkeypatch.setattr(main, "_identify", lookup)
    try:
        checks = main.load_senders(ui.engine, [str(i) + ":" + secrets.token_urlsafe(26) for i in (99103, 99104)])
        assert waiting.wait(2) and registered.wait(2)
        assert 99103 in ui.engine.pending_bots
        ui.home()
        assert "正在核验" in ui.bot.api.pages[-1]["text"]
        key = ready(ui)
        advance(ui, key)
        assert ui.store.describe(key)[0] == {"sent": 1}
    finally:
        release.set()
    for check in checks:
        check.result(timeout=3)
    assert not ui.engine.pending_bots and 99104 in ui.engine.bots and 99103 not in ui.engine.bots


def test_readers_do_not_need_writer_lock(ui):
    key = ui.store.create(DRAFT, 1)
    with ui.store.connect() as writer:
        writer.execute("UPDATE job SET paused=1 WHERE id=?", (key,))
        assert ui.store.get(key)["paused"] == 0
        assert ui.store.due()[0]["id"] == key
        assert ui.store.list()[0]["id"] == key
        assert ui.store.describe(key) == ({}, [])
    assert ui.store.get(key)["paused"] == 1


def test_storage_busy_does_not_stop_controller_or_replay(ui, monkeypatch):
    from apps.archive.__main__ import poll
    from unittest.mock import Mock
    offsets = []
    def updates(method, **params):
        if method == "getUpdates":
            offsets.append(params["offset"])
            return [{"update_id": 10}] if not params["offset"] else []
        ui.bot.api.pages.append(params)
    monkeypatch.setattr(ui.bot.api, "call", updates)
    monkeypatch.setattr(ui, "handle", Mock(side_effect=sqlite3.OperationalError("busy")))
    scheduler = Mock()
    scheduler.is_alive.side_effect = [True, True, False]
    with pytest.raises(RuntimeError, match="queue stopped"):
        poll(ui, scheduler)
    assert offsets == [0, 11] and ui.handle.call_count == 1
    assert "核对任务" in ui.bot.api.pages[-1]["text"]


def test_optional_bots_isolated(monkeypatch, capsys):
    tokens = [str(i) + ":" + secrets.token_urlsafe(26) for i in range(99101, 99104)]
    env = dict(ARCHIVE_OWNER_ID=str(OWNER), ARCHIVE_BOT_TOKENS=",".join([*tokens, "invalid"]))
    replies = iter([99101, None, 99103])
    def reply(*args):
        bot = next(replies)
        if not bot:
            raise TimeoutError(tokens[1])
        return {"id": bot, "username": "examplebot", "is_bot": True}
    monkeypatch.setattr("apps.archive.__main__.TelegramApi.call", reply)
    assert list(identify(settings(env)[1])) == [99101, 99103]
    assert tokens[1] not in capsys.readouterr().err


def test_post_permission_and_retry_after(ui):
    key = ready(ui)
    ui.bot.api.allowed = False
    advance(ui)
    assert ui.store.get(key)["paused"] and not ui.bot.api.sent
    ui.bot.api.allowed = True
    ui.store.action(key, "resume")
    ui.bot.api.errors = [TelegramApiError("sendMessage", 429, "rate", retry_after=180)]
    advance(ui)
    ui.engine.tick(key)
    assert len(ui.bot.api.sent) == 1 and ui.store.describe(key)[0] == {"ready": 1}
    advance(ui)
    assert ui.store.describe(key)[0] == {"sent": 1}


@pytest.mark.parametrize(("code", "expected"), [(None, "unknown"), (400, "failed")])
def test_no_repeat_after_exception(ui, code, expected):
    key = ready(ui)
    ui.bot.api.errors = [TelegramApiError("sendMessage", code, "mock")]
    advance(ui)
    advance(ui)
    assert ui.store.describe(key)[0] == {expected: 1} and len(ui.bot.api.sent) == 1


def test_partial_is_unknown_and_next_proceeds(ui, monkeypatch):
    monkeypatch.setattr(engine.source, "fetch_page",
                        lambda j, b, **kw: ([post(1, "long " * 1400), post(2)], None, "5011"))
    key = ready(ui)
    ui.bot.api.errors = [None, TelegramApiError("sendMessage", 429, "rate", retry_after=60)]
    advance(ui)
    assert ui.store.get(key)["due"] > menu.time.time() + 55
    ui.engine.tick(key)
    assert ui.store.describe(key)[0] == {"unknown": 1, "ready": 1}
    advance(ui)
    assert ui.store.describe(key)[0] == {"unknown": 1, "sent": 1}
    assert ui.store.describe(key)[1][0]["receipt"]


def test_concurrent_channels_one_job_per_channel(ui, monkeypatch):
    key = ready(ui)
    with pytest.raises(sqlite3.IntegrityError):
        ready(ui, bot=99102)
    other = ready(ui, bot=99102, channel=CHAT-1)
    barrier = threading.Barrier(2, timeout=5)
    original = engine.delivery.send
    def send(*args):
        barrier.wait()
        return original(*args)
    monkeypatch.setattr(engine.delivery, "send", send)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(ui.engine.tick, [key, other]))
    assert {m["chat_id"] for m in ui.bot.api.sent} == {CHAT, CHAT-1}


def test_repeated_page_is_paused(ui, monkeypatch):
    monkeypatch.setattr(engine.source, "fetch_page", lambda j, b, **kw: ([post()], "same", "5011"))
    ui.store.create(DRAFT, 1)
    advance(ui)
    advance(ui)
    assert ui.store.get(1)["paused"] and ui.store.describe(1)[0] == {"ready": 1}


def test_scan_rate_limit(ui, monkeypatch):
    def fail(j, b, **kw):
        raise XApiError(429, "slow", "", retry_after=300)
    monkeypatch.setattr(engine.source, "fetch_page", fail)
    ui.store.create(DRAFT, 1)
    advance(ui)
    assert ui.store.get(1)["due"] > menu.time.time() + 290


def test_date_and_type_boundary():
    assert interval("2025-01-01 2025-01-31") == (DRAFT["start"], DRAFT["end"])
    with pytest.raises(ValueError):
        interval("2025-01-01 2025-01-31", datetime(2025, 1, 5, tzinfo=timezone.utc))
    selected, skipped = engine.select_posts(dict(DRAFT, kind="quoted"), [
        post(1, when=DRAFT["start"], referenced_tweets=[{"type": "quoted", "id": "3"}]), post(2)])
    assert len(selected) == 1 and not skipped


def test_invalid_settings_and_identity(monkeypatch):
    env = dict(ARCHIVE_OWNER_ID=str(OWNER), ARCHIVE_BOT_TOKENS="99101:" + secrets.token_urlsafe(26))
    assert settings(env)[-1] == 1
    with pytest.raises(ValueError):
        settings(dict(env, ARCHIVE_BOT_TOKENS=env["ARCHIVE_BOT_TOKENS"] + "," + env["ARCHIVE_BOT_TOKENS"]))
    monkeypatch.setattr("apps.archive.__main__.TelegramApi.call",
                        lambda *args: {"id": 99102, "username": "examplebot", "is_bot": True})
    with pytest.raises(ValueError):
        identify(settings(env)[1])


@pytest.mark.parametrize("stop", ["pause", "cancel"])
def test_stop_persists_when_ack_fails(ui, monkeypatch, stop):
    ready(ui)
    ui.detail(1)
    if stop == "cancel":
        click(ui, "取消任务")
    original = ui.bot.api.call

    def broken_ack(method, **kw):
        if method == "answerCallbackQuery":
            raise TelegramApiError(method, None, "mock")
        return original(method, **kw)

    monkeypatch.setattr(ui.bot.api, "call", broken_ack)
    click(ui, "暂停" if stop == "pause" else "确认取消")
    advance(ui)
    assert not ui.bot.api.sent
    assert ui.store.get(1)["paused"] or ui.store.get(1)["phase"] == "cancel"


@pytest.mark.parametrize("stop", ["pause", "cancel"])
def test_stop_during_paid_lookup(ui, monkeypatch, stop):
    ui.engine.bearer = secrets.token_urlsafe()
    key = ui.store.create(dict(DRAFT, mode="paid"), 1)
    calls = []

    def request(self, method, path):
        calls.append(path)
        ui.store.action(key, stop)
        return {"data": {"id": "5011", "username": "example", "protected": False}}

    monkeypatch.setattr(engine.source, "fetch_page", fetch_page)
    monkeypatch.setattr(engine.source.XApi, "_request", request)
    advance(ui)
    assert len(calls) == 1 and calls[0].startswith("/2/users/")
    assert not ui.store.get(key)["budget"]


@pytest.mark.parametrize("failure", ["limit", "malformed", "storage"])
def test_transient_verification_preserves_post(ui, monkeypatch, failure):
    key = ready(ui)
    def broken(*args, **kwargs):
        if failure == "limit":
            raise TelegramApiError("getChat", 429, "rate", retry_after=200)
        if failure == "storage":
            raise sqlite3.OperationalError("busy")
        return None

    if failure == "storage":
        monkeypatch.setattr(ui.store, "boundary", broken)
    else:
        monkeypatch.setattr(ui.bot.api, "call", broken)
    advance(ui)
    assert ui.store.describe(key)[0] == {"ready": 1}
    assert ui.store.describe(key)[1][0]["body"] and not ui.bot.api.sent
    if failure == "limit":
        assert ui.store.get(key)["due"] > menu.time.time() + 190
    else:
        assert ui.store.get(key)["paused"]


def test_page_navigation_and_preview(ui, monkeypatch):
    for uid in range(99103, 99110):
        ui.engine.bots[uid] = Bot(uid, f"extra{uid}bot", ui.bot.api)
    message(ui, "开始")
    click(ui, "新建搬运")
    click(ui, "下一页")
    click(ui, "上一页")
    click(ui, "99101")
    click(ui, "放弃并返回")
    for number in range(7):
        ui.store.create(dict(DRAFT, channel=CHAT-number), 1)
    monkeypatch.setattr(engine.source, "fetch_page", lambda *args, **kw:
                        ([post(k, f"Sample {k}") for k in range(1, 10)], None, "5011"))
    advance(ui, 7)
    click(ui, "任务与日志")
    click(ui, "下一页")
    click(ui, "上一页")
    click(ui, "#7")
    assert "Sample 1" in ui.bot.api.pages[-1]["text"]
    click(ui, "下一页记录")
    assert "Sample 9" in ui.bot.api.pages[-1]["text"]
    click(ui, "上一页记录")
    click(ui, "取消任务")
    click(ui, "返回")
    assert ui.store.get(7)["phase"] == "preview"
    click(ui, "主菜单")
    wizard(ui)
    click(ui, "免费扫描")
    assert "已有任务" in ui.bot.api.pages[-1]["text"]


@pytest.mark.parametrize("kind", list(menu.KINDS))
def test_all_kinds_button_selection(ui, kind):
    message(ui, "开始")
    click(ui, "新建搬运")
    click(ui, "99102")
    message(ui, str(CHAT))
    message(ui, "example")
    message(ui, "2025-01-01 2025-01-31")
    click(ui, menu.KINDS[kind])
    click(ui, "免费扫描")
    assert ui.store.get(1)["kind"] == kind and ui.store.get(1)["bot"] == 99102


def test_scheduler_reopens_data_and_completes_two_jobs(ui, tmp_path):
    import time
    keys = [ready(ui), ready(ui, bot=99102, channel=CHAT-1)]
    ui.engine.store = Store(tmp_path, OWNER)
    stop = threading.Event()
    worker = threading.Thread(target=ui.engine.schedule, args=(stop,), daemon=True)
    worker.start()
    try:
        until = time.monotonic() + 10
        while time.monotonic() < until and any(ui.store.get(k)["phase"] != "done" for k in keys):
            time.sleep(.1)
        assert all(ui.store.get(k)["phase"] == "done" for k in keys)
        assert len(ui.bot.api.sent) == 2
        assert {m["chat_id"] for m in ui.bot.api.sent} == {CHAT, CHAT-1}
    finally:
        stop.set()
        worker.join(2)

"""Run on the channel administrator's own Linux server."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time

from apps.bot.telegram_api import TelegramApi, TelegramApiError
from apps.worker.media import MediaCache
from .engine import Bot, Engine
from .menu import Menu
from .store import Store

DATA = Path("/var/cache/relaydesk-media/content")
TOKEN = re.compile(r"[1-9][0-9]{4,15}:[A-Za-z0-9_-]{30,100}")


def settings(env):
    owner = env.get("ARCHIVE_OWNER_ID", "")
    pages = env.get("ARCHIVE_PAID_PAGES") or "1"
    bearer = env.get("ARCHIVE_X_BEARER", "")
    tokens = [s.strip() for s in env.get("ARCHIVE_BOT_TOKENS", "").split(",")]
    if not re.fullmatch(r"[1-9][0-9]{0,15}", owner) or int(owner) >= 2**52:
        raise ValueError("ARCHIVE_OWNER_ID 请填写所有者的 Telegram 数字 ID")
    ids = [t.partition(":")[0] for t in tokens if TOKEN.fullmatch(t)]
    if not TOKEN.fullmatch(tokens[0]) or len(set(ids)) != len(ids):
        raise ValueError("ARCHIVE_BOT_TOKENS 请填写不同的 BotFather 令牌，以英文逗号分隔")
    if bearer and (not bearer.isascii() or not bearer.isprintable() or " " in bearer or len(bearer) > 4096):
        raise ValueError("ARCHIVE_X_BEARER 请填写原始令牌，不带 Bearer 前缀，或留空")
    if not re.fullmatch(r"[1-9][0-9]{0,7}", pages):
        raise ValueError("ARCHIVE_PAID_PAGES 请填写每批可查询的正整数页数")
    return int(owner), tokens, bearer, int(pages)


def _identify(token):
    if not TOKEN.fullmatch(token):
        raise ValueError("机器人令牌格式错误")
    api = TelegramApi(token)
    me = api.call("getMe")
    if (not isinstance(me, dict) or me.get("is_bot") is not True or me.get("id") != int(token.partition(":")[0])
            or not isinstance(me.get("username"), str) or not re.fullmatch(r"[a-zA-Z0-9_]{5,32}", me["username"])):
        raise ValueError("无法确认机器人身份，请核对配置")
    return Bot(me["id"], me["username"], api)


def _optional(token):
    try:
        return _identify(token)
    except Exception:
        print("一个发送机器人核验失败，已隔离，请检查令牌和网络并重启。", file=sys.stderr)
        return None


def identify(tokens):
    controller = _identify(tokens[0])
    bots = {controller.id: controller}
    for token in tokens[1:]:
        bot = _optional(token)
        if bot:
            bots[bot.id] = bot
    return bots


def load_senders(engine, tokens):
    engine.configured += len(tokens)
    engine.pending_bots.update(int(t.partition(":")[0]) for t in tokens if TOKEN.fullmatch(t))

    def register(token):
        bot = _optional(token)
        if bot:
            engine.bots[bot.id] = bot
        if TOKEN.fullmatch(token):
            engine.pending_bots.discard(int(token.partition(":")[0]))

    pool = ThreadPoolExecutor(max_workers=4)
    checks = [pool.submit(register, token) for token in tokens]
    pool.shutdown(wait=False)
    return checks


def poll(menu, scheduler):
    api, offset = menu.bot.api, 0
    while scheduler.is_alive():
        try:
            updates = api.call("getUpdates", offset=offset, timeout=20,
                               allowed_updates=["message", "callback_query"])
            for update in updates:
                offset = update["update_id"] + 1
                try:
                    menu.handle(update)
                except sqlite3.OperationalError:
                    # Never replay an unconfirmed write, including a paid scan.
                    print("历史存储暂不可用，请核对任务状态。", file=sys.stderr)
                    menu.home("存储暂不可用，请先核对任务与日志，避免重复操作。")
        except TelegramApiError as exc:
            if exc.error_code in (401, 409):
                raise
            print("控制机器人暂不可用，请稍后重试。", file=sys.stderr)
            time.sleep(max(2, exc.retry_after or 2))
    raise RuntimeError("queue stopped")


def main():
    import fcntl
    os.umask(0o077)
    try:
        owner, tokens, bearer, pages = settings(os.environ)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    DATA.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (DATA / "archive.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("同一数据卷只允许一个进程运行。") from None
        bots = identify(tokens[:1])
        if bots[next(iter(bots))].api.call("getWebhookInfo").get("url") != "":
            raise SystemExit("首个机器人已有 Webhook，请另建专用机器人。")
        engine = Engine(Store(DATA, owner), owner, bots, bearer, MediaCache(DATA / "media"))
        load_senders(engine, tokens[1:])
        menu = Menu(engine, pages)
        stop = threading.Event()
        scheduler = threading.Thread(target=engine.schedule, args=(stop,), daemon=True)
        scheduler.start()
        try:
            poll(menu, scheduler)
        finally:
            stop.set()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("历史服务停止，请检查令牌、独占轮询、网络、数据卷权限与所有者设置。") from None

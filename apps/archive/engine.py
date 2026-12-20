"""Independent uploader. One page or one complete post per scheduling turn."""
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import sqlite3
import threading
import time

from apps.bot.telegram_api import TelegramApi, TelegramApiError, TelegramPreflightTimeout
from apps.post_content import referenced_types, repost_original_id
from apps.runtime_guard import check_deadline, deadline
from apps.worker.media import MediaCache
from apps.worker.post_capture import CaptureUnavailable
from apps.worker.sender import is_permission_error
from apps.x_api import XApiError
from . import delivery, source
from .store import Store


@dataclass(frozen=True)
class Bot:
    id: int
    username: str
    api: TelegramApi


def target(bot, owner, chat):
    channel = bot.api.call("getChat", chat_id=chat)
    if not isinstance(channel, dict):
        raise PermissionError
    cid = channel.get("id")
    if (channel.get("type") != "channel" or type(cid) is not int or cid >= 0
            or (isinstance(chat, int) and cid != chat)):
        raise PermissionError
    for uid in (bot.id, owner):
        member = bot.api.call("getChatMember", chat_id=cid, user_id=uid)
        if not isinstance(member, dict) or not isinstance(member.get("user"), dict):
            raise PermissionError
        if member.get("user", {}).get("id") != uid or not (
            member.get("status") == "creator" or (
                member.get("status") == "administrator" and member.get("can_post_messages") is True
            )
        ):
            raise PermissionError
    return cid


def select_posts(job, posts):
    items, skipped = [], getattr(posts, "skipped", 0)
    start, end = (datetime.fromisoformat(job[k]) for k in ("start", "end"))
    for envelope in posts:
        check_deadline()
        try:
            kinds = referenced_types(envelope.data) or {"original"}
            if job["kind"] != "all" and job["kind"] not in kinds:
                continue
            stamp = datetime.fromisoformat(envelope.data["created_at"]).astimezone(timezone.utc)
            if not start <= stamp < end:
                continue
            data = delivery.encode(envelope, job["username"])
            items.append((data["id"], stamp.isoformat(timespec="microseconds"), json.dumps(data),
                          repost_original_id(envelope.data)))
        except (ValueError, TypeError, OverflowError, KeyError, RecursionError, TimeoutError):
            skipped += 1
    return items, skipped


class Interrupted(Exception):
    """The owner paused or cancelled before a request."""


class VerificationFailure(Exception):
    """Preflight failure. No message request has been made."""


class Engine:
    def __init__(self, store: Store, owner: int, bots: dict[int, Bot], bearer: str, cache: MediaCache):
        self.store, self.owner, self.bots, self.bearer, self.cache = store, owner, bots, bearer, cache
        self.pending_bots = set()
        self.configured = len(bots)

    def tick(self, key):
        job = self.store.get(key)
        if not job or job["paused"] or job["due"] > time.time():
            return
        bot = self.bots.get(job["bot"])
        if not bot:
            if job["bot"] not in self.pending_bots and job["bot"] not in self.bots:
                self.store.defer(key, "发送机器人不可用，请核对令牌并重启后继续")
            return
        try:
            if job["phase"] == "scan":
                def check_scan():
                    check_deadline()
                    current = self.store.get(key)
                    if not current or current["paused"] or current["phase"] != "scan":
                        raise Interrupted
                    check_deadline()

                # Never abandon a billable lookup in a background reader. The
                # network transport enforces this deadline on the calling thread.
                try:
                    with deadline(90):
                        target(bot, self.owner, job["channel"])
                        check_scan()
                        if job["mode"] == "paid":
                            if not self.bearer:
                                self.store.defer(key, "缺少 X 凭证，请检查服务器配置")
                                return
                            if not self.store.spend(key):
                                self.store.defer(key, "请确认下一批付费扫描")
                                return
                        posts, cursor, author = source.fetch_page(
                            job, self.bearer if job["mode"] == "paid" else "", before_request=check_scan)
                        check_scan()
                        items, skipped = select_posts(job, posts)
                        check_scan()
                except TimeoutError:
                    self.store.defer(key, "本页扫描超时，进度已保留，请检查网络后手动继续")
                    return
                except XApiError as exc:
                    if exc.title != "network_unavailable":
                        raise
                    self.store.defer(key, "无法连接来源，进度已保留，请检查网络后手动继续")
                    return
                self.store.append(job, author, cursor, items, skipped)
            elif job["phase"] == "run":
                item = self.store.oldest(key)
                if item:
                    self.publish(job, bot, item)
        except Interrupted:
            return
        except XApiError as exc:
            if exc.status_code == 429:
                self.store.defer(key, "来源限流，请稍后继续", max(1, exc.retry_after or 60))
            else:
                self.store.defer(key, "来源查询失败，请核对账号、公开状态、接口权限和余额")
        except sqlite3.IntegrityError:
            self.store.defer(key, "分页重复，请取消后缩小日期范围")
        except TelegramApiError as exc:
            self.verification_error(key, exc)
        except PermissionError:
            self.store.defer(key, "请检查频道和双方发帖权限")
        except Exception:
            self.store.defer(key, "处理失败，请检查本机存储和网络，再继续")

    def verification_error(self, key, error):
        if isinstance(error, TelegramApiError) and error.error_code == 429:
            self.store.defer(key, "频道核验限流，等待重试", max(1, error.retry_after or 30))
        else:
            self.store.defer(key, "频道核验失败，请检查网络与双方发帖权限")

    def publish(self, job, bot, item):
        store, key, post = self.store, job["id"], item["post"]
        started = received = False

        def before():
            nonlocal started
            try:
                target(bot, self.owner, job["channel"])
            except Exception as exc:
                raise VerificationFailure from exc
            if not store.boundary(key, post):
                raise Interrupted
            started = True

        def receipts(number, parts):
            nonlocal received
            received = number is not None
            store.receipt(key, post, number, parts)

        try:
            with deadline(180):
                result = delivery.send(json.loads(item["body"]), job["channel"], bot.username,
                                       bot.api, self.cache, before, None, receipts)
            store.finish(key, post, "sent", "已降级发送" if result.warning_code else "", 1)
        except Exception as exc:
            permission = isinstance(exc, VerificationFailure) or (
                isinstance(exc, TelegramApiError) and (is_permission_error(exc) or exc.error_code in (401, 403)))
            limited = isinstance(exc, TelegramApiError) and exc.error_code == 429
            if received:
                # Even a non-replayable partial message must delay the next post.
                delay = max(1, exc.retry_after or 30) if limited else 0
                store.finish(key, post, "unknown", "已有部分回执，请人工核对", delay)
            elif isinstance(exc, sqlite3.Error):
                if started:
                    store.finish(key, post, "unknown", "回执写入失败，请核对频道")
                raise
            elif permission or isinstance(exc, Interrupted):
                store.finish(key, post, "ready", "已暂停")
            elif limited:
                store.finish(key, post, "ready", "限流，等待重试", max(1, exc.retry_after or 30))
            elif isinstance(exc, CaptureUnavailable) and exc.code == "capture_busy":
                store.finish(key, post, "ready", "等待截图名额", 15)
            elif isinstance(exc, (TelegramPreflightTimeout, CaptureUnavailable)) or not started:
                store.finish(key, post, "skip", "准备超时、内容或截图不可用")
            elif isinstance(exc, TelegramApiError) and exc.error_code in (400, 413):
                store.finish(key, post, "failed", "Telegram 拒收")
            else:
                store.finish(key, post, "unknown", "回执不明，请人工核对")
            if isinstance(exc, VerificationFailure):
                self.verification_error(key, exc.__cause__)
            elif permission:
                store.defer(key, "请恢复机器人与所有者的频道发帖权限")

    def schedule(self, stop):
        # The database admits at most one live job per channel. Jobs do not
        # share a sender clock. Never start another step until the thread exits.
        active = {}
        while not stop.wait(0.5):
            active = {k: thread for k, thread in active.items() if thread.is_alive()}
            try:
                due = self.store.due()
            except sqlite3.OperationalError:
                print("历史队列暂时无法读取，稍后重试。", flush=True)
                stop.wait(2)
                continue
            for row in due:
                key = row["id"]
                if row["channel"] not in active and row["bot"] not in self.pending_bots:
                    thread = threading.Thread(target=self.tick, args=(key,), daemon=True)
                    thread.start()
                    active[row["channel"]] = thread

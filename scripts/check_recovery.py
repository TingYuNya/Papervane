"""Offline acceptance with disposable PostgreSQL and Redis on private Unix sockets.

Run from the project root as a non-root user. The database, queue and recipient
are synthetic. Never accepts connection strings or sends anything to Telegram.
"""

from __future__ import annotations

import os
import multiprocessing
import secrets
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from types import SimpleNamespace

from fastapi import HTTPException, Request
from redis import Redis
from sqlalchemy import func, select, update
from sqlalchemy.engine import URL

from apps.api.app.db import (
    AuditLog, Database, DeliveryTask, DeliveryTaskStatus, ForwardCooldown, ForwardKey,
    Subscription, SubscriptionStatus, TelegramUser, WebSession, XSource, XSourceStatus,
    WorkspaceCreationCode, WorkspaceInvitation, WorkspaceMember, WorkspaceRole, WorkspaceXSource, XPost,
)
from apps.api.app.auth.session import create_web_session, require_workspace_member
from apps.api.app.api.deliveries import DeliveryReviewRequest, _review_version, forwarding_log, review_delivery
from apps.collector.enqueue import DeliveryTaskEnqueuer
from apps.collector.posts import PostIngestor
from apps.collector.service import CollectorService
from apps.delivery_queue import RedisDeliveryQueue, RedisDeliveryQueueConsumer
from apps.forward_keys import revoke_key
from apps.public_rate_limits import PublicRateLimits
from apps.worker.service import DeliveryWorkerService
from apps.x_api import XApiError, XPostEnvelope
from scripts.migrate_sqlite_to_database import DatabaseCopyError, _upgrade, copy_database
from scripts.sample_posts import PreviewMedia, examples
from scripts.soak import Transport, initialize

STREAM = "offline:delivery"
GROUP = "test-consumers"
ROLE = "papervane_verify"


def check(condition, label):
    if not condition:
        raise RuntimeError(label)


@contextmanager
def child(args, root, env):
    with (root / (args[0] + ".log")).open("wb") as log:
        proc = subprocess.Popen(args, env=env, cwd=root, stdin=subprocess.DEVNULL,
                                stdout=log, stderr=subprocess.STDOUT)
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(5)


def wait_ready(proc, ready):
    until = time.monotonic() + 30
    while time.monotonic() < until:
        check(proc.poll() is None, f"{proc.args[0]} exited before startup")
        if ready():
            return
        time.sleep(0.05)
    raise RuntimeError(f"{proc.args[0]} startup timed out")


def run(cmd, env):
    subprocess.run(cmd, env=env, check=True, timeout=90, stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def open_db(stack, url):
    db = Database(url)
    stack.callback(db.dispose)
    return db


def local_url(root, name):
    return URL.create("postgresql+psycopg", username=ROLE, database=name, query={"host": str(root)}).render_as_string()


def run_checks(root, env, stack):
    pg_data = str(root / "data")
    run(["initdb", "-D", pg_data, "-U", ROLE, "--auth-local=trust", "--auth-host=reject",
         "--encoding=UTF8", "--locale=C", "--no-sync"], env)
    pg = stack.enter_context(child(["postgres", "-D", pg_data, "-k", str(root), "-h", ""], root, env))
    wait_ready(pg, lambda: subprocess.run(
        ["pg_isready", "-q", "-h", str(root), "-U", ROLE, "-d", "postgres"], env=env,
        timeout=5, check=False,
    ).returncode == 0)
    sock = root / "redis.sock"
    server = stack.enter_context(child(["redis-server", "--port", "0", "--unixsocket", str(sock),
                                        "--unixsocketperm", "700", "--save", "", "--appendonly", "no"], root, env))
    wait_ready(server, sock.exists)
    url = f"unix://{sock}"
    client = Redis.from_url(url, decode_responses=True, socket_timeout=5)
    stack.callback(client.close)
    check(client.ping(), "redis startup")
    db = open_db(stack, local_url(root, "postgres"))
    sqlite = open_db(stack, f"sqlite:///{root / 'fixture.sqlite'}")
    _upgrade(sqlite.engine, "head")
    _upgrade(db.engine, "head")
    source = initialize(sqlite)
    now = datetime.now(timezone.utc)
    deadline = now + timedelta(minutes=5)
    with sqlite.session_factory.begin() as session:
        session.scalar(select(WorkspaceXSource)).collection_issue = "history_gap"
        session.scalar(select(Subscription)).require_video = True
        delegate = TelegramUser(telegram_id=88200, first_name="模拟授权")
        session.add(delegate)
        session.flush()
        subject = f"user:{delegate.id}"
        session.add_all([
            ForwardKey(id="grant", token_hash="a" * 64, client_request_id="first",
                       redeemed_by_user_id=delegate.id, redeemed_at=now, duration_days=1,
                       expires_at=now + timedelta(days=1)),
            ForwardKey(id="child", token_hash="b" * 64, client_request_id="second",
                       parent_key_id="grant", created_by_user_id=delegate.id, duration_days=1,
                       redeem_before=now + timedelta(days=1)),
            ForwardCooldown(subject=subject, reserved_by="trial:synthetic", next_allowed_at=deadline),
        ])

    def check_controls(database):
        with database.session_factory() as session:
            user = session.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 88200))
            check(not user.native_platform_admin and user.is_platform_admin, "delegation lost")
            key = session.get(ForwardKey, "child")
            check(key.parent_key_id == "grant" and key.created_by_user_id == user.id, "parent key lost")
            cooldown = session.get(ForwardCooldown, subject)
            check(cooldown.reserved_by == "trial:synthetic" and cooldown.next_allowed_at == deadline,
                  "cooldown lost")

    counts = copy_database(sqlite.engine, db.engine)
    check(counts["subscriptions"] == 2, "migration count")
    check_controls(db)
    try:
        copy_database(sqlite.engine, db.engine)
    except DatabaseCopyError as exc:
        check("目标数据库不是空库" in str(exc), "import refusal reason")
    else:
        raise RuntimeError("nonempty database overwritten")
    with db.session_factory.begin() as session:
        check(session.scalar(select(WorkspaceXSource.collection_issue)) == "history_gap", "gap lost")
        check(sum(session.scalars(select(Subscription.require_video))) == 1, "video rule lost")
        session.execute(update(Subscription).values(require_video=False))
    print("PASS sqlite migration, video and gap fields, overwrite prevention", flush=True)

    exercise_queue(db, source, url, client, stack)
    check_public_limits(db)
    with db.session_factory.begin() as session:
        session.scalar(select(XPost).where(XPost.x_post_id == "20000000")).capture_required = True
    archive = str(root / "check.dump")
    pg_args = ["-h", str(root), "-U", ROLE, "--no-password"]
    run(["pg_dump", *pg_args, "-Fc", "-f", archive, "postgres"], env)
    run(["createdb", *pg_args, "restored"], env)
    run(["pg_restore", *pg_args, "--single-transaction", "--exit-on-error", "--no-owner",
         "--no-privileges", "-d", "restored", archive], env)
    restored = open_db(stack, local_url(root, "restored"))
    check_controls(restored)
    with restored.session_factory() as session:
        check(session.scalar(select(XPost.capture_required).where(XPost.x_post_id == "20000000")),
              "capture flag lost")

    def summary(database):
        with database.session_factory() as session:
            tasks = session.execute(select(DeliveryTask.id, DeliveryTask.status, DeliveryTask.receipt_parts)
                                    .order_by(DeliveryTask.id)).all()
            check(any(parts and len(parts) > 1 for _, _, parts in tasks), "missing multi-part receipts")
            flags = session.scalar(select(WorkspaceXSource.collection_issue))
            return tasks, flags

    check(summary(db) == summary(restored), "backup verification")
    print("PASS archive and restore, tasks, gap, delegated keys, cooldown and capture flag", flush=True)
    check_concurrent_review(restored, url, stack)
    check_concurrent_repost(restored, source, url, stack)
    check_restored_revocation(restored)
    check_parallel_poll(restored)
    run(["createdb", *pg_args, "legacy"], env)
    check_legacy_upgrade(open_db(stack, local_url(root, "legacy")))


def check_public_limits(db):
    """Separate PostgreSQL connections compete for the same post-cooldown probe."""
    now = [1000]
    callers = [PublicRateLimits(db.session_factory, clock=lambda: now[0]) for _ in range(4)]

    def refuse():
        raise XApiError(429, "rate_limited", "synthetic", 120)

    def call(index, read):
        try:
            return callers[index].call("synthetic", "timeline", "actor", read)
        except XApiError as exc:
            check(exc.status_code == 429 and exc.retry_after > 0, "unexpected throttle result")
            return False

    check(not call(0, refuse), "throttle not stored")
    check(not call(1, lambda: True), "cooldown did not survive a new client")
    now[0] += 120
    barrier = Barrier(4, timeout=10)
    entered = []

    def contend(index):
        def probe():
            entered.append(index)
            barrier.wait()
            return True
        won = call(index, probe)
        if not won:
            barrier.wait()
        return won

    with ThreadPoolExecutor(max_workers=4) as pool:
        check(sum(pool.map(contend, range(4))) == 1 and len(entered) == 1, "duplicate recovery probe")
    check(call(0, lambda: True), "successful probe did not release cooldown")
    print("PASS PostgreSQL public cooldown and four concurrent probe callers", flush=True)


def check_parallel_poll(db):
    """Two independent timelines must overlap and both commit on PostgreSQL."""
    with db.session_factory.begin() as session:
        template = session.scalar(select(Subscription))
        session.execute(update(Subscription).values(status=SubscriptionStatus.paused))
        for uid in ("80101", "80102"):
            source = XSource(username="parallel" + uid, x_user_id=uid,
                             display_name="模拟采集", status=XSourceStatus.active)
            session.add(source)
            session.flush()
            session.add(WorkspaceXSource(workspace_id=template.workspace_id, x_source_id=source.id))
            session.add(Subscription(workspace_id=template.workspace_id, channel_id=template.channel_id,
                                     created_by_user_id=template.created_by_user_id, x_source_id=source.id,
                                     status=SubscriptionStatus.active, activated_at=datetime.now(timezone.utc)))
    gate = Barrier(2, timeout=10)

    def timeline(uid, **kwargs):
        gate.wait()
        return [XPostEnvelope(dict(id="94" + uid, author_id=uid, text="local",
                                   created_at=datetime.now(timezone.utc).isoformat()), {})]

    api = SimpleNamespace(supports_stream=False, fetch_user_posts=timeline)
    service = CollectorService(db.session_factory, api, poll_concurrency=2)
    check(service.poll_sources() == 2, "concurrent reads")
    with db.session_factory() as session:
        deliveries = session.scalars(select(DeliveryTask.id).join(XPost, XPost.id == DeliveryTask.post_id)
                                     .where(XPost.x_post_id.in_(["9480101", "9480102"]))).all()
        check(len(deliveries) == 2, "independent timeline commits")
    print("PASS PostgreSQL concurrent public reads, two posts committed", flush=True)


def check_restored_revocation(db):
    """A restored grant must remain revocable, including its unused approvals."""
    with db.session_factory.begin() as session:
        owner = session.scalar(select(TelegramUser.id).where(TelegramUser.telegram_id == 88008))
        delegate = session.get(ForwardKey, "grant").redeemed_by_user_id
        workspace = session.scalar(select(Subscription.workspace_id))
        limit = datetime.now(timezone.utc) + timedelta(hours=1)
        invite = WorkspaceInvitation(workspace_id=workspace, role="viewer", created_by_user_id=delegate,
                                     token_hash=secrets.token_hex(32), expires_at=limit)
        code = WorkspaceCreationCode(created_by_user_id=delegate, token_hash=secrets.token_hex(32),
                                     client_request_id=secrets.token_hex(16),
                                     max_uses=1, expires_in_days=1, expires_at=limit)
        session.add_all([invite, code])
        session.flush()
        iid, cid = invite.id, code.id
    with db.session_factory() as session:
        revoke_key(session, owner, "grant", expected_status="active")
    with db.session_factory() as session:
        check(not session.get(TelegramUser, delegate).is_platform_admin, "restored grant active")
        check(session.get(ForwardKey, "child").revoked_at and session.get(WorkspaceInvitation, iid).revoked_at
              and session.get(WorkspaceCreationCode, cid).revoked_at, "restored approval survived revocation")
    print("PASS restored delegated grant, child, invite and workspace code revoked", flush=True)


def check_legacy_upgrade(db):
    """Use a real old schema. An ambiguous administrator must abort atomically."""
    _upgrade(db.engine, "20261018_0021")
    with db.session_factory.begin() as session:
        legacy = TelegramUser(telegram_id=81001, first_name="旧演示")
        audit_only = TelegramUser(telegram_id=81002, first_name="旧授权", is_platform_admin=True)
        formal = TelegramUser(telegram_id=81003, first_name="正式")
        session.add_all((legacy, audit_only, formal))
        session.flush()
        session.add(AuditLog(actor_user_id=audit_only.id, action="auth.demo.login"))
        # Seed 0021 sessions directly. Today's login and full user queries
        # consult delegated grants, which only exist after migration 0024.
        for user, demo in ((legacy, True), (legacy, False), (formal, False)):
            session.add(WebSession(user_id=user.id, is_demo=demo, token_hash=secrets.token_hex(32),
                                   expires_at=datetime.now(timezone.utc) + timedelta(minutes=10)))
        ids = legacy.id, audit_only.id, formal.id
    try:
        _upgrade(db.engine, "head")
    except RuntimeError as exc:
        check("演示记录关联平台所有者" in str(exc), "legacy refusal reason")
    else:
        raise RuntimeError("ambiguous administrator accepted")
    with db.session_factory.begin() as session:
        users = TelegramUser.__table__
        check(session.scalar(select(users.c.telegram_id).where(users.c.id == ids[0])) == 81001,
              "partial quarantine")
        check(not session.scalar(select(WebSession.id).where(WebSession.revoked_at.is_not(None))),
              "partial revocation")
        session.execute(update(users).where(users.c.id == ids[1]).values(is_platform_admin=False))
        session.execute(update(users).where(users.c.id == ids[2]).values(is_platform_admin=True))
    _upgrade(db.engine, "head")
    with db.session_factory() as session:
        for index, uid in enumerate(ids[:2]):
            check(session.get(TelegramUser, uid).telegram_id == -(2**62 + 81001 + index),
                  "legacy workspace identity not separated")
        check(session.get(TelegramUser, ids[2]).telegram_id == 81003, "formal account changed")
        active = list(session.scalars(select(WebSession.user_id).where(WebSession.revoked_at.is_(None))))
        check(active == [ids[2]], "unexpected surviving sessions")
    print("PASS 0021 to head, ambiguous owner refused, mixed sessions revoked, formal login preserved",
          flush=True)


def check_concurrent_review(db, url, stack):
    # Exercise the route after authentication with separate connections, user
    # accounts and session cookies. No client contacts any external service.
    queue = RedisDeliveryQueue(url, stream_name="verify:review")
    stack.callback(queue.close)
    state = SimpleNamespace(
        settings=SimpleNamespace(session_ttl_seconds=300, session_cookie_name="check"),
        delivery_enqueuer=DeliveryTaskEnqueuer(db.session_factory, queue),
    )
    reviewers = []
    with db.session_factory.begin() as session:
        task = session.scalar(select(DeliveryTask).where(DeliveryTask.status == DeliveryTaskStatus.uncertain))
        task_id, workspace_id, version = task.id, task.workspace_id, _review_version(task)
        for i in range(2):
            user = TelegramUser(telegram_id=774400 + i, first_name="审核员")
            session.add(user)
            session.flush()
            session.add(WorkspaceMember(user_id=user.id, workspace_id=workspace_id, role=WorkspaceRole.admin))
            _, cookie = create_web_session(session, user, state.settings)
            reviewers.append((user.id, cookie))

    with db.session_factory() as session:
        member = require_workspace_member(workspace_id, session.get(TelegramUser, reviewers[0][0]), session)
        page = forwarding_log(
            status_filter=DeliveryTaskStatus.uncertain, channel_id=None, source_id=None,
            updated_day=None, search="", cursor=None, before=None, limit=1, access=member, db=session,
        )
        check(page.counts["uncertain"] >= 1 and len(page.items) == 1, "missing log entries")
        check(page.items[0].status == DeliveryTaskStatus.uncertain, "log filter mismatch")
        print("PASS PostgreSQL forwarding log status filter and counts", flush=True)

    race = Barrier(2, timeout=30)

    def retry(reviewer):
        user_id, cookie = reviewer
        req = Request({"type": "http", "app": SimpleNamespace(state=state),
                       "headers": [(b"cookie", f"check={cookie}".encode("ascii"))]})
        payload = DeliveryReviewRequest(action="retry", confirm_original_not_sent=True,
                                        expected_review_version=version)
        with db.session_factory() as session:
            member = require_workspace_member(workspace_id, session.get(TelegramUser, user_id), session)
            race.wait()
            try:
                review_delivery(task_id, payload, req, member, session)
                return 200
            except HTTPException as exc:
                return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        check(sorted(pool.map(retry, reviewers)) == [200, 409], "concurrent review conflict")
    with db.session_factory() as session:
        check(session.get(DeliveryTask, task_id).status == DeliveryTaskStatus.queued, "review not persisted")
    check(queue._client.xlen("verify:review") == 1, "review enqueued twice")
    print("PASS concurrent PostgreSQL confirmations, one retry and one stale rejection", flush=True)


def _independent_worker(database_url, url, name, message, ready, counts, index):
    db = Database(database_url)
    receiver = RedisDeliveryQueueConsumer(url, stream_name="verify:repost", group_name=GROUP, consumer_name=name)
    try:
        api = Transport()
        worker = DeliveryWorkerService(db.session_factory, receiver, api, media_cache=PreviewMedia())
        ready.wait()
        worker.process_message(message)
        counts[index] = api.calls
    finally:
        receiver.close()
        db.dispose()


def check_concurrent_repost(db, source, url, stack):
    template = examples()[3][1]
    event_id = "30000001"
    target = "30000000"
    data = {**template.data, "text": "公开转帖", "referenced_tweets": [{"type": "retweeted", "id": target}]}
    events = [replace(template, data={**data, "id": event_id}, includes={}),
              replace(template, data={**data, "id": target, "repost_uses_original_id": True}, includes={})]
    race = Barrier(2, timeout=30)

    def persist(event):
        with db.session_factory() as session:
            race.wait()
            return PostIngestor().persist(session, event, source_id=source)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(persist, events))
    check(sum(item.created for item in outcomes) == 1, "concurrent repost creation")
    with db.session_factory() as session:
        posts = list(session.scalars(select(XPost).where(XPost.repost_original_id == target)))
        check(len(posts) == 1 and posts[0].x_post_id == event_id, "repost identity")
        tasks = list(session.scalars(select(DeliveryTask.id).where(DeliveryTask.post_id == posts[0].id)))
    check(len(tasks) == 2, "repost task count")
    queue = RedisDeliveryQueue(url, stream_name="verify:repost")
    stack.callback(queue.close)
    receiver = RedisDeliveryQueueConsumer(url, stream_name="verify:repost", group_name=GROUP, consumer_name="test")
    stack.callback(receiver.close)
    receiver.ensure_group()
    DeliveryTaskEnqueuer(db.session_factory, queue).enqueue(tasks)
    messages = receiver.read_new(count=2, block_ms=0)
    check(len(messages) == 2, "repost identity queue")
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Barrier(2, timeout=60)
    counts = ctx.Array("i", [-1, -1])
    children = [ctx.Process(target=_independent_worker,
                args=(db.engine.url.render_as_string(), url, f"worker-{i}", messages[0], ready, counts, i))
                for i in range(2)]
    try:
        for proc in children:
            proc.start()
        for proc in children:
            proc.join(90)
            check(proc.exitcode == 0, "independent worker")
    finally:
        for proc in children:
            if proc.is_alive():
                proc.terminate()
                proc.join(5)
                if proc.is_alive():
                    proc.kill()
                    proc.join(5)
    check(sorted(counts) == [0, 1], "two processes sent a task twice")
    api = Transport()
    worker = DeliveryWorkerService(db.session_factory, receiver, api, media_cache=PreviewMedia())
    check(worker.process_message(messages[1]) == DeliveryTaskStatus.sent and api.calls == 1,
          "second destination did not receive exactly one")
    check(queue._client.xlen("verify:repost") == 0, "pending messages after concurrent delivery")
    print("PASS concurrent public and official repost, two worker processes, one send per channel", flush=True)


def exercise_queue(db, source, url, client, stack):
    queue = RedisDeliveryQueue(url, stream_name=STREAM)
    stack.callback(queue.close)
    enqueuer = DeliveryTaskEnqueuer(db.session_factory, queue)
    api = Transport()
    ingest = PostIngestor()
    templates = examples()

    def insert(index):
        template = templates[index % len(templates)][1]
        envelope = replace(template, data={**template.data, "id": str(20000000 + index)})
        with db.session_factory() as session:
            result = ingest.persist(session, envelope, source_id=source)
            duplicate = ingest.persist(session, envelope, source_id=source)
        check(result.created and len(result.delivery_task_ids) == 2 and not duplicate.created, "duplicate ingest")
        return result.delivery_task_ids

    def consumer(name):
        receiver = RedisDeliveryQueueConsumer(url, stream_name=STREAM, group_name=GROUP, consumer_name=name)
        stack.callback(receiver.close)
        worker = DeliveryWorkerService(db.session_factory, receiver, api, media_cache=PreviewMedia(), enqueuer=enqueuer)
        worker.initialize()
        return receiver, worker

    def drain(worker, expected):
        sent = 0
        for _ in range(6):
            sent += worker.run_once(count=12, block_ms=0, reclaim_idle_ms=600_000).sent
            if client.xlen(STREAM) == 0:
                break
        check(sent == expected, "missing or duplicate delivery")
        check(client.hlen(STREAM + ":dedupe") == 0 and client.xlen(STREAM) == 0, "queue not empty")

    receiver, primary = consumer("first")
    ids = insert(0)
    check(enqueuer.enqueue(ids) == 2, "enqueue")
    client.delete(STREAM + ":dedupe")
    check(enqueuer.enqueue_pending() == 0 and client.hlen(STREAM + ":dedupe") == 2, "index loss")
    client.xdel(STREAM, client.xrange(STREAM)[0][0])
    check(enqueuer.enqueue_pending() == 1 and client.xlen(STREAM) == 2, "single entry loss")
    client.xgroup_destroy(STREAM, GROUP)
    drain(primary, 2)
    check(api.calls == 2, "duplicate after group loss")

    for index, keys in ((1, [STREAM]), (2, [STREAM, STREAM + ":dedupe"])):
        enqueuer.enqueue(insert(index))
        client.delete(*keys)
        drain(primary, 2)
    check(api.calls == 6, "duplicate after stream reset")
    print("PASS dedupe index, one entry, consumer group, entire stream and combined queue loss", flush=True)

    ids = insert(3)
    enqueuer.enqueue(ids)
    orphaned = receiver.read_new(count=2, block_ms=0)
    check(len(orphaned) == 2, "read before simulated crash")
    next_reader, backup = consumer("replacement")
    pending = next_reader.reclaim_stale(min_idle_ms=0, count=2)
    check(len(pending) == 2 and all(x.reclaimed for x in pending), "reclaim")
    race = Barrier(2, timeout=10)

    def process(worker):
        race.wait()
        worker.process_message(pending[0])

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(process, [primary, backup]))
    backup.process_message(pending[1])
    check(api.calls == 8 and client.xlen(STREAM) == 0, "concurrent delivery replay")

    stale, queued = insert(4)
    with db.session_factory.begin() as session:
        session.execute(update(DeliveryTask).where(DeliveryTask.id == stale).values(
            status=DeliveryTaskStatus.processing, updated_at=datetime.now(timezone.utc) - timedelta(hours=1)))
    drain(backup, 1)
    with db.session_factory() as session:
        check(session.get(DeliveryTask, stale).status == DeliveryTaskStatus.uncertain, "ambiguous replay")
        check(session.get(DeliveryTask, queued).status == DeliveryTaskStatus.sent, "sibling blocked")
    check(api.calls == 9, "abandoned task repeated")
    print("PASS two concurrent workers, reclaim, missing ack and uncertain delivery isolation", flush=True)

    for i in range(5, len(templates)):
        insert(i)
    client.xadd(STREAM, {"task_id": "invalid entry"})
    drain(backup, 2 * (len(templates) - 5))
    with db.session_factory() as session:
        check(session.scalar(select(func.count(XPost.id))) == len(templates), "post count")
        check(session.scalar(select(func.count(DeliveryTask.id)).where(
            DeliveryTask.status == DeliveryTaskStatus.sent)) == 2 * len(templates) - 1, "sent count")
    print(f"PASS {len(templates)} examples, 2 channels, malformed queue entry skipped", flush=True)


def main():
    if os.name != "posix" or os.geteuid() == 0:
        raise SystemExit("请在 macOS 或 Linux 上用普通用户运行。")
    binaries = ("postgres", "initdb", "pg_isready", "createdb", "pg_dump", "pg_restore", "redis-server")
    if any(not shutil.which(name) for name in binaries):
        raise SystemExit("请先把 PostgreSQL 与 Redis 的完整命令行工具加入 PATH。")
    with TemporaryDirectory(prefix="pv-check-") as temp, ExitStack() as stack:
        root = Path(temp).resolve()
        check(len(os.fsencode(root)) < 80, "临时目录过长，请指定更短的临时目录。")
        env = {"PATH": os.environ["PATH"], "HOME": str(root), "LANG": "C", "LC_ALL": "C"}
        run_checks(root, env, stack)


if __name__ == "__main__":
    main()

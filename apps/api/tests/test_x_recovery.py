"""Crash windows and per-delivery isolation, without a real account or network."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import signal
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from redis.exceptions import ResponseError
from sqlalchemy import select

from apps.api.app.db import (
    Base, ChannelAuthorization, ChannelStatus, Database, DeliveryTask, DeliveryTaskStatus as Status,
    Subscription, SubscriptionStatus, TelegramChannel, TelegramUser, Workspace,
    WorkspaceMember, WorkspaceRole, WorkspaceXSource, XPost, XSource, XSourceStatus,
)
from apps.api.tests.test_delivery_worker import FakeConsumer, FakeDeliveryApi, build_worker
from apps.bot.telegram_api import TelegramApiError, TelegramPreflightError, TelegramPreflightTimeout
from apps.collector.enqueue import DeliveryTaskEnqueuer
from apps.delivery_queue import DeliveryQueueError, DeliveryQueueMessage, RedisDeliveryQueueConsumer
from apps.post_content import repost_key
from apps.runtime_guard import OperationTimeout
from apps.worker.service import normalized_utc


@pytest.fixture
def app(settings):
    # A file-backed database also exercises real SQLite locking across sessions.
    database = Database(settings.database_url)
    Base.metadata.create_all(database.engine)
    try:
        yield SimpleNamespace(state=SimpleNamespace(database=database))
    finally:
        database.dispose()


@pytest.fixture
def batch(app):
    messages = []
    with app.state.database.session_factory() as db:
        now = datetime.now(timezone.utc)
        workspace = Workspace(name="test")
        user = TelegramUser(telegram_id=88001, first_name="owner")
        db.add(WorkspaceMember(user=user, workspace=workspace, role=WorkspaceRole.owner))
        channel = TelegramChannel(workspace=workspace, telegram_chat_id=-10088001,
                                  title="test", status=ChannelStatus.active, bot_can_post=True)
        source = XSource(username="source", display_name="Source", x_user_id="101", status=XSourceStatus.active)
        # Recovery and acknowledgement tests require independent sends in one cycle.
        author = TelegramUser(telegram_id=88002, first_name="publisher", is_platform_admin=True)
        db.add_all([author, channel])
        db.flush()
        rule = Subscription(workspace=workspace, channel=channel, source=source, status=SubscriptionStatus.active,
                            created_by_user_id=author.id)
        db.add(rule)
        db.flush()
        db.add(WorkspaceXSource(workspace_id=workspace.id, x_source_id=source.id))
        for index in range(4):
            post = XPost(x_post_id=str(1000 + index), source=source, author_x_user_id="101",
                         x_created_at=now, text=f"sample {index}")
            task = DeliveryTask(
                id=f"{index:036d}", workspace=workspace, channel=channel, subscription=rule, post=post,
                status=Status.queued, redis_message_id=f"10-{index}", enqueued_at=now, created_at=now,
            )
            db.add(task)
            messages.append(DeliveryQueueMessage(task.redis_message_id, task.id))
        db.commit()
    return messages


def cycle(worker, count=4):
    return worker.run_once(count=count, block_ms=1, reclaim_idle_ms=600_000)


def test_sweep_without_any_redis_entries_never_requeues_processing_or_terminal(app, batch, caplog):
    session = app.state.database.session_factory
    with session() as db:
        stale, live, terminal, due = db.scalars(select(DeliveryTask).order_by(DeliveryTask.id))
        stale.status = live.status = Status.processing
        stale.updated_at = datetime.now(timezone.utc) - timedelta(minutes=11)
        stale.telegram_message_id = 73
        terminal.status = Status.sent
        db.commit()
    producer = Mock()
    producer.reconcile.return_value = "11-0"
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)
    worker._enqueuer = DeliveryTaskEnqueuer(session, producer)
    assert cycle(worker).processed == 0
    producer.reconcile.assert_called_once_with(batch[3].task_id, batch[3].message_id)
    producer.enqueue.assert_not_called()
    with session() as db:
        stale, live, terminal, due = db.scalars(select(DeliveryTask).order_by(DeliveryTask.id))
        assert [task.status for task in (stale, live, terminal, due)] == [
            Status.uncertain, Status.processing, Status.sent, Status.queued,
        ]
        assert stale.telegram_message_id == 73 and stale.next_attempt_at is None
        assert due.redis_message_id == "11-0"
    assert not api.calls and "abandoned_processing" in caplog.text
    assert batch[0].task_id not in caplog.text


def test_repair_rotates_over_healthy_prefix_without_touching_future_retry(app, batch):
    session = app.state.database.session_factory
    with session() as db:
        db.get(DeliveryTask, batch[3].task_id).next_attempt_at = datetime.now(timezone.utc) + timedelta(hours=1)
        db.commit()
    producer = Mock()
    producer.reconcile.side_effect = lambda task, old: "11-0" if task == batch[2].task_id else old
    enqueuer = DeliveryTaskEnqueuer(session, producer)
    assert [enqueuer.enqueue_pending(limit=1) for _ in range(4)] == [0, 0, 1, 0]
    assert [call.args[0] for call in producer.reconcile.call_args_list] == [m.task_id for m in batch[:3]]
    assert enqueuer.enqueue([batch[3].task_id]) == 0


def test_late_enqueue_cannot_overwrite_429_retry_or_block_next_message(app, batch, caplog):
    session = app.state.database.session_factory
    with session() as db:
        for msg in batch:
            task = db.get(DeliveryTask, msg.task_id)
            task.enqueued_at = task.redis_message_id = None
        db.commit()
    api = FakeDeliveryApi()
    api.errors["sendMessage"].append(TelegramApiError("sendMessage", 429, "synthetic", 60))
    worker, consumer = build_worker(app, api)

    def publish(task_id):
        if task_id == batch[0].task_id:
            raise DeliveryQueueError("private queue detail")
        if task_id == batch[1].task_id:
            assert worker.process_message(batch[1]) == Status.queued
            return batch[1].message_id
        return "123-1"

    producer = Mock()
    producer.enqueue.side_effect = publish
    assert DeliveryTaskEnqueuer(session, producer).enqueue_pending() == 2
    assert consumer.acked == [batch[1]]
    with session() as db:
        task = db.get(DeliveryTask, batch[1].task_id)
        assert task.status == Status.queued and task.attempt_count == 1
        assert task.enqueued_at is None and task.redis_message_id is None
        assert task.next_attempt_at is not None
    assert "private queue detail" not in caplog.text


def test_fresh_processing_claim_is_not_stolen_during_overlap(app, batch, monkeypatch):
    api = FakeDeliveryApi()
    original = api.call
    entered, resume = Event(), Event()

    def held_send(method, **params):
        entered.set()
        assert resume.wait(timeout=5)
        return original(method, **params)

    monkeypatch.setattr(api, "call", held_send)
    worker, consumer = build_worker(app, api)
    other, other_queue = build_worker(app, api)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(worker.process_message, batch[0])
        try:
            assert entered.wait(timeout=5)
            assert other.process_message(replace(batch[0], reclaimed=True)) == Status.processing
            assert not other_queue.acked
        finally:
            resume.set()
        assert first.result(timeout=5) == Status.sent
    assert len(api.calls) == 1 and consumer.acked == [batch[0]]


@pytest.mark.parametrize("later", [Status.queued, Status.sent, Status.processing, Status.uncertain])
@pytest.mark.parametrize("reply", ["429", "late_success"])
def test_late_worker_cannot_override_recovery_or_manual_review(app, batch, later, reply):
    session = app.state.database.session_factory

    def supersede(method, **params):
        with session() as db:
            task = db.get(DeliveryTask, batch[0].task_id)
            task.status = later
            task.review_action = "confirm_sent" if later == Status.sent else "retry"
            task.updated_at = datetime.now(timezone.utc) + timedelta(seconds=1)
            task.last_error_code = "reviewed"
            db.commit()
        if reply == "429":
            raise TelegramApiError(method, 429, "synthetic")
        return {"message_id": 55, "chat": {"id": params["chat_id"]}}

    api = Mock()
    api.call.side_effect = supersede
    worker, consumer = build_worker(app, api)
    assert worker.process_message(batch[0]) == Status.skipped
    assert not consumer.acked and api.call.call_count == 1
    with session() as db:
        task = db.get(DeliveryTask, batch[0].task_id)
        assert task.status == later and task.last_error_code == "reviewed"
        assert task.telegram_message_id is None and task.next_attempt_at is None


def test_ack_failure_replay_counts_only_real_sends_and_makes_room_for_new_work(app, batch):
    consumer = FakeConsumer()
    consumer.ack = Mock(side_effect=[DeliveryQueueError("deferred"), None, None])
    consumer.reclaim_stale = Mock(side_effect=[[], [replace(batch[0], reclaimed=True)]])
    consumer.read_new = Mock(side_effect=[[batch[0]], [batch[1]]])
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api, consumer)
    first, replay, fresh = [cycle(worker, count=1) for _ in range(3)]
    assert first.sent == 1 and first.ack_deferred
    assert replay.skipped == 1 and replay.sent == 0 and not replay.ack_deferred
    assert fresh.sent == 1 and len(api.calls) == 2
    assert consumer.read_new.call_args.kwargs["block_ms"] == 0


def test_source_scope_mismatch_blocked_and_repost_uses_public_link(app, batch):
    with app.state.database.session_factory() as db:
        wrong, repost, _, _ = db.scalars(select(DeliveryTask).order_by(DeliveryTask.id))
        wrong.post.source = XSource(username="other", display_name="Another Source")
        repost.post.x_post_id = repost_key(repost.post.x_source_id, "432101")
        db.commit()
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)
    assert worker.process_message(batch[0]) == Status.skipped
    assert worker.process_message(batch[1]) == Status.sent
    assert len(api.calls) == 1
    assert api.calls[0][1]["entities"][1]["url"] == "https://x.com/i/web/status/432101"


@pytest.mark.parametrize("retry_after", [-1, 0, "60", True, 10**30, 60])
def test_backoff_validates_retry_after(app, batch, retry_after):
    api = FakeDeliveryApi()
    api.errors["sendMessage"].append(TelegramApiError("sendMessage", 429, "synthetic", retry_after))
    worker, _ = build_worker(app, api)
    before = datetime.now(timezone.utc)
    assert worker.process_message(batch[0]) == Status.queued
    after = datetime.now(timezone.utc)
    delay = timedelta(seconds=60 if retry_after == 60 else 10)
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, batch[0].task_id)
        assert before + delay <= normalized_utc(task.next_attempt_at) <= after + delay


def test_bad_content_partial_receipt_and_timeout_skip_individually(app, batch, caplog, monkeypatch):
    with app.state.database.session_factory() as db:
        invalid, partial, _, _ = db.scalars(select(DeliveryTask).order_by(DeliveryTask.id))
        invalid.post.text = ""
        invalid.post.x_post_id = ""
        partial.telegram_message_id = 91
        db.commit()
    api = FakeDeliveryApi()
    worker, consumer = build_worker(app, api)
    original = worker._build_payload

    def build(task, *, bot_username=None):
        if task.id == batch[2].task_id:
            raise OperationTimeout("private post detail")
        return original(task, bot_username=bot_username)

    monkeypatch.setattr(worker, "_build_payload", build)
    consumer.read_new = Mock(return_value=batch)
    result = cycle(worker)
    assert result.sent == result.failed == result.uncertain == result.skipped == 1
    assert len(api.calls) == 1 and consumer.acked == batch
    assert "private post detail" not in caplog.text and all(m.task_id not in caplog.text for m in batch)
    with app.state.database.session_factory() as db:
        invalid, partial, timeout, sent = db.scalars(select(DeliveryTask).order_by(DeliveryTask.id))
        assert invalid.last_error_code == "delivery_invalid_payload"
        assert partial.telegram_message_id == 91 and partial.status == Status.uncertain
        assert timeout.last_error_code == "delivery_preflight_timeout" and sent.status == Status.sent


@pytest.mark.skipif(not hasattr(signal, "setitimer"), reason="requires POSIX timer")
def test_stalled_send_releases_next_message_but_is_never_repeated(app, batch, caplog):
    api = Mock()
    attempts = []

    def send(method, **params):
        attempts.append(method)
        if len(attempts) == 1:
            time.sleep(2)
        return {"message_id": 100 + len(attempts), "chat": {"id": params["chat_id"]}}

    api.call.side_effect = send
    worker, consumer = build_worker(app, api)
    worker._task_timeout = .5
    consumer.read_new = Mock(return_value=batch[:2])
    started = time.monotonic()
    result = cycle(worker)
    assert time.monotonic() - started < 1.8
    assert result.sent == result.uncertain == 1
    assert worker.process_message(batch[0]) == Status.uncertain and len(attempts) == 2
    assert "reason=timeout" in caplog.text


def test_partial_failure_and_unknown_codes_do_not_resend(app, batch):
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, batch[0].task_id).post.text = "文" * 4100
        db.commit()
    api = Mock()
    api.call.side_effect = [
        {"message_id": 20, "chat": {"id": -10088001}}, TelegramPreflightTimeout(),
        TelegramApiError("sendMessage", 0, "synthetic"), TelegramPreflightError("sendMessage", None, "synthetic"),
        {"message_id": 21, "chat": {"id": -10088001}},
    ]
    worker, consumer = build_worker(app, api)
    consumer.read_new = Mock(return_value=batch)
    result = cycle(worker)
    assert result.uncertain == 2 and result.failed == result.sent == 1
    assert worker.process_message(batch[0]) == Status.uncertain and api.call.call_count == 5
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, batch[0].task_id)
        assert task.telegram_message_id == 20 and task.next_attempt_at is None


@pytest.mark.parametrize("preference", ["empty", "owner", "demoted", "left"])
def test_permission_notice_obeys_membership_and_channel_preferences(app, batch, preference):
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, batch[0].task_id)
        user = db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 88001))
        member = db.scalar(select(WorkspaceMember).where(WorkspaceMember.user_id == user.id))
        db.add(ChannelAuthorization(channel_id=task.channel_id, telegram_user_id=user.id, telegram_role="creator"))
        task.channel.alert_recipient_user_ids = [] if preference == "empty" else [user.id]
        if preference == "demoted":
            member.role = WorkspaceRole.viewer
        if preference == "left":
            db.delete(member)
        db.commit()
    api = FakeDeliveryApi()
    api.errors["sendMessage"].append(TelegramApiError("sendMessage", 403, "forbidden"))
    worker, _ = build_worker(app, api)
    assert worker.process_message(batch[0]) == Status.failed
    assert [params["chat_id"] for _, params in api.calls[1:]] == ([88001] if preference == "owner" else [])


def test_redis_group_recreation_claim_cursor_and_malformed_frame(monkeypatch, caplog):
    client = Mock()
    ack = client.register_script.return_value
    client.xautoclaim.side_effect = [
        ResponseError("NOGROUP missing"),
        ["20-0", [], []],
        ["0-0", [("20-1", {"task_id": "a"})], []],
    ]
    entries = [("21-1", {"wrong": "private content"}), ("21-2", {"task_id": "b"})]
    client.xreadgroup.side_effect = [ResponseError("NOGROUP missing"), {"tasks": [entries]}]
    monkeypatch.setattr("apps.delivery_queue.Redis.from_url", lambda *args, **kwargs: client)
    queue = RedisDeliveryQueueConsumer("", stream_name="tasks", group_name="g", consumer_name="c")
    assert queue.reclaim_stale(min_idle_ms=1, count=1) == []
    assert queue.reclaim_stale(min_idle_ms=1, count=1) == []
    assert queue.reclaim_stale(min_idle_ms=1, count=1) == [DeliveryQueueMessage("20-1", "a", True)]
    assert client.xautoclaim.call_args.kwargs["start_id"] == "20-0"
    assert queue.read_new(count=1, block_ms=0) == []
    assert queue.read_new(count=2, block_ms=0) == [DeliveryQueueMessage("21-2", "b")]
    assert client.xreadgroup.call_args.kwargs["block"] is None
    assert client.xgroup_create.call_count == 2 and ack.call_count == 1
    assert ack.call_args.kwargs["args"][1] == "21-1"
    assert "private content" not in caplog.text

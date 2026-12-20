"""Two independent channels, fake Telegram requests and a file-backed database."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from io import BytesIO
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api.app.db import (
    ChannelStatus, DeliveryTask, DeliveryTaskStatus as Status, ForwardCooldown, ForwardKey,
    Subscription, SubscriptionStatus, TelegramChannel, TelegramUser, WorkspaceMember, WorkspaceRole,
)
from apps.api.tests.test_delivery_worker import FakeDeliveryApi, FakeMediaCache, build_worker, prepare_task
from apps.api.tests.test_post_pipeline import FakeQueue
from apps.bot.telegram_api import TelegramApiError, TelegramUpload
from apps.collector import enqueue
from apps.delivery_queue import DeliveryQueueMessage
from apps.worker import post_capture, service
from apps.worker.media import MediaPreparationError
from apps.worker.service import normalized_utc


@pytest.fixture
def pair(app, client, settings):
    first, _, _ = prepare_task(client, app, settings, telegram_id=68101, username="alpha", post_id="9001")
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, first.task_id)
        channel = TelegramChannel(workspace_id=task.workspace_id, title="B", telegram_chat_id=-10068102,
                                  status=ChannelStatus.active, bot_can_post=True)
        rule = Subscription(workspace_id=task.workspace_id, channel=channel, status=SubscriptionStatus.active,
                            x_source_id=task.subscription.x_source_id,
                            created_by_user_id=task.subscription.created_by_user_id)
        other = DeliveryTask(workspace_id=task.workspace_id, channel=channel, subscription=rule, post_id=task.post_id,
                             enqueued_at=task.enqueued_at, redis_message_id="2000-2",
                             created_at=task.created_at + timedelta(microseconds=1))
        db.add(other)
        db.commit()
        return first, DeliveryQueueMessage(other.redis_message_id, other.id)


def test_cross_channel_cooldown_survives_restart_and_requeues_at_300_seconds(app, pair, monkeypatch):
    first, second = pair
    session = app.state.database.session_factory
    # Keep the fake time no later than the real DB claim clock.
    start = datetime.now(timezone.utc) - timedelta(minutes=5)

    class Clock:
        elapsed = 0

        @classmethod
        def now(cls, tz):
            return start.astimezone(tz) + timedelta(seconds=cls.elapsed)

    monkeypatch.setattr(service, "datetime", Clock)
    monkeypatch.setattr(enqueue, "datetime", Clock)
    api, cache = FakeDeliveryApi(), FakeMediaCache()
    worker, _ = build_worker(app, api)
    assert worker.process_message(first) == Status.sent
    restarted, consumer = build_worker(app, api, max_attempts=1, media_cache=cache)
    assert restarted.process_message(second) == Status.queued
    assert consumer.acked == [second] and not cache.calls
    with session() as db:
        task = db.get(DeliveryTask, second.task_id)
        assert task.status == Status.queued and task.last_error_code == "forward_cooldown"
        assert task.attempt_count == 0 and task.enqueued_at is None and task.redis_message_id is None
        assert normalized_utc(task.next_attempt_at) == start + timedelta(seconds=300)

    producer = FakeQueue()
    enqueuer = enqueue.DeliveryTaskEnqueuer(session, producer)
    Clock.elapsed = 299.999
    assert restarted.process_message(second) == Status.queued
    assert enqueuer.enqueue_pending() == 0
    Clock.elapsed = 300
    assert enqueuer.enqueue_pending() == 1 and producer.task_ids == [second.task_id]
    with session() as db:
        due = DeliveryQueueMessage(db.get(DeliveryTask, second.task_id).redis_message_id, second.task_id)
    assert restarted.process_message(due) == Status.sent
    assert len(api.calls) == 2 and api.calls[0][1]["chat_id"] != api.calls[1][1]["chat_id"]


def test_redis_reordering_cannot_overtake_older_post(app, pair):
    first, second = pair
    api = FakeDeliveryApi()
    worker, consumer = build_worker(app, api)
    consumer.read_new = lambda **kwargs: [second, first]
    stats = worker.run_once(count=2, block_ms=1, reclaim_idle_ms=600_000)
    assert stats.sent == stats.skipped == 1 and stats.failed == stats.retried == 0
    with app.state.database.session_factory() as db:
        assert db.get(DeliveryTask, first.task_id).status == Status.sent
        assert db.get(DeliveryTask, second.task_id).last_error_code == "forward_cooldown"
    assert consumer.acked == [second, first] and len(api.calls) == 1


@pytest.mark.parametrize("owner", ["personal", "legacy_team", "distinct", "platform", "grant", "expired"])
def test_creator_fallback_admin_and_independent_users(app, pair, owner):
    first, second = pair
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, first.task_id)
        other = db.get(DeliveryTask, second.task_id)
        user = db.get(TelegramUser, task.subscription.created_by_user_id)
        if owner in {"personal", "legacy_team"}:
            other.subscription.created_by_user_id = None
            if owner == "legacy_team":
                task.subscription.created_by_user_id = None
                task.workspace.personal_owner_user_id = None
        elif owner == "distinct":
            another = TelegramUser(telegram_id=68102, first_name="manager")
            db.add(WorkspaceMember(user=another, workspace_id=task.workspace_id, role=WorkspaceRole.admin))
            db.flush()
            other.subscription.created_by_user_id = another.id
        elif owner == "platform":
            user.is_platform_admin = True
        else:
            now = datetime.now(timezone.utc)
            db.add(ForwardKey(token_hash=uuid4().hex, client_request_id=str(uuid4()), redeemed_by_user_id=user.id,
                              redeemed_at=now - timedelta(days=1), expires_at=now + timedelta(
                                  hours=1 if owner == "grant" else -1)))
        db.commit()
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)
    assert worker.process_message(first) == Status.sent
    limited = owner in {"personal", "legacy_team", "expired"}
    assert worker.process_message(second) == (Status.queued if limited else Status.sent)
    assert len(api.calls) == (1 if limited else 2)


def test_worker_losing_slot_during_preparation_keeps_last_attempt(app, pair, monkeypatch):
    first, second = pair
    entered, resume = Event(), Event()
    api = FakeDeliveryApi()
    original = api.call

    def hold_request(method, **params):
        entered.set()
        assert resume.wait(timeout=5)
        return original(method, **params)

    monkeypatch.setattr(api, "call", hold_request)
    worker, _ = build_worker(app, api)
    cache = FakeMediaCache()
    second_api = FakeDeliveryApi()
    other, consumer = build_worker(app, second_api, max_attempts=1, media_cache=cache)
    check = service.task_deadline

    def stale_read(db, task, now, *, reserve=False):
        # Simulate a worker that saw a free slot before starting its download.
        if task.id == second.task_id and not reserve:
            return None
        return check(db, task, now, reserve=reserve)

    monkeypatch.setattr(service, "task_deadline", stale_read)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(worker.process_message, first)
        try:
            assert entered.wait(timeout=5)
            assert other.process_message(second) == Status.queued
            assert cache.calls and all(item.file.closed for item in cache.uploads)
            assert consumer.acked == [second] and not second_api.calls
            with app.state.database.session_factory() as db:
                task = db.get(DeliveryTask, second.task_id)
                assert task.attempt_count == 0 and task.last_error_code == "forward_cooldown"
                assert task.redis_message_id is None and task.enqueued_at is None
                slot = db.scalar(select(ForwardCooldown))
                assert slot and task.next_attempt_at == slot.next_allowed_at
        finally:
            resume.set()
        assert pending.result(timeout=5) == Status.sent


@pytest.mark.parametrize("code, outcome", [(429, Status.queued), (403, Status.failed), (502, Status.uncertain)])
def test_only_definite_rejections_release_the_slot(app, pair, code, outcome):
    first, second = pair
    api = FakeDeliveryApi()
    api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", code, "synthetic", 60))
    worker, _ = build_worker(app, api)
    assert worker.process_message(first) == outcome
    assert worker.process_message(second) == (Status.queued if outcome == Status.uncertain else Status.sent)


@pytest.mark.parametrize("admin", [False, True])
def test_channel_retry_survives_worker_restart_and_excludes_other_channels(app, pair, admin):
    from apps.api.app.db import XPost
    from apps.forward_cooldown import channel_deadline, defer_channel, trial_deadline
    from types import SimpleNamespace

    first, independent = pair
    session = app.state.database.session_factory
    with session.begin() as db:
        task = db.get(DeliveryTask, first.task_id)
        db.scalar(select(TelegramUser).where(TelegramUser.telegram_id == 68101)).is_platform_admin = admin
        post = XPost(x_post_id="9002", x_source_id=task.post.x_source_id, author_x_user_id=task.post.author_x_user_id,
                     text="second", x_created_at=task.post.x_created_at)
        later = DeliveryTask(channel_id=task.channel_id, subscription_id=task.subscription_id, post=post,
                             workspace_id=task.workspace_id, enqueued_at=task.enqueued_at, redis_message_id="2001-2")
        db.add(later)
        db.flush()
        message = DeliveryQueueMessage(later.redis_message_id, later.id)
    api = FakeDeliveryApi()
    api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", 429, "synthetic", 90))
    assert build_worker(app, api)[0].process_message(first) == Status.queued
    restarted, _ = build_worker(app, api)
    assert restarted.process_message(message) == Status.queued
    assert len(api.calls) == 1
    with session.begin() as db:
        blocked = db.get(DeliveryTask, message.task_id)
        assert blocked.last_error_code == "telegram_429"
        until = normalized_utc(db.get(DeliveryTask, first.task_id).next_attempt_at)
        assert blocked.attempt_count == 0 and normalized_utc(blocked.next_attempt_at) == until
        now = datetime.now(timezone.utc)
        defer_channel(db, blocked.channel_id, now + timedelta(seconds=3))
        assert trial_deadline(db, SimpleNamespace(channel_id=blocked.channel_id), now) == until
        assert channel_deadline(db, blocked.channel_id, until) is None
    assert restarted.process_message(independent) == Status.sent


def test_late_rejection_cannot_release_someone_elses_reservation(app, pair, monkeypatch):
    first, second = pair
    api = FakeDeliveryApi()

    def late_rejection(method, **params):
        with app.state.database.session_factory.begin() as db:
            db.scalar(select(ForwardCooldown)).reserved_by = "trial:replacement"
        raise TelegramApiError(method, 429, "synthetic", 60)

    monkeypatch.setattr(api, "call", late_rejection)
    worker, _ = build_worker(app, api)
    assert worker.process_message(first) == Status.queued
    with app.state.database.session_factory() as db:
        assert db.scalar(select(ForwardCooldown.reserved_by)) == "trial:replacement"
    assert worker.process_message(second) == Status.queued


def test_media_only_capture_unavailable_skips_without_taking_a_slot(app, pair, monkeypatch, caplog):
    first, second = pair
    session = app.state.database.session_factory
    with session.begin() as db:
        db.get(DeliveryTask, first.task_id).post.text = ""
    cache, api = FakeMediaCache(), FakeDeliveryApi()
    cache.errors.extend(MediaPreparationError("media_type_invalid", retryable=False) for _ in range(2))

    def unavailable(url):
        with session() as db:
            assert db.scalar(select(ForwardCooldown)) is None
        raise post_capture.CaptureUnavailable("capture_login_required")

    monkeypatch.setattr(post_capture, "capture_post", unavailable)
    worker, consumer = build_worker(app, api, media_cache=cache)
    assert worker.process_message(first) == Status.skipped
    assert not api.calls and consumer.acked == [first]
    assert "capture_login_required" in caplog.text and first.task_id not in caplog.text
    with session() as db:
        task = db.get(DeliveryTask, first.task_id)
        assert task.last_error_code == "capture_login_required" and task.next_attempt_at is None
    assert worker.process_message(second) == Status.sent


@pytest.mark.parametrize("intervening_trial", [False, True])
def test_rejected_album_reserves_again_only_after_screenshot(app, pair, monkeypatch, intervening_trial):
    first, second = pair
    session = app.state.database.session_factory
    with session.begin() as db:
        task = db.get(DeliveryTask, first.task_id)
        task.post.text = ""
        user_id = task.subscription.created_by_user_id
    api = FakeDeliveryApi()
    api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", 400, "telegram_rejected"))
    upload = TelegramUpload(BytesIO(b"image"), "post.jpg", "image/jpeg", 5)
    start = datetime.now(timezone.utc) - timedelta(seconds=18)

    class Clock:
        instant = start

        @classmethod
        def now(cls, tz):
            return cls.instant.astimezone(tz)

    def capture(url):
        with session.begin() as db:
            assert db.scalar(select(ForwardCooldown)) is None
            Clock.instant += timedelta(seconds=18)
            if intervening_trial:
                db.add(ForwardCooldown(subject=f"user:{user_id}", reserved_by="trial:concurrent",
                                       next_allowed_at=Clock.instant + timedelta(seconds=300)))
        return upload

    monkeypatch.setattr(service, "datetime", Clock)
    monkeypatch.setattr(post_capture, "capture_post", capture)
    worker, consumer = build_worker(app, api, max_attempts=1)
    assert worker.process_message(first) == (Status.queued if intervening_trial else Status.sent)
    assert consumer.acked == [first] and upload.file.closed
    with session() as db:
        task = db.get(DeliveryTask, first.task_id)
        slot = db.scalar(select(ForwardCooldown))
        assert normalized_utc(slot.next_allowed_at) == start + timedelta(seconds=318)
        if intervening_trial:
            assert slot.reserved_by == "trial:concurrent" and task.attempt_count == 0
            assert task.next_attempt_at == slot.next_allowed_at and task.last_error_code == "forward_cooldown"
            assert len(api.calls) == 1
        else:
            assert task.last_error_code == "post_capture_sent"
            assert [method for method, _ in api.calls] == ["sendMediaGroup", "sendPhoto"]
    assert worker.process_message(second) == Status.queued


@pytest.mark.parametrize("partial", [False, True])
def test_split_message_counts_once_even_with_late_rate_limit(app, pair, partial):
    first, second = pair
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, first.task_id)
        task.template_layout = "text_first"
        db.commit()
    api = FakeDeliveryApi()
    if partial:
        api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", 429, "synthetic", 60))
    worker, _ = build_worker(app, api)
    assert worker.process_message(first) == (Status.uncertain if partial else Status.sent)
    assert worker.process_message(second) == Status.queued
    assert [method for method, _ in api.calls] == ["sendMessage", "sendMediaGroup"]

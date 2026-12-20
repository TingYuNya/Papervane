from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Any
from urllib.parse import urlsplit

import pytest

from sqlalchemy import select

from apps.api.app.db import (
    AuditLog,
    ChannelStatus,
    DeliveryTask,
    DeliveryTaskStatus,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
)
from apps.api.tests.test_post_pipeline import FakePostApi, FakeQueue, activate_pipeline, envelope
from apps.bot.telegram_api import TelegramApiError, TelegramUpload
from apps.collector.service import CollectorService
from apps.delivery_queue import DeliveryQueueMessage
from apps.worker.service import DeliveryWorkerService, split_text
from apps.worker.media import MediaPreparationError


class FakeConsumer:
    def __init__(self) -> None:
        self.acked: list[DeliveryQueueMessage] = []
        self.initialized = False

    def ensure_group(self) -> None:
        self.initialized = True

    def read_new(self, *, count: int, block_ms: int) -> list[DeliveryQueueMessage]:
        return []

    def reclaim_stale(self, *, min_idle_ms: int, count: int) -> list[DeliveryQueueMessage]:
        return []

    def ack(self, message: DeliveryQueueMessage) -> None:
        self.acked.append(message)


class FakeDeliveryApi:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.errors: dict[str, list[TelegramApiError]] = defaultdict(list)
        self.next_message_id = 100

    def call(self, method: str, **params: Any) -> Any:
        self.calls.append((method, params))
        if self.errors[method]:
            raise self.errors[method].pop(0)
        self.next_message_id += 1
        result = {"message_id": self.next_message_id, "chat": {"id": params["chat_id"]}}
        if method == "sendMediaGroup":
            items = [dict(result, message_id=self.next_message_id + i) for i in range(len(params["media"]))]
            self.next_message_id += len(items) - 1
            return items
        return result


def prepare_task(
    client,
    app,
    settings,
    *,
    telegram_id: int,
    username: str,
    post_id: str,
    include_images: bool = True,
) -> tuple[DeliveryQueueMessage, str, str]:
    _, channel, source, rule = activate_pipeline(
        client,
        app,
        settings,
        telegram_id=telegram_id,
        username=username,
    )
    if not include_images:
        with app.state.database.session_factory() as db:
            subscription = db.get(Subscription, rule["id"])
            assert subscription is not None
            subscription.include_images = False
            db.commit()
    producer = FakeQueue()
    collector = CollectorService(app.state.database.session_factory, FakePostApi(), queue=producer)
    assert collector.process_envelope(envelope(source["id"], post_id=post_id)) is True
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        assert task is not None and task.redis_message_id is not None
        message = DeliveryQueueMessage(message_id=task.redis_message_id, task_id=task.id)
    return message, channel["id"], rule["id"]


class FakeMediaCache:
    download_timeout_seconds = 60

    def __init__(self):
        self.calls = []
        self.uploads = []
        self.errors = []

    def prepare(self, url, media_type, *, deadline=None):
        self.calls.append((url, media_type, deadline))
        if self.errors:
            raise self.errors.pop(0)
        content = url.encode()
        upload = TelegramUpload(BytesIO(content), urlsplit(url).path.rsplit("/", 1)[-1], "image/jpeg" if media_type == "photo" else "video/mp4", len(content))
        self.uploads.append(upload)
        return upload


def build_worker(app, api: FakeDeliveryApi, consumer: FakeConsumer | None = None, *,
                 max_attempts: int = 5, media_cache=None, bot_username=None):
    queue = consumer or FakeConsumer()
    return DeliveryWorkerService(
        app.state.database.session_factory,
        queue,
        api,
        media_cache=media_cache or FakeMediaCache(),
        bot_username=bot_username,
        max_attempts=max_attempts,
        retry_base_seconds=10,
    ), queue


def test_worker_sends_media_group_and_marks_task_sent(client, app, settings) -> None:
    message, _, _ = prepare_task(client, app, settings, telegram_id=51001, username="openai", post_id="900")
    api = FakeDeliveryApi()
    worker, consumer = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.sent

    assert [method for method, _ in api.calls] == ["sendMediaGroup"]
    media = api.calls[0][1]["media"]
    assert len(media) == 2
    assert media[0]["caption"] == "post 900\n\n— OpenAI · X / openai\n发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖"
    assert media[0]['caption_entities'] == [
        {'type': 'italic', 'offset': 10, 'length': 21},
        {'type': 'text_link', 'offset': 59, 'length': 8, 'url': 'https://x.com/openai/status/900'},
    ]
    assert 'caption' not in media[1]
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task is not None
        assert task.status == DeliveryTaskStatus.sent
        assert task.attempt_count == 1
        assert task.telegram_message_id == 101
    assert consumer.acked == [message]


def test_worker_sends_single_photo_with_body_only_caption(client, app, settings) -> None:
    message, _, _ = prepare_task(client, app, settings, telegram_id=51501, username="linear", post_id="9001")
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task is not None
        for media in sorted(task.post.media, key=lambda item: item.position)[1:]:
            db.delete(media)
        db.commit()
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.sent

    assert [method for method, _ in api.calls] == ["sendPhoto"]
    params = api.calls[0][1]
    assert params["photo"].filename == "a.jpg"
    assert params["caption"] == "post 9001\n\n— OpenAI · X / linear\n发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖"
    assert "reply_markup" not in params
    assert params["caption_entities"][1]["url"] == "https://x.com/linear/status/9001"


def test_worker_sends_video_with_body_only_caption(client, app, settings) -> None:
    message, _, _ = prepare_task(client, app, settings, telegram_id=51701, username="youtube", post_id="9002")
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task is not None
        media_items = sorted(task.post.media, key=lambda item: item.position)
        media_items[0].media_type = "video"
        media_items[0].url = "https://video.twimg.com/example.mp4"
        for media in media_items[1:]:
            db.delete(media)
        db.commit()
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.sent

    assert [method for method, _ in api.calls] == ["sendVideo"]
    params = api.calls[0][1]
    assert params["video"].filename == "example.mp4"
    assert params["caption"] == "post 9002\n\n— OpenAI · X / youtube\n发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖"
    assert params["caption_entities"][1]["url"].endswith("/status/9002")


def test_worker_sends_media_only_post_without_empty_text_message(client, app, settings) -> None:
    message, _, _ = prepare_task(client, app, settings, telegram_id=51801, username="vimeo", post_id="9003")
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task is not None
        task.post.text = ""
        media_items = sorted(task.post.media, key=lambda item: item.position)
        media_items[0].media_type = "video"
        media_items[0].url = "https://video.twimg.com/media-only.mp4"
        for media in media_items[1:]:
            db.delete(media)
        db.commit()
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.sent

    assert [method for method, _ in api.calls] == ["sendVideo"]
    assert api.calls[0][1]["video"].filename == "media-only.mp4"
    assert api.calls[0][1]["caption"] == "— OpenAI · X / vimeo\n发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖"
    assert api.calls[0][1]["caption_entities"][1]["url"].endswith("/status/9003")


def test_worker_uses_include_images_snapshot(client, app, settings) -> None:
    message, _, rule_id = prepare_task(
        client,
        app,
        settings,
        telegram_id=52001,
        username="github",
        post_id="901",
        include_images=False,
    )
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        rule = db.get(Subscription, rule_id)
        assert task is not None and rule is not None
        assert task.include_images is False
        rule.include_images = True
        db.commit()
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.sent

    assert [method for method, _ in api.calls] == ["sendMessage"]
    assert api.calls[0][1]["text"] == "post 901\n\n— OpenAI · X / github\n发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖"
    assert api.calls[0][1]["entities"][1]["url"].endswith("/status/901")


def test_media_http_400_falls_back_to_text_without_retry(client, app, settings) -> None:
    message, _, _ = prepare_task(client, app, settings, telegram_id=53001, username="telegram", post_id="902")
    api = FakeDeliveryApi()
    api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", 400, "wrong file identifier"))
    worker, _ = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.sent

    assert [method for method, _ in api.calls] == ["sendMediaGroup", "sendMessage"]
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task is not None
        assert task.status == DeliveryTaskStatus.sent
        assert task.last_error_code == "telegram_media_fallback"


def test_rate_limit_schedules_retry_and_releases_queue_dedupe(client, app, settings) -> None:
    message, _, _ = prepare_task(client, app, settings, telegram_id=54001, username="mozilla", post_id="903")
    api = FakeDeliveryApi()
    api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", 429, "Too Many Requests", retry_after=60))
    worker, consumer = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.queued

    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task is not None
        assert task.status == DeliveryTaskStatus.queued
        assert task.attempt_count == 1
        assert task.next_attempt_at is not None
        assert task.enqueued_at is None
        assert task.redis_message_id is None
    assert consumer.acked == [message]


def test_network_failure_is_uncertain_and_not_retried(client, app, settings) -> None:
    message, _, _ = prepare_task(client, app, settings, telegram_id=55001, username="cloudflare", post_id="904")
    api = FakeDeliveryApi()
    api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", None, "network_unavailable"))
    worker, _ = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.uncertain

    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task is not None
        assert task.status == DeliveryTaskStatus.uncertain
        assert task.next_attempt_at is None
        assert task.last_error_code == "telegram_network_uncertain"


def test_permission_failure_pauses_channel_and_subscription(client, app, settings) -> None:
    message, channel_id, rule_id = prepare_task(client, app, settings, telegram_id=56001, username="xdevelopers", post_id="905")
    api = FakeDeliveryApi()
    api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", 403, "Forbidden: bot is not a member"))
    worker, _ = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.failed

    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        channel = db.get(TelegramChannel, channel_id)
        rule = db.get(Subscription, rule_id)
        assert task is not None and channel is not None and rule is not None
        assert task.status == DeliveryTaskStatus.failed
        assert channel.status == ChannelStatus.permission_lost
        assert channel.bot_can_post is False
        assert rule.status == SubscriptionStatus.paused
        assert db.scalar(select(AuditLog).where(AuditLog.action == "channel.permission_lost")) is not None


def test_reclaimed_processing_task_becomes_uncertain_without_resend(client, app, settings) -> None:
    message, _, _ = prepare_task(client, app, settings, telegram_id=57001, username="gitlab", post_id="906")
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task is not None
        task.status = DeliveryTaskStatus.processing
        task.updated_at = datetime.now(timezone.utc) - timedelta(minutes=11)
        db.commit()
    reclaimed = DeliveryQueueMessage(message_id=message.message_id, task_id=message.task_id, reclaimed=True)
    api = FakeDeliveryApi()
    worker, consumer = build_worker(app, api)

    assert worker.process_message(reclaimed) == DeliveryTaskStatus.uncertain

    assert api.calls == []
    assert consumer.acked == [reclaimed]
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task is not None
        assert task.status == DeliveryTaskStatus.uncertain
        assert task.last_error_code == "worker_reclaimed_processing_task"


def test_split_text_preserves_full_content() -> None:
    text = ("第一段内容\n" * 900) + "结束"

    chunks = split_text(text, 4000)

    assert len(chunks) > 1
    assert all(len(chunk) <= 4000 for chunk in chunks)
    assert "".join(chunks).replace("\n", "") == text.replace("\n", "")

def test_telegram_server_error_is_uncertain(client, app, settings) -> None:
    message, _, _ = prepare_task(client, app, settings, telegram_id=58001, username="vercel", post_id="907")
    api = FakeDeliveryApi()
    api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", 502, "Bad Gateway"))
    worker, _ = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.uncertain

    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task is not None
        assert task.status == DeliveryTaskStatus.uncertain
        assert task.last_error_code == "telegram_502"


def test_long_text_is_split_before_sending_media(client, app, settings) -> None:
    message, _, _ = prepare_task(client, app, settings, telegram_id=59001, username="notionhq", post_id="908")
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task is not None
        task.post.text = "长正文 " * 1200
        db.commit()
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)

    assert worker.process_message(message) == DeliveryTaskStatus.sent

    methods = [method for method, _ in api.calls]
    assert methods.count("sendMessage") >= 2
    assert methods[-1] == "sendMediaGroup"
    message_calls = [params for method, params in api.calls if method == "sendMessage"]
    assert all(len(params["text"]) <= 4000 for params in message_calls)
    assert all("reply_markup" not in params for _, params in api.calls)
    assert message_calls[-1]["entities"][1]["url"].endswith("/status/908")
    assert all("🕒" not in params["text"] and "👤" not in params["text"] for params in message_calls)


def test_worker_uses_beijing_time_even_in_new_york_workspace(client, app, settings):
    message, _, _ = prepare_task(client, app, settings, telegram_id=52081, username="writer",
                                 post_id="928", include_images=False)
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, message.task_id).workspace.timezone = 'America/New_York'
        db.commit()
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api, bot_username='sky_demo_bot')
    assert worker.process_message(message) == DeliveryTaskStatus.sent
    [(method, params)] = api.calls
    assert method == 'sendMessage' and 'reply_markup' not in params
    assert params['text'].endswith('发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖  ·  @sky_demo_bot')
    assert [e['url'] for e in params['entities'] if e['type'] == 'text_link'] == [
        'https://x.com/writer/status/928', 'https://t.me/sky_demo_bot',
    ]


@pytest.mark.parametrize("layout", ["auto", "text_first"])
def test_worker_prepares_all_media_before_first_send_and_closes_files(client, app, settings, layout):
    message, _, _ = prepare_task(client, app, settings, telegram_id=61001, username="media", post_id="910")
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, message.task_id).template_layout = layout
        db.commit()
    cache = FakeMediaCache()

    class InspectApi(FakeDeliveryApi):
        def call(self, method, **params):
            assert len(cache.calls) == 2
            assert all(not item.file.closed for item in cache.uploads)
            return super().call(method, **params)

    api = InspectApi()
    worker, _ = build_worker(app, api, media_cache=cache)
    assert worker.process_message(message) == DeliveryTaskStatus.sent
    assert cache.calls[0][2] == cache.calls[1][2]
    assert all(item.file.closed for item in cache.uploads)
    group = next(params for method, params in api.calls if method == "sendMediaGroup")
    assert [item["media"].filename for item in group["media"]] == ["a.jpg", "b.jpg"]


def test_include_media_false_skips_download(client, app, settings):
    message, _, _ = prepare_task(client, app, settings, telegram_id=61002, username="nomedia", post_id="911", include_images=False)
    cache = FakeMediaCache()
    worker, _ = build_worker(app, FakeDeliveryApi(), media_cache=cache)
    assert worker.process_message(message) == DeliveryTaskStatus.sent
    assert cache.calls == []


@pytest.mark.parametrize("error_code", ["media_network_error", "media_length_invalid", "media_cache_error"])
def test_transient_download_failure_retries_without_any_telegram_request(client, app, settings, error_code):
    message, channel_id, _ = prepare_task(client, app, settings, telegram_id=61003, username="timeout", post_id="912")
    cache = FakeMediaCache()
    cache.errors.append(MediaPreparationError(error_code, retryable=True))
    api = FakeDeliveryApi()
    worker, queue = build_worker(app, api, media_cache=cache)
    assert worker.process_message(message) == DeliveryTaskStatus.queued
    assert api.calls == []
    assert queue.acked == [message]
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.telegram_message_id is None
        assert task.next_attempt_at is not None
        assert task.redis_message_id is None
        assert task.last_error_code == error_code
        assert db.get(TelegramChannel, channel_id).bot_can_post


def test_timeout_immediately_skips_without_retries_or_telegram(client, app, settings, caplog):
    message, _, _ = prepare_task(client, app, settings, telegram_id=61103, username="timed", post_id="921")
    cache = FakeMediaCache()
    cache.errors.append(MediaPreparationError("media_timeout", retryable=True))
    api = FakeDeliveryApi()
    worker, queue = build_worker(app, api, media_cache=cache)
    assert worker.process_message(message) == DeliveryTaskStatus.skipped
    assert queue.acked == [message] and not api.calls
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.last_error_code == "delivery_preflight_timeout" and task.next_attempt_at is None
    assert "reason=timeout" in caplog.text and message.task_id not in caplog.text


def test_pausing_while_preparing_media_stops_the_first_send(client, app, settings):
    message, _, _ = prepare_task(client, app, settings, telegram_id=61104, username="stopped", post_id="922")

    class PausingCache(FakeMediaCache):
        def prepare(self, *args, **kwargs):
            with app.state.database.session_factory() as db:
                db.get(DeliveryTask, message.task_id).subscription.status = SubscriptionStatus.paused
                db.commit()
            return super().prepare(*args, **kwargs)

    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api, media_cache=PausingCache())
    assert worker.process_message(message) == DeliveryTaskStatus.skipped
    assert not api.calls


@pytest.mark.parametrize("retryable", [True, False])
def test_failed_media_preserves_body_and_link_after_retry_policy(client, app, settings, retryable):
    message, _, _ = prepare_task(client, app, settings, telegram_id=61004, username="fallback", post_id="913")
    cache = FakeMediaCache()
    cache.errors.extend(MediaPreparationError("media_size_invalid", retryable=retryable) for _ in range(2))
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api, media_cache=cache, max_attempts=1)
    assert worker.process_message(message) == DeliveryTaskStatus.sent
    assert [method for method, _ in api.calls] == ["sendMessage"]
    assert api.calls[0][1]["text"] == "post 913\n\n— OpenAI · X / fallback\n发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖"
    assert api.calls[0][1]["entities"][1]["url"].endswith("/status/913")
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.last_error_code == "media_size_invalid_fallback"
        workspace_id = task.workspace_id
    response = client.get(f"/api/v1/workspaces/{workspace_id}/deliveries/{message.task_id}")
    assert response.status_code == 200
    assert response.json()["error_message"] == "媒体为空或超过文件及缓存大小限制，已降级为文字消息"
    assert response.json()["can_retry"] is False


def test_media_only_invalid_download_captures_public_page_with_link(client, app, settings, monkeypatch):
    from apps.worker import post_capture
    monkeypatch.setattr(post_capture, "capture_post", lambda url: TelegramUpload(
        BytesIO(b"capture"), "capture.jpg", "image/jpeg", 7))
    message, _, _ = prepare_task(client, app, settings, telegram_id=61005, username="emptybody", post_id="914")
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, message.task_id).post.text = ""
        db.commit()
    cache = FakeMediaCache()
    cache.errors.extend(MediaPreparationError("media_type_invalid", retryable=False) for _ in range(2))
    api = FakeDeliveryApi()
    worker, queue = build_worker(app, api, media_cache=cache)
    assert worker.process_message(message) == DeliveryTaskStatus.sent
    assert [method for method, _ in api.calls] == ["sendPhoto"]
    assert api.calls[0][1]["photo"].file.closed
    assert api.calls[0][1]["caption_entities"][1]["url"] == "https://x.com/emptybody/status/914"
    assert queue.acked == [message]
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.last_error_code == "post_capture_sent"
        assert task.next_attempt_at is None


def test_second_download_failure_closes_first_file_without_partial_send(client, app, settings):
    message, _, _ = prepare_task(client, app, settings, telegram_id=61006, username="partial", post_id="915")
    api = FakeDeliveryApi()

    class PartialCache(FakeMediaCache):
        def prepare(self, *args, **kwargs):
            if self.calls:
                assert api.calls == []
                raise MediaPreparationError("media_network_error", retryable=True)
            return super().prepare(*args, **kwargs)

    cache = PartialCache()
    worker, _ = build_worker(app, api, media_cache=cache)
    assert worker.process_message(message) == DeliveryTaskStatus.queued
    assert api.calls == []
    assert cache.uploads[0].file.closed


@pytest.mark.parametrize("code", [429, 502, 403])
def test_media_error_after_text_first_stays_uncertain(client, app, settings, code):
    message, _, _ = prepare_task(client, app, settings, telegram_id=61007, username="textfirst", post_id="916")
    with app.state.database.session_factory() as db:
        db.get(DeliveryTask, message.task_id).template_layout = "text_first"
        db.commit()
    api = FakeDeliveryApi()
    api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", code, "test_error"))
    cache = FakeMediaCache()
    worker, _ = build_worker(app, api, media_cache=cache)
    assert worker.process_message(message) == DeliveryTaskStatus.uncertain
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.telegram_message_id == 101
        assert task.next_attempt_at is None
    calls = len(api.calls)
    assert worker.process_message(message) == DeliveryTaskStatus.uncertain
    assert len(api.calls) == calls
    assert all(item.file.closed for item in cache.uploads)


def test_text_fallback_rejection_is_not_attempted_twice(client, app, settings):
    message, _, _ = prepare_task(client, app, settings, telegram_id=61008, username="rejected", post_id="917")
    cache = FakeMediaCache()
    cache.errors.extend(MediaPreparationError("media_url_invalid", retryable=False) for _ in range(2))
    api = FakeDeliveryApi()
    api.errors["sendMessage"].append(TelegramApiError("sendMessage", 400, "message_rejected"))
    worker, _ = build_worker(app, api, media_cache=cache)
    assert worker.process_message(message) == DeliveryTaskStatus.failed
    assert [method for method, _ in api.calls] == ["sendMessage"]


@pytest.mark.parametrize('code', [400, 429, 502, None])
def test_first_text_success_then_second_text_failure_is_uncertain_without_resend(client, app, settings, monkeypatch, code):
    message, _, _ = prepare_task(client, app, settings, telegram_id=61101, username='authorfail', post_id='918')
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        task.post.text = '文' * 4100
        db.commit()
    api = FakeDeliveryApi()
    original_call = api.call

    def fail_second_message(method, **params):
        if len(api.calls) == 1:
            api.errors['sendMessage'].append(TelegramApiError('sendMessage', code, 'second_text_failed'))
        return original_call(method, **params)

    monkeypatch.setattr(api, 'call', fail_second_message)
    worker, consumer = build_worker(app, api)
    assert worker.process_message(message) == DeliveryTaskStatus.uncertain
    assert [method for method, _ in api.calls] == ['sendMessage', 'sendMessage']
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        assert task.telegram_message_id == 101
        assert task.next_attempt_at is None
        assert task.attempt_count == 1
    assert worker.process_message(message) == DeliveryTaskStatus.uncertain
    assert len(api.calls) == 2
    assert message in consumer.acked


@pytest.mark.parametrize('include_images', [True, False])
def test_worker_removes_only_confirmed_media_link_without_changing_original(client, app, settings, include_images):
    message, _, _ = prepare_task(client, app, settings, telegram_id=61102, username='cleanlinks', post_id='919', include_images=include_images)
    original = '图片https://t.co/media。普通 https://t.co/normal'
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        task.post.text = original
        task.post.media_short_urls = ['https://t.co/media']
        db.commit()
    api = FakeDeliveryApi()
    worker, _ = build_worker(app, api)
    assert worker.process_message(message) == DeliveryTaskStatus.sent
    if include_images:
        rendered = api.calls[0][1]['media'][0]['caption']
        assert rendered == '图片。普通 https://t.co/normal\n\n— OpenAI · X / cleanlinks\n发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖'
    else:
        rendered = api.calls[0][1]['text']
        assert rendered.startswith('图片。普通 https://t.co/normal')
        assert api.calls[0][1]['link_preview_options'] == {'is_disabled': True}
    with app.state.database.session_factory() as db:
        assert db.get(DeliveryTask, message.task_id).post.text == original


@pytest.mark.parametrize('failure', ['missing_url', 'download', 'telegram'])
def test_media_unavailable_keeps_only_original_link_and_preserves_other_links(client, app, settings, failure):
    message, _, _ = prepare_task(client, app, settings, telegram_id=61103, username='fallbacklinks', post_id='920')
    original = '正文 https://t.co/media 普通 https://t.co/normal'
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        task.post.text = original
        task.post.media_short_urls = ['https://t.co/media']
        if failure == 'missing_url':
            for media in task.post.media:
                media.url = None
        db.commit()
    cache = FakeMediaCache()
    api = FakeDeliveryApi()
    if failure == 'download':
        cache.errors.extend(MediaPreparationError('media_size_invalid', retryable=False) for _ in range(2))
    elif failure == 'telegram':
        api.errors['sendMediaGroup'].append(TelegramApiError('sendMediaGroup', 400, 'wrong file identifier'))
    worker, _ = build_worker(app, api, media_cache=cache)
    assert worker.process_message(message) == DeliveryTaskStatus.sent
    messages = [params for method, params in api.calls if method == 'sendMessage']
    assert len(messages) == 1
    assert 'https://t.co/media' not in messages[0]['text']
    assert 'https://t.co/normal' in messages[0]['text']
    assert messages[0]['link_preview_options'] == {'is_disabled': True}
    assert messages[0]['entities'][1]['url'].endswith('/status/920')
    with app.state.database.session_factory() as db:
        assert db.get(DeliveryTask, message.task_id).post.text == original

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from apps.api.app.db import (
    ChannelStatus,
    DeliveryTask,
    DeliveryTaskStatus,
    Subscription,
    SubscriptionStatus,
    TelegramChannel,
    XPost,
    XPostMedia,
    XSource,
    XSourceStatus,
)
from apps.api.tests.test_workspace_resources import create_channel, create_rule, create_source, login
from apps.collector.rules import stream_rule_tag
from apps.collector.service import CollectorService
from apps.delivery_queue import DeliveryQueueError
from apps.x_api import XPostEnvelope


class FakeQueue:
    def __init__(self, *, failing: bool = False) -> None:
        self.failing = failing
        self.task_ids: list[str] = []

    def enqueue(self, task_id: str) -> str:
        if self.failing:
            raise DeliveryQueueError("queue unavailable")
        self.task_ids.append(task_id)
        return f"1000-{len(self.task_ids)}"


class FakePostApi:
    def __init__(self) -> None:
        self.posts: list[XPostEnvelope] = []
        self.fetch_calls: list[tuple[str, str, int]] = []

    def fetch_user_posts(self, x_user_id: str, *, since_id: str, max_pages: int = 3) -> list[XPostEnvelope]:
        self.fetch_calls.append((x_user_id, since_id, max_pages))
        return list(self.posts)


def activate_pipeline(client: TestClient, app, settings, *, telegram_id: int, username: str = "openai") -> tuple[str, dict, dict, dict]:
    workspace_id = login(client, settings, telegram_id)["current_workspace"]["id"]
    channel = create_channel(client, workspace_id, -10000000 - telegram_id)
    source = create_source(client, workspace_id, username)
    rule = create_rule(client, workspace_id, channel["id"], source["id"])
    with app.state.database.session_factory() as db:
        db_channel = db.get(TelegramChannel, channel["id"])
        db_source = db.get(XSource, source["id"])
        db_rule = db.get(Subscription, rule["id"])
        assert db_channel is not None and db_source is not None and db_rule is not None
        db_channel.bot_can_post = True
        db_channel.status = ChannelStatus.active
        db_source.x_user_id = "44196397"
        db_source.status = XSourceStatus.active
        db_source.stream_rule_id = "rule-1"
        db_rule.status = SubscriptionStatus.active
        db.commit()
    return workspace_id, channel, source, rule


def envelope(source_id: str, *, post_id: str = "200", referenced_type: str | None = None) -> XPostEnvelope:
    data: dict[str, object] = {
        "id": post_id,
        "author_id": "44196397",
        "conversation_id": post_id,
        "text": f"post {post_id}",
        "created_at": "2026-08-26T10:00:00.000Z",
        "attachments": {"media_keys": ["3_photo_a", "3_photo_b"]},
    }
    if referenced_type:
        data["referenced_tweets"] = [{"type": referenced_type, "id": "100"}]
    return XPostEnvelope(
        data=data,
        includes={
            "media": [
                {"media_key": "3_photo_a", "type": "photo", "url": "https://pbs.twimg.com/a.jpg", "width": 1200, "height": 800},
                {"media_key": "3_photo_b", "type": "photo", "url": "https://pbs.twimg.com/b.jpg", "alt_text": "second"},
            ]
        },
        matching_rules=({"id": "rule-1", "tag": stream_rule_tag(source_id)},),
    )


def test_stream_post_is_normalized_deduplicated_and_enqueued(client, app, settings) -> None:
    _, channel, source, _ = activate_pipeline(client, app, settings, telegram_id=41001)
    queue = FakeQueue()
    service = CollectorService(app.state.database.session_factory, FakePostApi(), queue=queue)

    assert service.process_envelope(envelope(source["id"])) is True
    assert service.process_envelope(envelope(source["id"])) is False

    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(XPost)) == 1
        assert db.scalar(select(func.count()).select_from(XPostMedia)) == 2
        assert db.scalar(select(func.count()).select_from(DeliveryTask)) == 1
        post = db.scalar(select(XPost))
        task = db.scalar(select(DeliveryTask))
        db_source = db.get(XSource, source["id"])
        assert post is not None and post.is_reply is False and post.is_quote is False and post.is_repost is False
        assert task is not None and task.channel_id == channel["id"]
        assert task.status == DeliveryTaskStatus.queued
        assert task.redis_message_id == "1000-1"
        assert task.enqueued_at is not None
        assert db_source is not None and db_source.last_seen_post_id == "200"
    assert len(queue.task_ids) == 1


def test_video_media_uses_highest_bitrate_mp4_variant(client, app, settings) -> None:
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=41501, username="youtube")
    video = envelope(source["id"], post_id="250")
    video.data["attachments"] = {"media_keys": ["7_video"]}
    video.includes["media"] = [{
        "media_key": "7_video",
        "type": "video",
        "preview_image_url": "https://pbs.twimg.com/video-preview.jpg",
        "variants": [
            {"content_type": "application/x-mpegURL", "url": "https://video.twimg.com/playlist.m3u8"},
            {"content_type": "video/mp4", "bit_rate": 256000, "url": "https://video.twimg.com/low.mp4"},
            {"content_type": "video/mp4", "bit_rate": 2176000, "url": "https://video.twimg.com/high.mp4"},
        ],
    }]

    assert CollectorService(app.state.database.session_factory, FakePostApi()).process_envelope(video) is True

    with app.state.database.session_factory() as db:
        media = db.scalar(select(XPostMedia))
        assert media is not None
        assert media.media_type == "video"
        assert media.url == "https://video.twimg.com/high.mp4"
        assert media.preview_image_url == "https://pbs.twimg.com/video-preview.jpg"


def test_animation_accepts_gif_variant_and_prefers_mp4(client, app, settings):
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=41502)
    post = envelope(source["id"])
    gif = {"url": "https://pbs.twimg.com/demo.gif", "content_type": "image/gif"}
    playlist = {"url": "https://video.twimg.com/live.m3u8", "content_type": "image/gif"}
    mp4 = {"url": "https://video.twimg.com/demo.mp4", "content_type": "video/mp4"}
    for media, variants in zip(post.includes["media"], ([gif, playlist], [gif, mp4]), strict=True):
        media.pop("url")
        media.update(type="animated_gif", variants=variants)
    assert CollectorService(app.state.database.session_factory, FakePostApi()).process_envelope(post)
    with app.state.database.session_factory() as db:
        items = db.scalars(select(XPostMedia).order_by(XPostMedia.position)).all()
        assert [(m.media_type, m.url) for m in items] == [("animated_gif", gif["url"]), ("animated_gif", mp4["url"])]


def test_queue_failure_keeps_task_recoverable_and_duplicate_retries_enqueue(client, app, settings) -> None:
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=42001, username="xdevelopers")
    failing_queue = FakeQueue(failing=True)
    first_service = CollectorService(app.state.database.session_factory, FakePostApi(), queue=failing_queue)

    assert first_service.process_envelope(envelope(source["id"], post_id="300")) is True
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        assert task is not None and task.enqueued_at is None and task.redis_message_id is None

    healthy_queue = FakeQueue()
    second_service = CollectorService(app.state.database.session_factory, FakePostApi(), queue=healthy_queue)
    assert second_service.process_envelope(envelope(source["id"], post_id="300")) is False

    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        assert task is not None and task.enqueued_at is not None and task.redis_message_id == "1000-1"
    assert len(healthy_queue.task_ids) == 1


def test_reply_is_stored_but_not_fanned_out_when_rule_excludes_replies(client, app, settings) -> None:
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=43001, username="telegram")
    service = CollectorService(app.state.database.session_factory, FakePostApi(), queue=FakeQueue())

    assert service.process_envelope(envelope(source["id"], post_id="400", referenced_type="replied_to")) is True

    with app.state.database.session_factory() as db:
        post = db.scalar(select(XPost))
        assert post is not None and post.is_reply is True
        assert db.scalar(select(func.count()).select_from(DeliveryTask)) == 0


def test_event_with_wrong_author_is_ignored(client, app, settings) -> None:
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=44001, username="cloudflare")
    invalid = envelope(source["id"], post_id="500")
    invalid.data["author_id"] = "not-the-source"

    assert CollectorService(app.state.database.session_factory, FakePostApi()).process_envelope(invalid) is False
    with app.state.database.session_factory() as db:
        assert db.scalar(select(func.count()).select_from(XPost)) == 0


def test_compensation_fetches_since_last_seen_and_processes_in_order(client, app, settings) -> None:
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=45001, username="mozilla")
    with app.state.database.session_factory() as db:
        db_source = db.get(XSource, source["id"])
        assert db_source is not None
        db_source.last_seen_post_id = "600"
        db.commit()
    api = FakePostApi()
    api.posts = [envelope(source["id"], post_id="602"), envelope(source["id"], post_id="601")]
    service = CollectorService(app.state.database.session_factory, api, compensation_max_pages=2)

    assert service.compensate() == 2

    assert api.fetch_calls == [("44196397", "600", 2)]
    with app.state.database.session_factory() as db:
        ids = list(db.scalars(select(XPost.x_post_id).order_by(XPost.x_post_id)))
        db_source = db.get(XSource, source["id"])
        assert ids == ["601", "602"]
        assert db_source is not None and db_source.last_seen_post_id == "602"

def test_delivery_history_preserves_subscription_and_blocks_channel_delete(client, app, settings) -> None:
    workspace_id, channel, source, rule = activate_pipeline(
        client, app, settings, telegram_id=46001, username="github"
    )
    service = CollectorService(app.state.database.session_factory, FakePostApi())
    assert service.process_envelope(envelope(source["id"], post_id="700")) is True

    assert client.delete(f"/api/v1/workspaces/{workspace_id}/subscriptions/{rule['id']}").status_code == 204
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask))
        assert task is not None and task.subscription_id is None

    response = client.delete(f"/api/v1/workspaces/{workspace_id}/channels/{channel['id']}")
    assert response.status_code == 409
    assert response.json()["detail"] == "频道已有投递记录，暂不能删除"


def test_database_enforces_post_channel_delivery_idempotency(client, app, settings) -> None:
    workspace_id, channel, source, rule = activate_pipeline(
        client, app, settings, telegram_id=47001, username="gitlab"
    )
    service = CollectorService(app.state.database.session_factory, FakePostApi())
    assert service.process_envelope(envelope(source["id"], post_id="800")) is True

    with app.state.database.session_factory() as db:
        post = db.scalar(select(XPost))
        assert post is not None
        db.add(
            DeliveryTask(
                workspace_id=workspace_id,
                subscription_id=rule["id"],
                channel_id=channel["id"],
                post_id=post.id,
            )
        )
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
        else:
            raise AssertionError("同一 X Post 和 Telegram Channel 不应产生重复投递任务")


def test_media_short_url_metadata_preserves_original_text_and_external_links(client, app, settings):
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=41901)
    event = envelope(source['id'])
    original = '😀 图片 https://t.co/media 普通 https://t.co/web 引用 https://t.co/quote'
    event.data['text'] = original
    event.data['entities'] = {'urls': [
        {'url': 'https://t.co/media', 'expanded_url': 'https://x.com/openai/status/200/photo/1'},
        {'url': 'https://t.co/web', 'expanded_url': 'https://example.com/article'},
        {'url': 'https://t.co/quote', 'expanded_url': 'https://twitter.com/other/status/199/photo/1'},
    ]}
    service = CollectorService(app.state.database.session_factory, FakePostApi(), queue=FakeQueue())
    assert service.process_envelope(event)
    with app.state.database.session_factory() as db:
        post = db.scalar(select(XPost))
        assert post.text == original
        assert post.media_short_urls == ['https://t.co/media']


def test_note_tweet_uses_matching_entities_and_never_short_text_offsets(client, app, settings):
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=41902)
    event = envelope(source['id'])
    event.data['text'] = 'short https://t.co/short'
    event.data['entities'] = {'urls': [{'url': 'https://t.co/short', 'expanded_url': 'https://x.com/openai/status/200/photo/1'}]}
    long_text = '😀长文' * 100 + ' https://t.co/note https://t.co/short'
    event.data['note_tweet'] = {'text': long_text, 'entities': {'urls': [
        {'start': 0, 'end': 1, 'url': 'https://t.co/note', 'expanded_url': 'https://twitter.com/openai/status/200/photo/2'},
    ]}}
    service = CollectorService(app.state.database.session_factory, FakePostApi(), queue=FakeQueue())
    assert service.process_envelope(event)
    with app.state.database.session_factory() as db:
        post = db.scalar(select(XPost))
        assert post.text == long_text
        assert post.media_short_urls == ['https://t.co/note']


def test_media_url_confirmation_requires_attached_media_and_exact_trusted_urls():
    from apps.collector.posts import confirmed_media_short_urls
    event = envelope('source')
    text = 'https://t.co/a https://t.co/b https://t.co/c https://t.co/d https://t.co/e'
    entities = {'urls': [
        {'url': 'https://t.co/a', 'expanded_url': 'https://x.com.evil.test/u/status/200/photo/1'},
        {'url': 'https://t.co/b', 'expanded_url': 'https://x.com/u/status/200'},
        {'url': 'https://t.co/c', 'expanded_url': 'https://x.com/u/status/199/video/1'},
        {'url': 'https://t.co/d', 'media_key': '3_photo_a'},
        {'url': 'https://t.co/e', 'media_key': 'unattached'},
        {'url': 'https://t.co/missing', 'media_key': '3_photo_a'},
        {'url': 'https://t.co/d?param=1', 'media_key': '3_photo_a'},
    ]}
    assert confirmed_media_short_urls(event, text, entities) == ['https://t.co/d']
    assert confirmed_media_short_urls(XPostEnvelope(event.data, {}), text, entities) == []
    assert confirmed_media_short_urls(XPostEnvelope({**event.data, 'attachments': {}}, event.includes), text, entities) == []
    assert confirmed_media_short_urls(event, text, None) == []
    assert confirmed_media_short_urls(event, 'https://t.co/different', {'urls': [{'url': 'https://t.co/d', 'media_key': '3_photo_a'}]}) == []


def test_new_posts_without_media_entities_store_known_empty_list(client, app, settings):
    _, _, source, _ = activate_pipeline(client, app, settings, telegram_id=41903)
    event = envelope(source['id'])
    event.data['note_tweet'] = {'text': 'long https://t.co/media'}
    event.data['entities'] = {'urls': [{'url': 'https://t.co/media', 'media_key': '3_photo_a'}]}
    service = CollectorService(app.state.database.session_factory, FakePostApi(), queue=FakeQueue())
    assert service.process_envelope(event)
    with app.state.database.session_factory() as db:
        assert db.scalar(select(XPost)).media_short_urls == []

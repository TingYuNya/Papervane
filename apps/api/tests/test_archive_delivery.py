"""Synthetic pages and receipts only. No accounts, browser or network."""
import json
from io import BytesIO
from unittest.mock import Mock

import pytest

from apps.archive.delivery import encode, send
from apps.bot.telegram_api import TelegramApiError, TelegramPreflightTimeout, TelegramUpload
from apps.worker import post_capture
from apps.worker.media import MediaPreparationError
from apps.worker.sender import SendResult
from apps.x_api import XPostEnvelope


def post(includes=None, **fields):
    data = {"id": "500", "author_id": "31", "created_at": "2025-12-31T20:11:00Z", "text": "公开帖"}
    return XPostEnvelope({**data, **fields}, includes or {})


def snapshot(**fields):
    return json.loads(json.dumps(encode(post(**fields), "Example")))


def upload():
    return TelegramUpload(BytesIO(b"synthetic"), "item.png", "image/png", 9)


def receipt(number):
    return {"message_id": number, "chat": {"id": -100001}}


def album(count=2, text=""):
    media = [{"media_key": str(i), "type": "photo", "url": f"https://pbs.twimg.com/media/{i}.jpg"}
             for i in range(count)]
    return snapshot(includes={"media": media}, attachments={"media_keys": [m["media_key"] for m in media]}, text=text)


@pytest.fixture
def target():
    events = []
    api = Mock()
    api.call.return_value = receipt(51)
    cache = Mock(download_timeout_seconds=10)
    cache.prepare.side_effect = lambda *args, **kwargs: upload()

    def deliver(data):
        return send(data, -100001, "ExampleBot", api, cache,
                    lambda: events.append("before"), lambda mid: events.append(mid))

    return deliver, api, cache, events


def test_roundtrip_repost_article_poll_and_public_links(target):
    deliver, api, _, events = target
    source = {"id": "9", "username": "writer", "text": "节选", "note_tweet": {"text": "完整正文"},
              "article": {"plain_text": "文章正文"}, "attachments": {"poll_ids": ["12"]}}
    includes = {"tweets": [source, {"id": "10", "text": "无关内容"}],
                "polls": [{"id": "12", "options": [{"label": "蓝色", "votes": 0}]}]}
    data = snapshot(includes=includes, referenced_tweets=[{"type": "retweeted", "id": "9"}])
    assert "无关内容" not in str(data) and "author_id" not in data and "includes" not in data
    assert deliver(data) == SendResult(51)
    assert events == ["before", 51]
    assert api.call.call_args.args == ("sendMessage",)
    params = api.call.call_args.kwargs
    assert params["chat_id"] == -100001
    for part in ("转帖 @writer", "完整正文", "文章正文", "蓝色 · 0 票", "2026-01-01 04:11 北京时间"):
        assert part in params["text"]
    assert [e["url"] for e in params["entities"] if "url" in e] == [
        "https://x.com/Example/status/500", "https://t.me/ExampleBot",
    ]


@pytest.mark.parametrize("kind,label", [("quoted", "引用"), ("replied_to", "回复")])
def test_reference_redacts_hidden_parent(kind, label):
    data = snapshot(referenced_posts=[{"type": kind, "id": "77"}],
                    includes={"posts": [{"id": "77", "protected": True, "text": "隐藏内容"}]})
    assert label in data["text"] and "公开帖" in data["text"] and "隐藏内容" not in str(data)


@pytest.mark.parametrize("fields", [
    {"id": "abc"}, {"author_id": None}, {"created_at": "invalid"}, {"text": " "},
    {"protected": True}, {"possibly_sensitive": True}, {"withheld": True, "unsupported_media": True},
    {"includes": {"users": [{"id": "31", "protected": True}]}},
    {"referenced_posts": [{"type": "retweeted", "id": "7"}], "includes": {"posts": [{"id": "7", "deleted": True}]}},
    {"attachments": {"media_keys": ["a"]}, "includes": {"media": [{"media_key": "a", "protected": True}]}},
    {"repost_uses_original_id": True},
])
def test_bad_or_restricted_post_is_never_saved(fields):
    with pytest.raises(ValueError):
        snapshot(**fields)


def test_snapshot_validation_precedes_download_or_send(target):
    deliver, api, cache, events = target
    with pytest.raises(ValueError):
        encode(post(), "@Example")
    for changes in ({"restricted": True}, {"id": "7/../"}, {"username": "a/b"}, {"capture_required": 1}):
        with pytest.raises(ValueError):
            deliver({**snapshot(), **changes})
    data = album()
    data["media"][0]["url"] = "https://example.invalid/file"
    with pytest.raises(ValueError):
        deliver(data)
    assert not cache.prepare.called and not api.call.called and not events


def test_mixed_album_best_video_animation_and_primary_order(target):
    deliver, api, cache, events = target
    media = [
        {"media_key": "a", "type": "photo", "url": "https://pbs.twimg.com/media/1.jpg"},
        {"media_key": "b", "type": "video", "variants": [
            {"url": "https://video.twimg.com/low.mp4", "bit_rate": 10},
            {"url": "https://video.twimg.com/high.mp4", "bit_rate": 20}]},
        {"media_key": "c", "type": "animated_gif", "url": "https://video.twimg.com/a.mp4"},
    ]
    data = snapshot(includes={"media": media}, attachments={"media_keys": ["a", "b", "c"]},
                    text="https://t.co/abc", entities={"urls": [{"url": "https://t.co/abc", "media_key": "a"}]})

    def call(method, **params):
        events.append(method)
        if method == "sendMediaGroup":
            return [receipt(1), receipt(2)]
        return receipt(3)

    api.call.side_effect = call
    assert deliver(data) == SendResult(1)
    assert events == ["before", "sendMediaGroup", 1, "before", "sendAnimation"]
    assert cache.prepare.call_args_list[1].args == ("https://video.twimg.com/high.mp4", "video")
    items = api.call.call_args_list[0].kwargs["media"]
    assert "t.co" not in items[0]["caption"] and "北京时间" in items[0]["caption"]
    assert all(item["media"].file.closed for item in items) and api.call.call_args.kwargs["animation"].file.closed


def test_capture_public_web_only_after_media_preparation_failed(target, monkeypatch):
    deliver, api, cache, events = target
    cache.prepare.side_effect = MediaPreparationError("media_size_invalid", retryable=False)
    capture = Mock(return_value=upload())
    monkeypatch.setattr(post_capture, "capture_post", capture)
    assert deliver(album(1)) == SendResult(51, "post_capture_sent")
    capture.assert_called_once_with("https://x.com/Example/status/500")
    assert events == ["before", 51] and api.call.call_args.args == ("sendPhoto",)
    assert capture.return_value.file.closed


def test_capture_failure_never_submits_or_calls_primary(target):
    deliver, api, _, events = target
    with pytest.raises(post_capture.CaptureUnavailable):
        deliver(snapshot(card_uri="card://5"))
    assert not api.call.called and not events


def test_content_rejected_checks_again_before_capture_upload(target, monkeypatch):
    deliver, api, _, events = target
    api.call.side_effect = [TelegramApiError("sendMessage", 400, "content_rejected"), receipt(12)]
    capture = Mock(return_value=upload())
    monkeypatch.setattr(post_capture, "capture_post", capture)
    data = snapshot(repost_uses_original_id=True, retweeted_from="writer",
                    referenced_tweets=[{"type": "retweeted", "id": "500"}])
    assert deliver(data) == SendResult(12, "post_capture_sent")
    capture.assert_called_once_with("https://x.com/i/web/status/500")
    assert events == ["before", "before", 12]
    assert [request.args[0] for request in api.call.call_args_list] == ["sendMessage", "sendPhoto"]


def test_pause_before_request_releases_media_and_never_posts(target):
    _, api, cache, _ = target
    photo = upload()
    cache.prepare.side_effect = [photo]
    with pytest.raises(PermissionError):
        send(album(1), -100001, "ExampleBot", api, cache, Mock(side_effect=PermissionError), pytest.fail)
    assert not api.call.called and photo.file.closed


@pytest.mark.parametrize("count,method,warning", [
    (1, "sendMessage", "media_size_invalid_fallback"),
    (2, "sendPhoto", "media_partial_fallback"),
])
def test_unavailable_media_preserves_other_content_and_warns(target, count, method, warning):
    deliver, api, cache, events = target
    cache.prepare.side_effect = [MediaPreparationError("media_size_invalid", retryable=False),
                                 *[upload() for _ in range(count - 1)]]
    assert deliver(album(count, "文字")) == SendResult(51, warning)
    assert api.call.call_args.args == (method,) and events == ["before", 51]
    assert "文字" in api.call.call_args.kwargs.get("text", api.call.call_args.kwargs.get("caption"))


def test_timeout_does_not_replay_media(target):
    deliver, api, cache, events = target
    cache.prepare.side_effect = MediaPreparationError("media_timeout", retryable=True)
    with pytest.raises(TelegramPreflightTimeout):
        deliver(album(1))
    assert not api.call.called and not events


def test_second_part_rate_limit_preserves_first_receipt(target):
    deliver, api, _, events = target
    failure = TelegramApiError("sendMessage", 429, "rate_limited", retry_after=17)
    api.call.side_effect = [receipt(51), failure]
    with pytest.raises(TelegramApiError) as error:
        deliver(snapshot(text="长" * 5100))
    assert error.value is failure and events == ["before", 51, "before"]


@pytest.mark.parametrize("response,events_expected", [([], ["before"]), ([receipt(51)], ["before", 51])])
def test_broken_album_receipt_is_not_replayed(target, response, events_expected):
    deliver, api, _, events = target
    api.call.return_value = response
    with pytest.raises(ValueError, match="invalid_(album|send)_response"):
        deliver(album())
    assert api.call.call_count == 1 and events == events_expected

from dataclasses import replace

import pytest

from apps.api.tests.test_message_sender import payload
from apps.api.tests.test_test_deliveries import FakeApi, FakeCache
from apps.bot.telegram_api import TelegramApiError, TelegramPreflightTimeout
from apps.runtime_guard import OperationTimeout
from apps.worker.media import MediaPreparationError
from apps.worker.sender import (
    MessageSender, delivery_text, prepare_media, preview_messages, split_text,
)


def units(text):
    return len(text.encode("utf-16-le")) // 2


@pytest.mark.parametrize("atom", ["👨‍👩‍👦", "👋🏽", "🇨🇳", "a\u0308", "https://example.org/post?q=1&b=2"])
def test_utf16_split_preserves_link_or_cluster_and_every_separator(atom):
    text = "中" * (4000 - units(atom) + 1) + atom + "   \n\n" + "🙃" * 3900 + "\n第二段\n"
    chunks = split_text(text, 4000)
    assert "".join(chunks) == text
    assert all(0 < units(chunk) <= 4000 for chunk in chunks)
    assert any(atom in chunk for chunk in chunks)
    assert "".join(split_text("字" * 3999 + "\n 前后  \n", 4000)) == "字" * 3999 + "\n 前后  \n"


@pytest.mark.parametrize("limit", [0, -1, 1, False])
def test_invalid_split_budget_fails_immediately(limit):
    with pytest.raises(ValueError):
        split_text("😀", limit)


def test_only_standalone_confirmed_tokens_are_removed():
    short = "https://t.co/media"
    kept = f"https://example.org/?url={short} {short}-doc {short}.html {short}%2Fa"
    assert delivery_text(f"{kept}\n图片{short}。", [short]) == f"{kept}\n图片。"


@pytest.mark.parametrize("count", [11, 20, 21, 35])
@pytest.mark.parametrize("author", [None, "作者😀"])
def test_all_attachments_are_planned_and_sent_in_input_order(count, author):
    content = replace(payload("正文", ("photo",) * count), author_label=author)
    preview = preview_messages(content)
    api = FakeApi()
    primary = []
    result = MessageSender(api).send(content, primary.append)
    assert primary == [result.message_id]
    assert len(preview) == len(api.calls) == (count + 9) // 10
    assert sum(item["original_link"] for item in preview) == 1
    assert sum(item["text"].count("正文") for item in preview) == 1
    uploaded = []
    for method, params in api.calls:
        if method == "sendMediaGroup":
            assert 2 <= len(params["media"]) <= 10
            uploaded.extend(entry["media"] for entry in params["media"])
        else:
            assert method == "sendPhoto"
            uploaded.append(params["photo"])
    assert uploaded == [item.upload for item in content.media]


@pytest.mark.parametrize("layout", ["text_first", "auto"])
def test_bad_animation_does_not_hide_later_album_or_repeat_caption(layout):
    kinds = ("photo",) * 10 + ("animation", "video", "photo", "animation")
    content = replace(payload("正文", kinds, layout), author_label="作者")
    preview = preview_messages(content)
    assert [item["kind"] for item in preview] == ["text", "album", "animation", "album", "animation"]
    assert [kind for message in preview for kind in message["media_types"]] == list(kinds)
    assert sum(item["original_link"] for item in preview) == 1
    api = FakeApi([None, None, TelegramApiError("sendAnimation", 400, "invalid media")])
    primary = []
    result = MessageSender(api).send(content, primary.append)
    assert primary == [result.message_id]
    assert result.warning_code == "media_partial_fallback"
    assert [method for method, _ in api.calls] == [
        "sendMessage", "sendMediaGroup", "sendAnimation", "sendMediaGroup", "sendAnimation",
    ]


def test_legacy_caption_and_unsplit_snapshot_use_utf16_limits():
    assert [entry["kind"] for entry in preview_messages(payload("😀" * 495, ("photo",)))] == ["photo"]
    assert [entry["kind"] for entry in preview_messages(payload("😀" * 496, ("photo",)))] == ["text", "photo"]
    messages = preview_messages(replace(payload(kinds=()), text_chunks=("😀" * 4100,)))
    assert [units(entry["text"]) for entry in messages] == [4000, 4000, 210]


@pytest.mark.parametrize("bad", [[], [{"message_id": 9}], [{"message_id": 9}, {"message_id": True}],
                                  [{"message_id": 9}, {"message_id": 9}],
                                  [{"message_id": 9}, {"message_id": 8, "chat": {"id": -9}}]])
def test_invalid_album_response_preserves_first_known_receipt_and_stops(bad):
    class BadApi(FakeApi):
        def call(self, method, **params):
            super().call(method, **params)
            return bad

    api = BadApi()
    primary = []
    with pytest.raises(ValueError):
        MessageSender(api).send(payload(kinds=("photo",) * 11), primary.append)
    assert primary == ([9] if bad else [])
    assert len(api.calls) == 1


@pytest.mark.parametrize("code", [400, 413])
def test_media_only_rejection_text_fallback_once(code):
    api = FakeApi([TelegramApiError("sendPhoto", code, "media")])
    content = replace(payload("", ("photo",)), author_label="作者")
    result = MessageSender(api).send(content, lambda _: None)
    assert result.warning_code == "telegram_media_fallback"
    assert [method for method, _ in api.calls] == ["sendPhoto", "sendMessage"]
    assert api.calls[-1][1]["text"] == "— 作者\n\n在 X 查看原帖"
    assert api.calls[-1][1]["entities"][1]["url"] == content.post_url
    assert 'reply_markup' not in api.calls[-1][1]


@pytest.mark.parametrize("error", [TelegramApiError("sendPhoto", 400, "chat not found"),
                                   TelegramApiError("sendPhoto", 403, "missing permissions"),
                                   TelegramApiError("sendPhoto", 429, "limited"),
                                   TelegramApiError("sendPhoto", None, "unknown"), OperationTimeout()])
def test_no_fallback_on_unknown_or_permission_error(error):
    api = FakeApi([error])
    with pytest.raises(type(error)):
        MessageSender(api).send(payload("", ("photo",)), lambda _: None)
    assert len(api.calls) == 1


def test_preflight_timeout_before_second_part_is_not_an_unsent_delivery():
    primary = []
    api = FakeApi([None, TelegramPreflightTimeout()])
    with pytest.raises(OperationTimeout) as caught:
        MessageSender(api).send(payload("字" * 9000, ()), primary.append)
    assert type(caught.value) is OperationTimeout
    assert primary == [101] and len(api.calls) == 2


@pytest.mark.parametrize("retryable", [False, True])
def test_preparation_keeps_valid_media_around_failure_and_closes_files(retryable, caplog):
    class Cache(FakeCache):
        def prepare(self, url, *args, **kwargs):
            if url.endswith("/1"):
                raise MediaPreparationError("media_size_invalid", retryable=retryable)
            return super().prepare(url, *args, **kwargs)

    content = payload("私密测试正文", ("photo", "video", "animation"))
    with prepare_media(content, Cache(), allow_partial_on_transient=retryable) as prepared:
        assert [item.media_type for item in prepared.media] == ["photo", "animation"]
        assert all(not item.upload.file.closed for item in prepared.media)
        result = MessageSender(FakeApi()).send(prepared, lambda _: None)
        assert result.warning_code == "media_partial_fallback"
    assert all(item.upload.file.closed for item in prepared.media)
    assert "attachment_unavailable" in caplog.text
    assert "私密测试正文" not in caplog.text and "https://" not in caplog.text


def test_timeout_in_caller_is_never_misclassified_as_preparation_failure():
    with pytest.raises(OperationTimeout) as caught:
        with prepare_media(payload(), FakeCache()):
            raise OperationTimeout()
    assert type(caught.value) is OperationTimeout


def test_oversize_dimensions_do_not_cost_a_download_or_drop_other_images():
    content = payload(kinds=("photo",) * 3)
    images = tuple(replace(item, width=w, height=h) for item, (w, h) in zip(
        content.media, [(6000, 4001), (2001, 100), (6000, 4000)], strict=True,
    ))
    calls = []

    class TrackingCache(FakeCache):
        def prepare(self, url, *args, **kwargs):
            calls.append(url)
            return super().prepare(url, *args, **kwargs)

    with prepare_media(replace(content, media=images), TrackingCache()) as prepared:
        assert prepared.warning_code == "media_partial_fallback"
        assert [item.url for item in prepared.media] == calls == [images[2].url]

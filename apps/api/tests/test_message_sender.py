from dataclasses import replace
from datetime import datetime
from io import BytesIO

import pytest

from apps.bot.telegram_api import TelegramApiError, TelegramUpload
from apps.worker.sender import DeliveryMedia, DeliveryPayload, MessageSender, preview_messages, publication_time, split_text
from apps.api.tests.test_delivery_worker import FakeDeliveryApi


def payload(text="正文", kinds=("photo", "video"), layout="auto"):
    return DeliveryPayload(
        chat_id=-1001, text_chunks=split_text(text, 4000), post_url="https://x.com/test/status/123",
        reply_markup={"inline_keyboard": [[{"text": "在 X 查看原帖", "url": "https://x.com/test/status/123"}]]},
        media=tuple(DeliveryMedia(kind, f"https://pbs.twimg.com/{i}", TelegramUpload(BytesIO(b"test"), "test.bin", "application/octet-stream", 4)) for i, kind in enumerate(kinds)),
        template_layout=layout,
    )


@pytest.mark.parametrize("text,kinds,layout,expected", [
    ("正文", (), "auto", ["text"]),
    ("正文", ("photo",), "auto", ["photo"]),
    ("正文", ("video",), "auto", ["video"]),
    ("", ("animation",), "auto", ["animation"]),
    ("正文", ("photo", "video"), "auto", ["album"]),
    ("正文", ("photo", "video"), "text_first", ["text", "album"]),
    ("", ("photo", "video"), "text_first", ["album"]),
    ("文" * 1100, ("photo",), "auto", ["text", "photo"]),
    ("文" * 8100, ("photo", "video"), "auto", ["text", "text", "text", "album"]),
    ("正文", ("photo", "animation"), "auto", ["text", "photo", "animation"]),
    ("", ("animation", "photo"), "auto", ["animation", "photo"]),
])
def test_preview_and_sender_share_message_sequence(text, kinds, layout, expected):
    content = payload(text, kinds, layout)
    api = FakeDeliveryApi()
    primary = []
    preview = preview_messages(content)
    result = MessageSender(api).send(content, primary.append)
    method_kinds = {"sendMessage": "text", "sendPhoto": "photo", "sendVideo": "video", "sendAnimation": "animation", "sendMediaGroup": "album"}
    assert [message["kind"] for message in preview] == expected
    assert [method_kinds[method] for method, _ in api.calls] == expected
    assert sum(message["original_link"] for message in preview) == 1
    assert primary == [result.message_id]
    for item, (_, params) in zip(preview, api.calls, strict=True):
        actual_text = params["media"][0].get("caption", "") if item["kind"] == "album" else params.get("text", params.get("caption", ""))
        assert item["text"] == actual_text
    for item in content.media:
        item.upload.file.close()


def test_sender_refuses_unprepared_media_without_any_request():
    content = replace(payload(), media=(DeliveryMedia("photo", "https://pbs.twimg.com/a"),))
    api = FakeDeliveryApi()
    with pytest.raises(ValueError, match="delivery_media_not_prepared"):
        MessageSender(api).send(content, lambda _: None)
    assert api.calls == []


def test_primary_callback_runs_before_second_request_and_stops_on_record_failure():
    api = FakeDeliveryApi()
    def record(_):
        assert len(api.calls) == 1
        raise RuntimeError("database_unavailable")
    with pytest.raises(RuntimeError, match="database_unavailable"):
        MessageSender(api).send(payload("文" * 8100, ()), record)
    assert len(api.calls) == 1


def test_sender_keeps_known_media_rejection_as_text_fallback():
    api = FakeDeliveryApi()
    api.errors["sendMediaGroup"].append(TelegramApiError("sendMediaGroup", 400, "invalid_media"))
    content = payload(layout="text_first")
    result = MessageSender(api).send(content, lambda _: None)
    assert result.warning_code == "telegram_media_fallback"
    assert [method for method, _ in api.calls] == ["sendMessage", "sendMediaGroup"]
    for item in content.media:
        item.upload.file.close()


def test_delivery_text_removes_only_proven_complete_media_tokens():
    from apps.worker.sender import delivery_text
    original = '正文 https://t.co/media  \n普通 https://t.co/other\nhttps://t.co/media'
    assert delivery_text(original, ['https://t.co/media']) == '正文\n普通 https://t.co/other'
    assert original.endswith('https://t.co/media')
    assert delivery_text('https://t.co/mediaMore', ['https://t.co/media']) == 'https://t.co/mediaMore'
    assert delivery_text('正文  ', []) == '正文  '
    assert delivery_text(original, None) == original


@pytest.mark.parametrize('text,kinds,layout,expected', [
    ('正文😀', ('photo',), 'auto', ['photo']),
    ('', ('video',), 'auto', ['video']),
    ('正文', ('photo', 'video'), 'auto', ['album']),
    ('', ('photo', 'video'), 'auto', ['album']),
    ('正文', ('photo', 'video'), 'text_first', ['text', 'album']),
    ('😀' * 4100, ('photo', 'video'), 'auto', ['text', 'text', 'text', 'album']),
    ('正文', (), 'auto', ['text']),
    ('', (), 'auto', ['text']),
])
def test_attribution_preview_matches_send_and_has_one_author_and_original_link(text, kinds, layout, expected):
    content = replace(payload(text, kinds, layout), author_label='原作者 · X / writer')
    api = FakeDeliveryApi()
    messages = preview_messages(content)
    MessageSender(api).send(content, lambda _: None)
    assert [item['kind'] for item in messages] == expected
    assert sum(item['original_link'] for item in messages) == 1
    assert sum(item['text'].count('— 原作者 · X / writer') for item in messages) == 1
    actual_body = ''.join(item['text'].replace('\n\n在 X 查看原帖', '').replace('\n\n— 原作者 · X / writer', '').replace('— 原作者 · X / writer', '') for item in messages)
    assert actual_body == text
    for item, (_, params) in zip(messages, api.calls, strict=True):
        assert 'parse_mode' not in params
        if item['kind'] == 'text':
            assert params['link_preview_options'] == {'is_disabled': True}
        else:
            assert 'link_preview_options' not in params
        if item['entities']:
            entity = item['entities'][0]
            encoded = item['text'].encode('utf-16-le')
            assert encoded[entity['offset'] * 2:(entity['offset'] + entity['length']) * 2].decode('utf-16-le') == '— 原作者 · X / writer'
        if item['kind'] == 'album':
            assert 'reply_markup' not in params
            assert all('原帖：' not in entry.get('caption', '') for entry in params['media'])
        assert len(item['text'].encode('utf-16-le')) // 2 <= (1000 if item['kind'] in {'photo', 'video', 'album'} else 4000)
    for item in content.media:
        item.upload.file.close()


@pytest.mark.parametrize('text', ['你说无所谓是假的 可不甘心又有什么办法呢', '正文😀 <>&', ''])
@pytest.mark.parametrize('kinds', [('photo', 'photo'), ('photo', 'video'), ('photo',) * 10])
def test_album_keeps_body_author_and_original_link_in_one_caption(text, kinds):
    author = '— 作者😀 · X / writer'
    content = replace(payload(text, kinds), author_label=author[2:])
    api = FakeDeliveryApi()
    primary = []
    messages = preview_messages(content)
    result = MessageSender(api).send(content, primary.append)

    assert [method for method, _ in api.calls] == ['sendMediaGroup']
    assert primary == [result.message_id]
    params = api.calls[0][1]
    album = params['media']
    expected = (f'{text}\n\n' if text else '') + author + '\n\n在 X 查看原帖'
    assert len(album) == len(kinds)
    assert [item['media'] for item in album] == [item.upload for item in content.media]
    assert album[0]['caption'] == expected
    assert all('caption' not in item and 'caption_entities' not in item for item in album[1:])
    assert 'reply_markup' not in params
    assert messages == [{
        'kind': 'album', 'text': expected, 'media_types': list(kinds), 'original_link': True,
        'entities': album[0]['caption_entities'],
    }]
    entities = album[0]['caption_entities']
    assert [item['type'] for item in entities] == ['italic', 'text_link']
    assert entities[1]['url'] == content.post_url
    encoded = expected.encode('utf-16-le')
    for entity, label in zip(entities, [author, '在 X 查看原帖'], strict=True):
        start, length = entity['offset'] * 2, entity['length'] * 2
        assert encoded[start:start + length].decode('utf-16-le') == label
    for item in content.media:
        item.upload.file.close()


@pytest.mark.parametrize('suffix, expected', [('', ['album']), ('文', ['text', 'album'])])
@pytest.mark.parametrize('emoji', [False, True])
def test_album_caption_capacity_includes_author_link_and_utf16(suffix, expected, emoji):
    author = '作者😀' if emoji else '作者'
    tail = f'\n\n— {author}\n\n在 X 查看原帖'
    body_size = 1000 - len(tail.encode('utf-16-le')) // 2
    body = '😀' * (body_size // 2) + '文' * (body_size % 2) if emoji else '文' * body_size
    body += suffix
    content = replace(payload(body, ('photo', 'photo')), author_label=author)
    messages = preview_messages(content)
    assert [item['kind'] for item in messages] == expected
    assert sum(item['original_link'] for item in messages) == 1
    if suffix:
        assert messages[0]['text'] == body + tail
        assert messages[1]['text'] == ''
        assert messages[1]['entities'] == []
    else:
        assert messages[0]['text'] == body + tail
        assert len(messages[0]['text'].encode('utf-16-le')) // 2 == 1000
    for item in content.media:
        item.upload.file.close()


@pytest.mark.parametrize('size, kinds', [(985, ['photo']), (986, ['text', 'photo'])])
def test_caption_capacity_includes_author(size, kinds):
    content = replace(payload('文' * size, ('photo',)), author_label='a')
    assert [item['kind'] for item in preview_messages(content)] == kinds
    for item in content.media:
        item.upload.file.close()


def test_attributed_text_only_fallback_keeps_author_and_link_once():
    content = replace(payload('正文'), author_label='作者')
    api = FakeDeliveryApi()
    MessageSender(api).send_text_only(content, lambda _: None)
    assert [method for method, _ in api.calls] == ['sendMessage']
    assert api.calls[0][1]['text'] == '正文\n\n— 作者\n\n在 X 查看原帖'
    assert api.calls[0][1]['entities'] == [
        {'type': 'italic', 'offset': 4, 'length': 4},
        {'type': 'text_link', 'offset': 10, 'length': 8, 'url': content.post_url},
    ]
    assert 'reply_markup' not in api.calls[0][1]
    assert api.calls[0][1]['link_preview_options'] == {'is_disabled': True}
    for item in content.media:
        item.upload.file.close()


def test_legacy_payload_keeps_confirmed_album_layout():
    content = payload('正文')
    messages = preview_messages(content)
    assert len(messages) == 1
    assert messages[0]['text'] == '正文\n\n在 X 查看原帖'
    assert messages[0]['entities'][0]['url'] == content.post_url
    for item in content.media:
        item.upload.file.close()


@pytest.mark.parametrize('text, expected', [
    ('图片https://t.co/media。', '图片。'),
    ('https://t.co/media更多文字', '更多文字'),
    ('https://t.co/mediaMore', 'https://t.co/mediaMore'),
    ('https://t.co/media/path', 'https://t.co/media/path'),
    ('https://t.co/media?x=1', 'https://t.co/media?x=1'),
    ('https://t.co/media#anchor', 'https://t.co/media#anchor'),
])
def test_confirmed_media_url_boundaries_match_collector(text, expected):
    from apps.worker.sender import delivery_text
    assert delivery_text(text, ['https://t.co/media']) == expected


def test_legacy_text_payload_keeps_preview_behavior():
    content = payload('正文 https://t.co/ordinary', kinds=())
    api = FakeDeliveryApi()
    MessageSender(api).send(content, lambda _: None)
    assert api.calls[0][1]['text'] == '正文 https://t.co/ordinary\n\n在 X 查看原帖'
    assert 'link_preview_options' not in api.calls[0][1]


@pytest.mark.parametrize('kinds,layout,size', [
    ((), 'auto', 2000), (('photo',), 'auto', 15), (('video',), 'auto', 490),
    (('animation',), 'auto', 0), (('photo', 'video'), 'auto', 6),
    (('photo',) * 12, 'text_first', 4001), (('animation', 'photo'), 'auto', 12),
])
def test_link_pair_is_atomic_and_matches_utf16_entities(kinds, layout, size):
    stamp = publication_time(datetime.fromisoformat('2026-12-19T11:30:00-05:00'))
    assert stamp == '发布于 2026-12-20 00:30 北京时间'
    body = '😀' * size
    content = replace(payload(body, kinds, layout), author_label='⭐作者😀', published_label=stamp,
                      bot_username='@sky_demo_bot')
    api = FakeDeliveryApi()
    messages = preview_messages(content)
    MessageSender(api).send(content, lambda _: None)
    [linked] = [item for item in messages if item['original_link']]
    assert linked['text'].endswith(f'— ⭐作者😀\n{stamp}\n\n在 X 查看原帖  ·  @sky_demo_bot')
    assert sum(m['text'].count(stamp) for m in messages) == 1
    assert sum(m['text'].count('😀') for m in messages) == size + 1
    for msg, (method, params) in zip(messages, api.calls, strict=True):
        assert 'reply_markup' not in params
        fields = params['media'][0] if method == 'sendMediaGroup' else params
        assert msg['entities'] == fields.get('entities', fields.get('caption_entities', []))
        assert len(msg['text'].encode('utf-16-le')) // 2 <= (4000 if method == 'sendMessage' else 1000)
    raw = linked['text'].encode('utf-16-le')
    assert [(raw[2*e['offset']:2*(e['offset'] + e['length'])].decode('utf-16-le'), e['url'])
            for e in linked['entities'] if e['type'] == 'text_link'] == [
        ('在 X 查看原帖', content.post_url), ('@sky_demo_bot', 'https://t.me/sky_demo_bot'),
    ]
    for item in content.media:
        item.upload.file.close()


@pytest.mark.parametrize('name', [None, '', '@', 'name/other', 'a' * 33, 'bot\n@other'])
def test_missing_or_invalid_username_keeps_only_the_original_link(name):
    [msg] = preview_messages(replace(payload(kinds=()), bot_username=name))
    assert msg['text'] == '正文\n\n在 X 查看原帖'
    assert len(msg['entities']) == 1

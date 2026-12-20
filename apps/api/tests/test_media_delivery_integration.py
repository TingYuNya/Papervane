from __future__ import annotations

import io
import json
import threading
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import count
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import select

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus, ForwardCooldown
from apps.api.tests.test_delivery_worker import FakeConsumer, prepare_task
from apps.api.tests.test_post_pipeline import FakePostApi, FakeQueue, activate_pipeline, envelope
from apps.bot.telegram_api import TelegramApi
from apps.collector.service import CollectorService
from apps.delivery_queue import DeliveryQueueMessage
from apps.worker.media import MediaCache
from apps.worker.service import DeliveryWorkerService


PHOTO = b'\xff\xd8\xff' + b'synthetic-photo-content'
VIDEO = b'\x00\x00\x00\x18ftypmp42' + b'synthetic-video-content'
# Two 1x1 frames alternating black and white every 100 ms.
GIF = bytes.fromhex(
    '474946383961 0100 0100 800000 000000 ffffff'
    '21ff0b 4e45545343415045322e30 0301000000'
    '21f904000a000000 2c000000000100010000 0202440100'
    '21f904000a000000 2c000000000100010000 02024c0100 3b'
)


@pytest.fixture
def media_transport(monkeypatch):
    events = []
    downloads = []

    class Response(io.BytesIO):
        status = 200

        def __init__(self, path):
            self.content, self.mime = {
                '/clip.mp4': (VIDEO, 'video/mp4'),
                '/photo.jpg': (PHOTO, 'image/jpeg'),
                '/loop.gif': (GIF, 'image/gif'),
                '/tweet_video/loop.mp4': (VIDEO + b'-loop', 'video/mp4'),
                '/end.mp4': (VIDEO + b'-end', 'video/mp4'),
                '/end.jpg': (PHOTO + b'-end', 'image/jpeg'),
            }[urlsplit(path).path]
            super().__init__(self.content)

        def getheader(self, name, default=None):
            return {'Content-Type': self.mime, 'Content-Length': str(len(self.content))}.get(name, default)

    class Connection:
        sock = None

        def __init__(self, host, address, deadline):
            self.host = host

        def request(self, method, path, headers):
            assert method == 'GET'
            self.path = path
            downloads.append((self.host, path))

        def getresponse(self):
            return Response(self.path)

        def close(self):
            events.append(('download_complete', self.path))

    monkeypatch.setattr('apps.worker.media._resolve', lambda host, deadline: ['93.184.216.34'])
    monkeypatch.setattr('apps.worker.media._PinnedConnection', Connection)
    return downloads, events


@pytest.fixture
def telegram_receiver(media_transport, monkeypatch):
    monkeypatch.setenv('no_proxy', '127.0.0.1')
    _, events = media_transport
    requests = []
    message_ids = count(601)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.headers.get('Transfer-Encoding') is None
            body = self.rfile.read(int(self.headers['Content-Length']))
            assert len(body) == int(self.headers['Content-Length'])
            method = self.path.rsplit('/', 1)[-1]
            events.append(('telegram_post', method))
            uploads = {}
            if self.headers['Content-Type'].startswith('multipart/'):
                message = BytesParser(policy=default).parsebytes(
                    f"Content-Type: {self.headers['Content-Type']}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body)
                fields = {}
                for part in message.iter_parts():
                    name = part.get_param('name', header='content-disposition')
                    fields[name] = part.get_payload(decode=True)
                    if part.get_filename() is not None:
                        uploads[name] = (part.get_filename(), part.get_content_type())
            else:
                fields = {key: value[0].encode() for key, value in parse_qs(body.decode()).items()}
            requests.append((method, fields, uploads))
            chat = {'id': int(fields['chat_id'])}
            if method == 'sendMediaGroup':
                result = [{'message_id': next(message_ids), 'chat': chat} for _ in json.loads(fields['media'])]
            else:
                result = {'message_id': next(message_ids), 'chat': chat}
            response = json.dumps({'ok': True, 'result': result}).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    api = TelegramApi('isolated-test-only', timeout_seconds=3)
    api._base_url = f'http://127.0.0.1:{server.server_port}/botisolated-test-only/'
    try:
        yield api, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def elapse_cooldown(app):
    with app.state.database.session_factory.begin() as db:
        slot = db.scalars(select(ForwardCooldown)).one()
        slot.next_allowed_at = datetime.now(timezone.utc) - timedelta(seconds=1)


def set_mixed_media(app, task_id):
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, task_id)
        media = sorted(task.post.media, key=lambda item: item.position)
        media[0].media_type = 'video'
        media[0].url = 'https://video.twimg.com/clip.mp4'
        media[1].media_type = 'photo'
        media[1].url = 'https://pbs.twimg.com/photo.jpg'
        source_id = task.post.x_source_id
        db.commit()
        return source_id


def test_real_cache_worker_multipart_preserves_album_and_reuses_downloads(
    client, app, settings, tmp_path, media_transport, telegram_receiver,
):
    first, _, _ = prepare_task(client, app, settings, telegram_id=91001, username='openai', post_id='99001')
    source_id = set_mixed_media(app, first.task_id)
    collector = CollectorService(app.state.database.session_factory, FakePostApi(), queue=FakeQueue())
    assert collector.process_envelope(envelope(source_id, post_id='99002'))
    with app.state.database.session_factory() as db:
        task = db.scalar(select(DeliveryTask).where(DeliveryTask.id != first.task_id))
        second = DeliveryQueueMessage(message_id=task.redis_message_id, task_id=task.id)
    set_mixed_media(app, second.task_id)
    api, requests = telegram_receiver
    cache = MediaCache(tmp_path / 'media-cache')
    consumer = FakeConsumer()
    worker = DeliveryWorkerService(app.state.database.session_factory, consumer, api, media_cache=cache)

    assert worker.process_message(first) == DeliveryTaskStatus.sent
    elapse_cooldown(app)
    assert worker.process_message(second) == DeliveryTaskStatus.sent

    downloads, events = media_transport
    assert downloads == [('video.twimg.com', '/clip.mp4'), ('pbs.twimg.com', '/photo.jpg')]
    assert [method for method, _, _ in requests] == ['sendMediaGroup', 'sendMediaGroup']
    for (_, fields, _), post_id in zip(requests, ['99001', '99002'], strict=True):
        album = json.loads(fields['media'])
        assert [item['type'] for item in album] == ['video', 'photo']
        assert [fields[item['media'].removeprefix('attach://')] for item in album] == [VIDEO, PHOTO]
        assert album[0]['caption'] == f'post {post_id}\n\n— OpenAI · X / openai\n发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖'
        assert album[0]['caption_entities'] == [
            {'type': 'italic', 'offset': 12, 'length': 21},
            {'type': 'text_link', 'offset': 61, 'length': 8, 'url': f'https://x.com/openai/status/{post_id}'},
        ]
        assert 'caption' not in album[1]
        assert 'caption_entities' not in album[1]
        assert 'reply_markup' not in fields
    assert events[:2] == [('download_complete', '/clip.mp4'), ('download_complete', '/photo.jpg')]
    assert len(list((tmp_path / 'media-cache').glob('*.media'))) == 2
    assert consumer.acked == [first, second]
    with app.state.database.session_factory() as db:
        for message, primary_id in [(first, 601), (second, 603)]:
            task = db.get(DeliveryTask, message.task_id)
            assert task.status == DeliveryTaskStatus.sent
            assert task.telegram_message_id == primary_id


def test_text_first_downloads_entire_album_before_first_telegram_post(
    client, app, settings, tmp_path, media_transport, telegram_receiver,
):
    message, _, _ = prepare_task(client, app, settings, telegram_id=91002, username='openai', post_id='99003')
    set_mixed_media(app, message.task_id)
    with app.state.database.session_factory() as db:
        task = db.get(DeliveryTask, message.task_id)
        task.template_layout = 'text_first'
        task.post.text = '完整正文 中文'
        db.commit()
    api, requests = telegram_receiver
    worker = DeliveryWorkerService(app.state.database.session_factory, FakeConsumer(), api,
                                   media_cache=MediaCache(tmp_path / 'cache'))

    assert worker.process_message(message) == DeliveryTaskStatus.sent

    _, events = media_transport
    assert events == [('download_complete', '/clip.mp4'), ('download_complete', '/photo.jpg'),
                      ('telegram_post', 'sendMessage'), ('telegram_post', 'sendMediaGroup')]
    assert requests[0][1]['text'].decode() == '完整正文 中文\n\n— OpenAI · X / openai\n发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖'
    assert 'reply_markup' not in requests[0][1]
    assert json.loads(requests[0][1]['entities'])[1]['url'] == 'https://x.com/openai/status/99003'
    album = json.loads(requests[1][1]['media'])
    assert [item['type'] for item in album] == ['video', 'photo']
    assert [requests[1][1][item['media'].removeprefix('attach://')] for item in album] == [VIDEO, PHOTO]


@pytest.mark.parametrize(('source', 'content', 'filename', 'mime'), [
    pytest.param({'url': 'https://pbs.twimg.com/loop.gif'}, GIF, 'media.gif', 'image/gif', id='gif'),
    pytest.param({'variants': [{'content_type': 'video/mp4',
                                'url': 'https://video.twimg.com/tweet_video/loop.mp4?tag=1'}]},
                 VIDEO + b'-loop', 'media.mp4', 'video/mp4', id='mp4-animation'),
])
def test_animation_upload_reuses_cached_bytes_between_two_albums(
    client, app, settings, tmp_path, media_transport, telegram_receiver, source, content, filename, mime,
):
    _, _, account, _ = activate_pipeline(client, app, settings, telegram_id=91003)
    queue = FakeQueue()
    collector = CollectorService(app.state.database.session_factory, FakePostApi(), queue=queue)
    animation = {'media_key': '16_loop', 'type': 'animated_gif', **source}
    mixed = [
        {'media_key': '3_a', 'type': 'photo', 'url': 'https://pbs.twimg.com/photo.jpg'},
        {'media_key': '7_a', 'type': 'video', 'url': 'https://video.twimg.com/clip.mp4'},
        animation,
        {'media_key': '7_b', 'type': 'video', 'url': 'https://video.twimg.com/end.mp4'},
        {'media_key': '3_b', 'type': 'photo', 'url': 'https://pbs.twimg.com/end.jpg'},
    ]
    api, requests = telegram_receiver
    consumer = FakeConsumer()
    cache = MediaCache(tmp_path / 'cache')
    worker = DeliveryWorkerService(app.state.database.session_factory, consumer, api, media_cache=cache)
    for post_id, items, primary_id in [('99004', [animation], 601), ('99005', mixed, 602)]:
        if post_id == '99005':
            elapse_cooldown(app)
        post = envelope(account['id'], post_id=post_id)
        post.data['attachments'] = {'media_keys': [item['media_key'] for item in items]}
        # Only media_keys defines the order. The lookup table may arrive in any order.
        post.includes['media'] = list(reversed(items))
        assert collector.process_envelope(post)
        with app.state.database.session_factory() as db:
            task = db.get(DeliveryTask, queue.task_ids[-1])
            message = DeliveryQueueMessage(message_id=task.redis_message_id, task_id=task.id)
        assert worker.process_message(message) == DeliveryTaskStatus.sent
        with app.state.database.session_factory() as db:
            task = db.get(DeliveryTask, message.task_id)
            assert task.last_error_code is None
            assert task.telegram_message_id == primary_id

    assert [message.task_id for message in consumer.acked] == queue.task_ids
    downloads, events = media_transport
    loop_path = '/loop.gif' if mime == 'image/gif' else '/tweet_video/loop.mp4?tag=1'
    paths = [loop_path, '/photo.jpg', '/clip.mp4', '/end.mp4', '/end.jpg']
    assert [path for _, path in downloads] == paths
    assert events[2:6] == [('download_complete', path) for path in paths[1:]]
    assert [method for method, _, _ in requests] == [
        'sendAnimation', 'sendMessage', 'sendMediaGroup', 'sendAnimation', 'sendMediaGroup',
    ]
    for _, fields, uploads in (requests[0], requests[3]):
        assert fields['animation'].startswith(b'attach://')
        name = fields['animation'].decode().removeprefix('attach://')
        assert uploads == {name: (filename, mime)}
        assert fields[name] == content

    for index, field, post_id in [(0, 'caption', '99004'), (1, 'text', '99005')]:
        fields = requests[index][1]
        assert fields[field].decode() == f'post {post_id}\n\n— OpenAI · X / openai\n发布于 2026-08-26 18:00 北京时间\n\n在 X 查看原帖'
        assert 'reply_markup' not in fields
        entities = json.loads(fields['caption_entities' if field == 'caption' else 'entities'])
        assert entities[1]['url'] == f'https://x.com/openai/status/{post_id}'
    for _, fields, _ in requests[2:]:
        assert 'caption' not in fields and 'reply_markup' not in fields
    for index, expected in [
        (2, [('photo', PHOTO), ('video', VIDEO)]),
        (4, [('video', VIDEO + b'-end'), ('photo', PHOTO + b'-end')]),
    ]:
        fields = requests[index][1]
        album = json.loads(fields['media'])
        assert all('caption' not in item for item in album)
        assert [(item['type'], fields[item['media'].removeprefix('attach://')]) for item in album] == expected

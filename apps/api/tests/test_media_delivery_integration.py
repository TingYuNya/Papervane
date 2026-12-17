from __future__ import annotations

import io
import json
import threading
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

import pytest
from sqlalchemy import select

from apps.api.app.db import DeliveryTask, DeliveryTaskStatus
from apps.api.tests.test_delivery_worker import FakeConsumer, prepare_task
from apps.api.tests.test_post_pipeline import FakePostApi, FakeQueue, envelope
from apps.bot.telegram_api import TelegramApi
from apps.collector.service import CollectorService
from apps.delivery_queue import DeliveryQueueMessage
from apps.worker.media import MediaCache
from apps.worker.service import DeliveryWorkerService


PHOTO = b'\xff\xd8\xff' + b'synthetic-photo-content'
VIDEO = b'\x00\x00\x00\x18ftypmp42' + b'synthetic-video-content'


@pytest.fixture
def media_transport(monkeypatch):
    events = []
    downloads = []

    class Response(io.BytesIO):
        status = 200

        def __init__(self, path):
            self.content = VIDEO if path.endswith('.mp4') else PHOTO
            self.mime = 'video/mp4' if path.endswith('.mp4') else 'image/jpeg'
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
def telegram_receiver(media_transport):
    _, events = media_transport
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.headers.get('Transfer-Encoding') is None
            body = self.rfile.read(int(self.headers['Content-Length']))
            assert len(body) == int(self.headers['Content-Length'])
            method = self.path.rsplit('/', 1)[-1]
            events.append(('telegram_post', method))
            if self.headers['Content-Type'].startswith('multipart/'):
                message = BytesParser(policy=default).parsebytes(
                    f"Content-Type: {self.headers['Content-Type']}\r\nMIME-Version: 1.0\r\n\r\n".encode() + body)
                fields = {part.get_param('name', header='content-disposition'): part.get_payload(decode=True)
                          for part in message.iter_parts()}
            else:
                fields = {key: value[0].encode() for key, value in parse_qs(body.decode()).items()}
            requests.append((method, fields))
            result = [{'message_id': 601}, {'message_id': 602}] if method == 'sendMediaGroup' else {'message_id': 603}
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
    assert worker.process_message(second) == DeliveryTaskStatus.sent

    downloads, events = media_transport
    assert downloads == [('video.twimg.com', '/clip.mp4'), ('pbs.twimg.com', '/photo.jpg')]
    assert [method for method, _ in requests] == ['sendMediaGroup', 'sendMediaGroup']
    for (_, fields), post_id in zip(requests, ['99001', '99002'], strict=True):
        album = json.loads(fields['media'])
        assert [item['type'] for item in album] == ['video', 'photo']
        assert [fields[item['media'].removeprefix('attach://')] for item in album] == [VIDEO, PHOTO]
        assert album[0]['caption'] == f'post {post_id}\n\n— OpenAI · X / openai\n\n在 X 查看原帖'
        assert album[0]['caption_entities'] == [
            {'type': 'italic', 'offset': 12, 'length': 21},
            {'type': 'text_link', 'offset': 35, 'length': 8, 'url': f'https://x.com/openai/status/{post_id}'},
        ]
        assert 'caption' not in album[1]
        assert 'caption_entities' not in album[1]
        assert 'reply_markup' not in fields
    assert events[:2] == [('download_complete', '/clip.mp4'), ('download_complete', '/photo.jpg')]
    assert len(list((tmp_path / 'media-cache').glob('*.media'))) == 2
    assert consumer.acked == [first, second]
    with app.state.database.session_factory() as db:
        for message in [first, second]:
            task = db.get(DeliveryTask, message.task_id)
            assert task.status == DeliveryTaskStatus.sent
            assert task.telegram_message_id == 601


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
    assert requests[0][1]['text'].decode() == '完整正文 中文\n\n— OpenAI · X / openai'
    keyboard = json.loads(requests[0][1]['reply_markup'])
    assert keyboard['inline_keyboard'][0][0]['url'] == 'https://x.com/openai/status/99003'
    album = json.loads(requests[1][1]['media'])
    assert [item['type'] for item in album] == ['video', 'photo']
    assert [requests[1][1][item['media'].removeprefix('attach://')] for item in album] == [VIDEO, PHOTO]

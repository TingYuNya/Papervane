import io
import os
from pathlib import Path
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import apps.worker.media as media
from apps.worker.media import MediaCache, MediaPreparationError

PNG = b'\x89PNG\r\n\x1a\n' + b'isolated-fixture' * 4
URL = 'https://pbs.twimg.com/media/test.png'


class Response:
    def __init__(self, body=PNG, status=200, headers=None):
        self.status = status
        self.body = io.BytesIO(body)
        self.headers = {'Content-Type': 'image/png', 'Content-Length': str(len(body))}
        self.headers.update(headers or {})
    def getheader(self, key, default=None):
        return self.headers.get(key, default)
    def read1(self, count):
        return self.body.read(count)
    def close(self):
        self.body.close()


@pytest.fixture
def transport(monkeypatch):
    state = {'responses': [], 'calls': [], 'addresses': ['93.184.216.34']}
    monkeypatch.setattr(media, '_resolve', lambda host, deadline: state['addresses'])
    class Connection:
        sock = None
        def __init__(self, host, address, deadline):
            state['calls'].append((host, address, deadline))
        def request(self, *args, **kwargs):
            pass
        def getresponse(self):
            item = state['responses'].pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        def close(self):
            pass
    monkeypatch.setattr(media, '_PinnedConnection', Connection)
    return state


def test_same_url_different_grants_and_public_cache_are_isolated(tmp_path, transport):
    transport["responses"] = [Response() for _ in range(3)]
    cache = MediaCache(tmp_path)
    for scope in ("first", "second", None, "first"):
        cache.prepare(URL, "photo", scope=scope).file.close()
    assert len(transport["calls"]) == 3
    assert len(list(tmp_path.glob("*.media"))) == 3


def test_cache_reuses_validated_file_and_preserves_expiry(tmp_path, transport):
    transport['responses'] = [Response()]
    cache = MediaCache(tmp_path)
    first = cache.prepare(URL, 'photo')
    path = next(tmp_path.glob('*.media'))
    created = path.stat().st_mtime_ns
    second = cache.prepare(URL, 'photo')
    assert first.file.read() == second.file.read() == PNG
    assert second.content_type == 'image/png'
    assert second.size == len(PNG)
    assert len(transport['calls']) == 1
    assert path.stat().st_mtime_ns == created
    first.file.close()
    second.file.close()


@pytest.mark.parametrize('url', ['http://pbs.twimg.com/a', 'https://evil.example/a',
    'https://pbs.twimg.com.evil.example/a', 'https://u:p@pbs.twimg.com/a',
    'https://pbs.twimg.com:444/a', 'https://127.0.0.1/a', 'https://pbs.twimg.com/a\n'])
def test_rejects_url_before_network(tmp_path, transport, url):
    with pytest.raises(MediaPreparationError, match='media_url_invalid'):
        MediaCache(tmp_path).prepare(url, 'photo')
    assert not transport['calls']


@pytest.mark.parametrize('address', ['127.0.0.1', '10.1.2.3', '169.254.169.254', '::1', 'fc00::1'])
def test_resolver_rejects_any_nonpublic_answer(monkeypatch, address):
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *args, **kwargs: [
        (2, 1, 6, '', ('93.184.216.34', 443)), (2, 1, 6, '', (address, 443))])
    with pytest.raises(MediaPreparationError, match='media_address_invalid'):
        media._resolve('pbs.twimg.com', time.monotonic() + 1)


def test_dns_deadline(monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(socket, 'getaddrinfo', lambda *args, **kwargs: release.wait(1))
    try:
        with pytest.raises(MediaPreparationError, match='media_timeout'):
            media._resolve('pbs.twimg.com', time.monotonic() + 0.02)
    finally:
        release.set()


def test_redirect_revalidates_destination(tmp_path, transport):
    transport['responses'] = [Response(status=302, headers={'Location': 'https://localhost/a'})]
    with pytest.raises(MediaPreparationError, match='media_url_invalid'):
        MediaCache(tmp_path).prepare(URL, 'photo')
    assert len(transport['calls']) == 1
    assert not list(tmp_path.glob('*.tmp'))


def test_valid_redirect_and_redirect_limit(tmp_path, transport):
    transport['responses'] = [Response(status=302, headers={'Location': '/other.png'}), Response()]
    MediaCache(tmp_path).prepare(URL, 'photo').file.close()
    assert len(transport['calls']) == 2
    transport['responses'] = [Response(status=302, headers={'Location': '/loop'}) for _ in range(4)]
    with pytest.raises(MediaPreparationError, match='media_redirect_invalid'):
        MediaCache(tmp_path).prepare(URL + 'loop', 'photo')


@pytest.mark.parametrize('response,code,retryable', [
    (Response(status=404), 'media_http_error', False),
    (Response(status=429), 'media_http_error', True),
    (Response(status=503), 'media_http_error', True),
    (Response(body=b''), 'media_size_invalid', False),
    (Response(headers={'Content-Length': '10000001'}), 'media_size_invalid', False),
    (Response(headers={'Content-Length': 'bad'}), 'media_length_invalid', False),
    (Response(headers={'Content-Length': '1000'}), 'media_length_invalid', True),
    (Response(headers={'Content-Type': 'image/jpeg'}), 'media_type_invalid', False),
    (Response(body=b'HTML error'), 'media_type_invalid', False),
    (Response(headers={'Content-Encoding': 'gzip'}), 'media_encoding_invalid', False),
    (OSError('secret-url'), 'media_network_error', True),
])
def test_response_validation(tmp_path, transport, response, code, retryable):
    transport['responses'] = [response]
    with pytest.raises(MediaPreparationError) as caught:
        MediaCache(tmp_path).prepare(URL, 'photo')
    assert caught.value.code == code
    assert caught.value.retryable is retryable
    assert 'secret' not in str(caught.value)
    assert not list(tmp_path.glob('*.media'))
    assert not list(tmp_path.glob('*.tmp'))


def test_actual_size_bounded_even_without_length(tmp_path, transport):
    transport['responses'] = [Response(headers={'Content-Length': None})]
    with pytest.raises(MediaPreparationError, match='media_size_invalid'):
        MediaCache(tmp_path, max_bytes=20).prepare(URL, 'photo')


def test_expired_and_corrupt_cache_redownload(tmp_path, transport):
    transport['responses'] = [Response(), Response(), Response()]
    cache = MediaCache(tmp_path, ttl_seconds=10)
    cache.prepare(URL, 'photo').file.close()
    path = next(tmp_path.glob('*.media'))
    os.utime(path, (time.time() - 11, time.time() - 11))
    cache.prepare(URL, 'photo').file.close()
    path.write_bytes(b'corrupted')
    cache.prepare(URL, 'photo').file.close()
    assert len(transport['calls']) == 3


def test_lru_eviction_open_handle_and_own_files_only(tmp_path, transport):
    transport['responses'] = [Response(), Response(), Response()]
    cache = MediaCache(tmp_path, max_bytes=len(PNG) * 2)
    unrelated = tmp_path / 'unrelated.tmp'
    unrelated.write_text('preserve')
    stale = tmp_path / ('rd-' + 'a' * 32 + '.tmp')
    stale.write_text('crash')
    opened = cache.prepare(URL, 'photo')
    cache.prepare(URL + '2', 'photo').file.close()
    cache.prepare(URL + '3', 'photo').file.close()
    assert len(list(tmp_path.glob('*.media'))) == 2
    assert opened.file.read() == PNG
    opened.file.close()
    assert unrelated.read_text() == 'preserve'
    assert not stale.exists()


def test_same_url_concurrent_prepares_download_once(tmp_path, transport):
    transport['responses'] = [Response()]
    def prepare(_):
        upload = MediaCache(tmp_path).prepare(URL, 'photo')
        with upload.file:
            return upload.file.read()
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(prepare, range(4))) == [PNG] * 4
    assert len(transport['calls']) == 1


def test_cached_hit_while_slow_download_is_in_progress(tmp_path, transport):
    waiting, release = threading.Event(), threading.Event()

    class Slow(Response):
        def read1(self, count):
            waiting.set()
            assert release.wait(3)
            return super().read1(count)

    transport['responses'] = [Response(), Slow()]
    cache = MediaCache(tmp_path)
    cache.prepare(URL, 'photo').file.close()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(cache.prepare, URL + 'slow', 'photo')
        try:
            assert waiting.wait(2)
            with cache.prepare(URL, 'photo', deadline=time.monotonic() + 1).file as handle:
                assert handle.read() == PNG
            assert len(list(tmp_path.glob('*.tmp'))) == 1
        finally:
            release.set()
        with future.result(timeout=2).file as handle:
            assert handle.read() == PNG
    assert not list(tmp_path.glob('*.tmp'))


@pytest.mark.parametrize("mode", ["symlink", "hardlink", "fifo"])
def test_cache_rejects_non_regular_or_linked_files_without_reading_targets(tmp_path, transport, mode):
    import hashlib
    key = hashlib.sha256(('v2\0public\0photo\0' + URL).encode()).hexdigest()
    target = tmp_path / 'private'
    target.write_bytes(PNG)
    path = tmp_path / f'rd-{key}.media'
    if mode == 'symlink':
        path.symlink_to(target)
    elif mode == 'hardlink':
        path.hardlink_to(target)
    else:
        os.mkfifo(path)
    with pytest.raises(MediaPreparationError, match='media_cache_error'):
        MediaCache(tmp_path).prepare(URL, 'photo')
    assert target.read_bytes() == PNG
    assert not transport['calls']


@pytest.mark.parametrize("address", ["224.0.0.1", "ff02::1"])
def test_multicast_is_not_public_media(monkeypatch, address):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [(2, 1, 6, "", (address, 443))])
    with pytest.raises(MediaPreparationError, match="media_address_invalid"):
        media._resolve("pbs.twimg.com", time.monotonic() + 2)


def test_absolute_deadline_and_slow_body(tmp_path, transport):
    with pytest.raises(MediaPreparationError, match='media_timeout'):
        MediaCache(tmp_path).prepare(URL, 'photo', deadline=time.monotonic() - 1)
    class SlowResponse(Response):
        def read1(self, count):
            time.sleep(0.03)
            return super().read1(count)
    transport['responses'] = [SlowResponse()]
    with pytest.raises(MediaPreparationError, match='media_timeout'):
        MediaCache(tmp_path).prepare(URL, 'photo', deadline=time.monotonic() + 0.02)


def test_cache_oserror_safe(tmp_path, transport, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError('private-directory')
    monkeypatch.setattr(Path, 'mkdir', fail)
    with pytest.raises(MediaPreparationError) as caught:
        MediaCache(tmp_path).prepare(URL, 'photo')
    assert str(caught.value) == 'media_cache_error'
    assert caught.value.retryable


@pytest.mark.parametrize('kind,body,mime', [
    ('photo', b'\xff\xd8\xff' + b'jpeg', 'image/jpeg'),
    ('video', b'\x00\x00\x00\x18ftypisom\x00\x00\x00\x00isommp42', 'video/mp4'),
    ('animation', b'GIF89a' + b'gif', 'image/gif')])
def test_supported_signature_and_type(tmp_path, transport, kind, body, mime):
    transport['responses'] = [Response(body=body, headers={'Content-Type': mime})]
    upload = MediaCache(tmp_path).prepare(URL, kind)
    with upload.file:
        assert upload.file.read() == body
        assert upload.content_type == mime


def test_lock_wait_respects_deadline(tmp_path):
    import fcntl
    with (tmp_path / 'rd-cache.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with pytest.raises(MediaPreparationError, match='media_timeout'):
            MediaCache(tmp_path, download_timeout_seconds=0.02).prepare(URL, 'photo')


def test_connection_pins_ip_and_preserves_tls_hostname(monkeypatch):
    events = []
    class Sock:
        def settimeout(self, timeout):
            assert 0 < timeout <= 1
        def connect(self, target):
            events.append(target)
        def close(self):
            pass
    class Context:
        def wrap_socket(self, sock, *, server_hostname):
            events.append(server_hostname)
            return sock
    monkeypatch.setattr(socket, 'socket', lambda *args: Sock())
    connection = media._PinnedConnection('pbs.twimg.com', '93.184.216.34', time.monotonic() + 1)
    connection._context = Context()
    connection.connect()
    connection.close()
    assert events == [('93.184.216.34', 443), 'pbs.twimg.com']


def test_deadline_interrupts_blocked_body_even_connection_close_response(tmp_path, monkeypatch):
    aborted = threading.Event()
    class Sock:
        def shutdown(self, how):
            aborted.set()
    class BlockingResponse(Response):
        def read1(self, count):
            assert aborted.wait(0.5), 'total deadline failed to interrupt the body'
            return b''
    class Connection:
        sock = Sock()
        def __init__(self, *args): pass
        def request(self, *args, **kwargs): pass
        def getresponse(self):
            # HTTP/1.0 and Connection: close responses transfer ownership to response.
            self.sock = None
            return BlockingResponse()
        def close(self): pass
    monkeypatch.setattr(media, '_resolve', lambda *args: ['93.184.216.34'])
    monkeypatch.setattr(media, '_PinnedConnection', Connection)
    with pytest.raises(MediaPreparationError, match='media_timeout'):
        MediaCache(tmp_path, download_timeout_seconds=0.03).prepare(URL, 'photo')
    assert aborted.is_set()


def test_real_http_response_short_content_length_is_retryable(tmp_path, transport):
    class Socket:
        def makefile(self, mode):
            return io.BytesIO(b'HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n'
                              b'Content-Length: 1000\r\nConnection: close\r\n\r\n' + PNG)
    response = media.http.client.HTTPResponse(Socket())
    response.begin()
    transport['responses'] = [response]
    with pytest.raises(MediaPreparationError) as caught:
        MediaCache(tmp_path).prepare(URL, 'photo')
    assert caught.value.code == 'media_length_invalid'
    assert caught.value.retryable
    assert not list(tmp_path.glob('*.media'))


def test_incomplete_chunked_body_is_retryable(tmp_path, transport):
    class Socket:
        def makefile(self, mode):
            return io.BytesIO(b'HTTP/1.1 200 OK\r\nContent-Type: image/png\r\n'
                              b'Transfer-Encoding: chunked\r\n\r\n10\r\nshort')
    response = media.http.client.HTTPResponse(Socket())
    response.begin()
    transport['responses'] = [response]
    with pytest.raises(MediaPreparationError) as caught:
        MediaCache(tmp_path).prepare(URL, 'photo')
    assert caught.value.code == 'media_length_invalid'
    assert caught.value.retryable


@pytest.mark.parametrize('brand', [b'isom', b'iso2', b'iso3', b'iso4', b'iso5', b'iso6',
                                  b'mp41', b'mp42', b'avc1', b'dash', b'M4V ', b'MSNV'])
def test_mp4_major_and_compatible_brands(tmp_path, transport, brand):
    major_body = (16).to_bytes(4, 'big') + b'ftyp' + brand + b'\x00' * 4
    compatible_body = (20).to_bytes(4, 'big') + b'ftypxxxx' + b'\x00' * 4 + brand
    for index, body in enumerate([major_body, compatible_body]):
        transport['responses'] = [Response(body=body, headers={'Content-Type': 'video/mp4'})]
        upload = MediaCache(tmp_path).prepare(URL + str(index), 'video')
        with upload.file:
            assert upload.file.read() == body


@pytest.mark.parametrize('body', [
    (20).to_bytes(4, 'big') + b'ftypavif' + b'\x00' * 4 + b'mif1',
    (20).to_bytes(4, 'big') + b'ftypheic' + b'\x00' * 4 + b'mif1',
    (20).to_bytes(4, 'big') + b'ftypavif' + b'\x00' * 4 + b'isom',
    (24).to_bytes(4, 'big') + b'ftypisom' + b'\x00' * 4,
    (12).to_bytes(4, 'big') + b'ftypisom',
    (17).to_bytes(4, 'big') + b'ftypisom' + b'\x00' * 5,
    (16).to_bytes(4, 'big') + b'ftypxxxx' + b'\x00' * 4,
])
def test_rejects_image_containers_and_invalid_ftyp(tmp_path, transport, body):
    transport['responses'] = [Response(body=body, headers={'Content-Type': 'video/mp4'})]
    with pytest.raises(MediaPreparationError) as caught:
        MediaCache(tmp_path).prepare(URL, 'video')
    assert caught.value.code == 'media_type_invalid'
    assert not caught.value.retryable
    assert not list(tmp_path.glob('*.media'))

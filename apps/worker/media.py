from __future__ import annotations

import fcntl
import hashlib
import http.client
import ipaddress
import os
from pathlib import Path
import queue
import re
import socket
import ssl
import threading
import time
from urllib.parse import urljoin, urlsplit
import uuid

from apps.bot.telegram_api import TelegramUpload


class MediaPreparationError(RuntimeError):
    def __init__(self, code: str, *, retryable: bool) -> None:
        self.code = code
        self.retryable = retryable
        super().__init__(code)


def _error(code: str, retryable: bool = False) -> MediaPreparationError:
    return MediaPreparationError(code, retryable=retryable)


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _error('media_timeout', True)
    return remaining


def _validate_url(url: str):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.hostname not in {'pbs.twimg.com', 'video.twimg.com'}
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or parsed.fragment
                or any(ord(char) < 33 or ord(char) == 127 for char in url)):
            raise ValueError
        return parsed
    except ValueError:
        raise _error('media_url_invalid') from None


def _resolve(host: str, deadline: float) -> list[str]:
    result: queue.Queue = queue.Queue(maxsize=1)
    def resolve():
        try:
            result.put(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except OSError:
            result.put(None)
    threading.Thread(target=resolve, daemon=True).start()
    try:
        records = result.get(timeout=_remaining(deadline))
    except queue.Empty:
        raise _error('media_timeout', True) from None
    if not records:
        raise _error('media_network_error', True)
    addresses = list(dict.fromkeys(record[4][0] for record in records))
    if any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise _error('media_address_invalid')
    return addresses


class _PinnedConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, address: str, deadline: float):
        super().__init__(host, timeout=_remaining(deadline), context=ssl.create_default_context())
        self.address = address
        self.deadline = deadline

    def connect(self):
        family = socket.AF_INET6 if ':' in self.address else socket.AF_INET
        self.sock = socket.socket(family, socket.SOCK_STREAM)
        self.sock.settimeout(_remaining(self.deadline))
        self.sock.connect((self.address, 443))
        self.sock.settimeout(_remaining(self.deadline))
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


def _format(prefix: bytes, media_type: str, size: int) -> tuple[str, str]:
    if media_type == 'photo':
        if prefix.startswith(b'\xff\xd8\xff'):
            return 'image/jpeg', 'jpg'
        if prefix.startswith(b'\x89PNG\r\n\x1a\n'):
            return 'image/png', 'png'
    elif media_type in {'video', 'animation'}:
        if len(prefix) >= 16 and prefix[4:8] == b'ftyp':
            box_size = int.from_bytes(prefix[:4], 'big')
            if not 16 <= box_size <= min(size, len(prefix)) or box_size % 4:
                raise _error('media_type_invalid')
            brands = {prefix[8:12], *(prefix[offset:offset + 4] for offset in range(16, box_size, 4))}
            image_brands = {b'avif', b'avis', b'heic', b'heix', b'hevc', b'hevx',
                            b'heim', b'heis', b'hevm', b'hevs', b'mif1', b'msf1'}
            mp4_brands = {b'isom', b'iso2', b'iso3', b'iso4', b'iso5', b'iso6',
                          b'mp41', b'mp42', b'avc1', b'dash', b'M4V ', b'MSNV'}
            if brands & mp4_brands and not brands & image_brands:
                return 'video/mp4', 'mp4'
        if media_type == 'animation' and prefix.startswith((b'GIF87a', b'GIF89a')):
            return 'image/gif', 'gif'
    raise _error('media_type_invalid')


class MediaCache:
    def __init__(self, directory: Path | str, *, ttl_seconds=86400,
                 max_bytes=536870912, download_timeout_seconds=60):
        self.directory = Path(directory)
        self.ttl_seconds = ttl_seconds
        self.max_bytes = max_bytes
        self.download_timeout_seconds = download_timeout_seconds
        if min(ttl_seconds, max_bytes, download_timeout_seconds) <= 0:
            raise ValueError('media cache limits must be positive')

    def prepare(self, url: str, media_type: str, *, deadline: float | None = None) -> TelegramUpload:
        _validate_url(url)
        if media_type not in {'photo', 'video', 'animation'}:
            raise _error('media_type_invalid')
        limit = min(10_000_000 if media_type == 'photo' else 50_000_000, self.max_bytes)
        key = hashlib.sha256((media_type + '\0' + url).encode()).hexdigest()
        path = self.directory / f'rd-{key}.media'
        deadline = min(deadline if deadline is not None else float("inf"),
                       time.monotonic() + self.download_timeout_seconds)
        _remaining(deadline)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with (self.directory / 'rd-cache.lock').open('a+b') as lock:
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(min(0.05, _remaining(deadline)))
                _remaining(deadline)
                self._clean()
                if path.exists():
                    try:
                        return self._open(path, media_type, limit)
                    except MediaPreparationError:
                        path.unlink()
                temporary = self.directory / f'rd-{uuid.uuid4().hex}.tmp'
                try:
                    with temporary.open('xb') as output:
                        self._download(url, media_type, limit, deadline, output)
                    self._clean(reserve=temporary.stat().st_size, keep=temporary)
                    temporary.replace(path)
                    return self._open(path, media_type, limit)
                finally:
                    temporary.unlink(missing_ok=True)
        except OSError:
            raise _error('media_cache_error', True) from None

    def _open(self, path, media_type, limit):
        handle = path.open('rb')
        try:
            stat = os.fstat(handle.fileno())
            if not 0 < stat.st_size <= limit:
                raise _error('media_size_invalid')
            content_type, extension = _format(handle.read(4096), media_type, stat.st_size)
            handle.seek(0)
            os.utime(path, ns=(time.time_ns(), stat.st_mtime_ns))
            return TelegramUpload(file=handle, filename=f'media.{extension}', content_type=content_type, size=stat.st_size)
        except BaseException:
            handle.close()
            raise

    def _clean(self, reserve=0, keep=None):
        now = time.time()
        entries = []
        for path in self.directory.iterdir():
            if path == keep:
                continue
            if re.fullmatch(r'rd-[a-f0-9]{32}\.tmp', path.name):
                # Downloads are serialized by the directory lock; no writer is active here.
                path.unlink()
            elif re.fullmatch(r'rd-[a-f0-9]{64}\.media', path.name):
                stat = path.stat()
                if now - stat.st_mtime >= self.ttl_seconds:
                    path.unlink()
                else:
                    entries.append((stat.st_atime_ns, path, stat.st_size))
        total = sum(item[2] for item in entries) + reserve
        for _, path, size in sorted(entries):
            if total <= self.max_bytes:
                break
            path.unlink()
            total -= size

    def _download(self, url, media_type, limit, deadline, output):
        for redirect in range(4):
            parsed = _validate_url(url)
            addresses = _resolve(parsed.hostname, deadline)
            connection = _PinnedConnection(parsed.hostname, addresses[0], deadline)
            connected_socket = []
            def abort():
                for sock in [connection.sock, *connected_socket]:
                    if sock is not None:
                        try:
                            sock.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
            timer = threading.Timer(_remaining(deadline), abort)
            timer.daemon = True
            timer.start()
            response = None
            try:
                connection.request('GET', parsed.path + ('?' + parsed.query if parsed.query else ''),
                                   headers={'Accept-Encoding': 'identity', 'User-Agent': 'RelayDesk/1'})
                connected_socket.append(connection.sock)
                response = connection.getresponse()
                _remaining(deadline)
                if response.status in {301, 302, 303, 307, 308}:
                    location = response.getheader('Location')
                    if not location or redirect == 3:
                        raise _error('media_redirect_invalid')
                    url = urljoin(url, location)
                    continue
                if response.status != 200:
                    raise _error('media_http_error', response.status == 429 or response.status >= 500)
                if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
                    raise _error('media_encoding_invalid')
                length = response.getheader('Content-Length')
                try:
                    expected = int(length) if length is not None else None
                except ValueError:
                    raise _error('media_length_invalid') from None
                if expected is not None and not 0 < expected <= limit:
                    raise _error('media_size_invalid')
                mime = response.getheader('Content-Type', '').split(';', 1)[0].strip().lower()
                size = 0
                prefix = b''
                while True:
                    _remaining(deadline)
                    chunk = response.read1(min(65536, limit - size + 1))
                    _remaining(deadline)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > limit:
                        raise _error('media_size_invalid')
                    prefix = (prefix + chunk)[:4096]
                    try:
                        output.write(chunk)
                    except OSError:
                        raise _error('media_cache_error', True) from None
                if not size or (expected is not None and size != expected):
                    raise _error('media_length_invalid', True)
                detected, _ = _format(prefix, media_type, size)
                if mime != detected:
                    raise _error('media_type_invalid')
                return
            except MediaPreparationError:
                raise
            except http.client.IncompleteRead:
                raise _error('media_length_invalid', True) from None
            except (OSError, http.client.HTTPException, ValueError):
                if time.monotonic() >= deadline:
                    raise _error('media_timeout', True) from None
                raise _error('media_network_error', True) from None
            finally:
                timer.cancel()
                if response is not None:
                    response.close()
                connection.close()

from __future__ import annotations

try:
    import fcntl
except ImportError:  # The isolated preview uses no real media files on Windows.
    fcntl = None
import hashlib
import http.client
import ipaddress
import os
import re
import socket
import ssl
import stat
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from apps.bot.telegram_api import TelegramUpload
from apps.network_deadline import addresses as resolve_addresses
from apps.runtime_guard import OperationTimeout, check_deadline, remaining_timeout


class MediaPreparationError(RuntimeError):
    def __init__(self, code: str, *, retryable: bool) -> None:
        self.code = code
        self.retryable = retryable
        super().__init__(code)


def _error(code: str, retryable: bool = False) -> MediaPreparationError:
    return MediaPreparationError(code, retryable=retryable)


def _remaining(deadline: float) -> float:
    check_deadline()
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _error('media_timeout', True)
    return remaining_timeout(remaining)


def _validate_url(url: str):
    try:
        if not isinstance(url, str) or len(url) > 4096 or not url.isascii() or "\\" in url or "#" in url:
            raise ValueError
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.hostname not in {'pbs.twimg.com', 'video.twimg.com'}
                or parsed.username is not None or parsed.password is not None
                or parsed.port not in (None, 443) or parsed.netloc.endswith(":")
                or any(ord(char) < 33 or ord(char) == 127 for char in url)):
            raise ValueError
        return parsed
    except ValueError:
        raise _error('media_url_invalid') from None


def _resolve(host: str, deadline: float) -> list[str]:
    try:
        records = resolve_addresses(host, 443, deadline)
    except TimeoutError:
        check_deadline()
        raise _error('media_timeout', True) from None
    except OSError:
        raise _error('media_network_error', True) from None
    if not records:
        raise _error('media_network_error', True)
    addresses = list(dict.fromkeys(record[4][0] for record in records))
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global or ip.is_multicast or ip.is_reserved or '%' in address:
            raise _error('media_address_invalid')
    return addresses


def _regular_file(path: Path, *, create: bool = False):
    flags = os.O_RDWR | os.O_CREAT if create else os.O_RDONLY
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise _error("media_cache_error")
        return os.fdopen(fd, "r+b" if create else "rb")
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _lock(path: Path, deadline: float):
    with _regular_file(path, create=True) as lock:
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(min(0.05, _remaining(deadline)))
        _remaining(deadline)
        yield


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

    def prepare(self, url: str, media_type: str, *, deadline: float | None = None,
                scope: str | None = None) -> TelegramUpload:
        if fcntl is None:
            # Real media workers require POSIX file locks. Never use an unlocked cache.
            raise _error("media_cache_error")
        _validate_url(url)
        if media_type not in {'photo', 'video', 'animation'}:
            raise _error('media_type_invalid')
        limit = min(10_000_000 if media_type == 'photo' else 50_000_000, self.max_bytes)
        # Never reuse a pre-upgrade cache entry whose authorization is unknown.
        key = hashlib.sha256(('v2\0' + (scope or 'public') + '\0' + media_type + '\0' + url).encode()).hexdigest()
        path = self.directory / f'rd-{key}.media'
        deadline = min(deadline if deadline is not None else float("inf"),
                       time.monotonic() + self.download_timeout_seconds)
        _remaining(deadline)
        # A bounded set of locks coalesces identical downloads. The directory
        # lock covers only accounting and publication, never a network wait.
        directory_lock = self.directory / "rd-cache.lock"
        transfer_lock = self.directory / f"rd-transfer-{key[:2]}.lock"
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            if self.directory.is_symlink():
                raise _error("media_cache_error")
            with _lock(directory_lock, deadline):
                self._clean()
                hit = self._hit(path, media_type, limit)
                if hit:
                    return hit
            with _lock(transfer_lock, deadline), ExitStack() as files:
                with _lock(directory_lock, deadline):
                    hit = self._hit(path, media_type, limit)
                    if hit:
                        return hit
                    temporary = self.directory / f"rd-{uuid.uuid4().hex}.tmp"
                    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    files.callback(temporary.unlink, missing_ok=True)
                    output = files.enter_context(os.fdopen(fd, "wb"))
                    fcntl.flock(output, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._download(url, media_type, limit, deadline, output)
                output.flush()
                with _lock(directory_lock, deadline):
                    self._clean(reserve=os.fstat(output.fileno()).st_size, keep=temporary)
                    _remaining(deadline)
                    temporary.replace(path)
                    return self._open(path, media_type, limit)
        except OperationTimeout:
            raise
        except OSError:
            raise _error('media_cache_error', True) from None

    def _hit(self, path, media_type, limit):
        try:
            return self._open(path, media_type, limit)
        except FileNotFoundError:
            return None
        except MediaPreparationError as exc:
            if exc.code not in {"media_size_invalid", "media_type_invalid"}:
                raise
            path.unlink()
            return None

    def _open(self, path, media_type, limit):
        handle = _regular_file(path)
        try:
            metadata = os.fstat(handle.fileno())
            if not 0 < metadata.st_size <= limit:
                raise _error('media_size_invalid')
            content_type, extension = _format(handle.read(4096), media_type, metadata.st_size)
            handle.seek(0)
            os.utime(handle.fileno(), ns=(time.time_ns(), metadata.st_mtime_ns))
            return TelegramUpload(file=handle, filename=f'media.{extension}', content_type=content_type,
                                  size=metadata.st_size)
        except BaseException:
            handle.close()
            raise

    def _clean(self, reserve=0, keep=None):
        now = time.time()
        entries = []
        for path in self.directory.iterdir():
            check_deadline()
            if path == keep:
                continue
            if re.fullmatch(r'rd-[a-f0-9]{32}\.tmp', path.name):
                # A crashed writer releases its lock. Never unlink an active download.
                try:
                    metadata = path.lstat()
                    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                        continue
                    with _regular_file(path) as handle:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        path.unlink(missing_ok=True)
                except (BlockingIOError, FileNotFoundError):
                    continue
            elif re.fullmatch(r'rd-[a-f0-9]{64}\.media', path.name):
                metadata = path.lstat()
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    continue
                if now - metadata.st_mtime >= self.ttl_seconds:
                    path.unlink()
                else:
                    entries.append((metadata.st_atime_ns, path, metadata.st_size))
        total = sum(item[2] for item in entries) + reserve
        for _, path, size in sorted(entries):
            if total <= self.max_bytes:
                break
            path.unlink()
            total -= size

    def _download(self, url, media_type, limit, deadline, output):
        for redirect in range(4):
            _remaining(deadline)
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
                _remaining(deadline)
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
                if length is not None and (response.getheader('Transfer-Encoding') or not length.isdecimal()):
                    raise _error('media_length_invalid')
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
                    except OperationTimeout:
                        raise
                    except OSError:
                        raise _error('media_cache_error', True) from None
                if not size or (expected is not None and size != expected):
                    raise _error('media_length_invalid', True)
                detected, _ = _format(prefix, media_type, size)
                if mime != detected:
                    raise _error('media_type_invalid')
                return
            except (MediaPreparationError, OperationTimeout):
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

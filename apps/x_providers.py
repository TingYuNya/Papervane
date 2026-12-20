from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
from html.parser import HTMLParser
import http.client
from io import BytesIO
import ipaddress
import json
import logging
import math
import re
import socket
import ssl
import threading
import time
from typing import Any, Callable, Protocol, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request
import xml.etree.ElementTree as ET
from xml.parsers import expat
import zlib

from apps.avatars import valid_x_avatar_url
from apps.public_rate_limits import MAX_RETRY_AFTER_SECONDS, PublicRateLimits
from apps.network_deadline import SocketDeadline, addresses as resolve_addresses, remaining
from apps.runtime_guard import OperationTimeout, check_deadline, log_skip, remaining_timeout
from apps.x_api import XApiError, XPostEnvelope, XPostPage, XUser


DEFAULT_FXTWITTER_BASE_URL = "https://api.fxtwitter.com"
DEFAULT_RSS_URL_TEMPLATE = "https://fxtwitter.com/{username}/feed.xml"
DEFAULT_USER_AGENT = "RelayDesk/0.6"
MAX_USER_AGENT_LENGTH = 256
MAX_CURSOR_LENGTH = 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_XML_DEPTH = 64
MAX_XML_ELEMENTS = 20_000
MAX_HTML_INPUT_CHARS = 256_000
MAX_RSS_MEDIA_CANDIDATES = 64
POOL_MAX_PER_HOST = 4
POOL_MAX_HOSTS = 16
POOL_IDLE_TTL_SECONDS = 30.0

X_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
NUMERIC_ID_RE = re.compile(r"^[0-9]{1,32}$")
TCO_URL_RE = re.compile(r"https?://t\.co/[A-Za-z0-9]+")
STATUS_HANDLE_ID_RE = re.compile(r"(?:/i/web|/([A-Za-z0-9_]{1,15}))/status(?:es)?/([0-9]{1,32})(?:/(?:photo|video)/[1-9][0-9]*)?/?", re.IGNORECASE)
STATUS_HOSTS = frozenset({
    "x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com",
    "m.twitter.com", "fxtwitter.com", "fixupx.com", "vxtwitter.com",
})
RETWEETER_RE = re.compile(r"^RT\s+by\s+@([A-Za-z0-9_]{1,15})(?=[:\s]|$)", re.IGNORECASE)
XXE_FORBIDDEN_TEXT_RE = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
RT_PREFIX_RE = re.compile(
    r"^(?:RT(?:[ \t]{1,4}by)?[ \t]{1,4}@[A-Za-z0-9_]{1,15}:?|Re[ \t]{1,4}@[A-Za-z0-9_]{1,15}:|Reposted[ \t]{1,4})",
    re.IGNORECASE,
)
REPLY_PREFIX_RE = re.compile(
    r"^(?:R[ \t]{1,4}to[ \t]{1,4}@[A-Za-z0-9_]{1,15}:?|Replying[ \t]{1,4}to[ \t]{1,4}@[A-Za-z0-9_]{1,15}|Reply[ \t]{1,4}to[ \t]{1,4}@[A-Za-z0-9_]{1,15}|@[A-Za-z0-9_]{1,15}[ \t]{1,4})",
    re.IGNORECASE,
)
FX_RT_PREFIX_RE = re.compile(r"^RT @[A-Za-z0-9_]{1,15}:\s")
INLINE_WHITESPACE_RE = re.compile(r"[ \t]+")
EXCESS_NEWLINES_RE = re.compile(r"\n{3,}")
ALLOWED_MEDIA_HOSTS = frozenset({"pbs.twimg.com", "video.twimg.com"})
EXCLUDED_MEDIA_PATH_PREFIXES = ("/profile_images/", "/profile_banners/", "/emoji/")
BLOCKED_METADATA_HOSTS = frozenset({"metadata.google.internal", "metadata.goog", "instance-data"})
AWS_IPV6_METADATA_IP = ipaddress.ip_address("fd00:ec2::254")
HTML_VOID_TAGS = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})
_SSL_CONTEXT_LOCK = threading.Lock()
_SHARED_SSL_CONTEXT: ssl.SSLContext | None = None
_LOGGER = logging.getLogger(__name__)


def _get_ssl_context() -> ssl.SSLContext:
    global _SHARED_SSL_CONTEXT
    if _SHARED_SSL_CONTEXT is None:
        with _SSL_CONTEXT_LOCK:
            if _SHARED_SSL_CONTEXT is None:
                ctx = ssl.create_default_context()
                ctx.check_hostname = True
                ctx.verify_mode = ssl.CERT_REQUIRED
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                _SHARED_SSL_CONTEXT = ctx
    return _SHARED_SSL_CONTEXT


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, *, pinned_ip: str, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        family = socket.AF_INET6 if ":" in self._pinned_ip else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.settimeout(self.timeout)
            sock.connect((self._pinned_ip, self.port))
        except BaseException:
            sock.close()
            raise
        self.sock = sock


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        host: str,
        port: int,
        *,
        pinned_ip: str,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        family = socket.AF_INET6 if ":" in self._pinned_ip else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            end = time.monotonic() + self.timeout
            sock.settimeout(self.timeout)
            sock.connect((self._pinned_ip, self.port))
            sock.settimeout(remaining(end))
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class _PooledHttpResponse:
    def __init__(
        self,
        *,
        pool: "_SafeHttpConnectionPool",
        key: tuple[str, str, int, bool],
        conn: http.client.HTTPConnection,
        response: http.client.HTTPResponse,
        reusable: bool,
        guard: SocketDeadline,
    ) -> None:
        self._pool = pool
        self._key = key
        self._conn = conn
        self._response = response
        self._reusable = reusable
        self._guard = guard
        self._eof = False
        self._closed = False
        self.headers = response.headers
        self.status = response.status

    def __enter__(self) -> "_PooledHttpResponse":
        return self

    def __exit__(self, exc_type, _exc, _tb) -> None:
        self.close(reusable=(exc_type is None))

    def set_socket_timeout(self, timeout: float) -> None:
        sock = getattr(self._conn, "sock", None)
        if sock is not None:
            sock.settimeout(timeout)

    def read1(self, size: int = -1) -> bytes:
        reader = getattr(self._response, "read1", None) or self._response.read
        chunk = reader(size)
        remaining(self._guard.end)
        if not chunk:
            self._eof = True
        return chunk

    def read(self, size: int = -1) -> bytes:
        chunk = self._response.read(size)
        remaining(self._guard.end)
        if not chunk or size < 0:
            self._eof = True
        return chunk

    def close(self, *, reusable: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        in_time = self._guard.stop()
        conn_header = (self.headers.get("Connection") or "").lower() if self.headers else ""
        can_reuse = (
            in_time and reusable
            and self._reusable
            and self._eof
            and not getattr(self._response, "will_close", True)
            and conn_header != "close"
        )
        try:
            self._response.close()
        except Exception:
            can_reuse = False
        if can_reuse:
            self._pool._checkin(self._key, self._conn)
        else:
            try:
                self._conn.close()
            except Exception:
                pass


class _BlockedResolution(URLError):
    """A public endpoint resolved to an address that must never be contacted."""


class _SafeHttpConnectionPool:
    def __init__(
        self,
        *,
        max_per_host: int = POOL_MAX_PER_HOST,
        max_hosts: int = POOL_MAX_HOSTS,
        idle_ttl: float = POOL_IDLE_TTL_SECONDS,
        connection_factory: Callable[[str, str, int, float, ssl.SSLContext | None], http.client.HTTPConnection] | None = None,
        resolver: Callable[..., list[Any]] | None = None,
    ) -> None:
        self._max_per_host = max_per_host
        self._max_hosts = max_hosts
        self._idle_ttl = idle_ttl
        self._connection_factory = connection_factory
        self._resolver = resolver
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, str, int, bool], list[tuple[float, http.client.HTTPConnection]]] = {}

    def _resolve_pinned_ip(self, host: str, port: int, *, allow_private: bool, end: float) -> str:
        try:
            records = resolve_addresses(host, port, end, resolver=self._resolver)
        except TimeoutError:
            raise
        except OSError as exc:
            raise URLError("DNS resolution failed") from exc
        addresses = list(
            dict.fromkeys(
                record[4][0]
                for record in records
                if record and len(record) >= 5 and record[4] and isinstance(record[4][0], str)
            )
        )
        if not addresses:
            raise URLError("DNS resolution returned no addresses")
        for address in addresses:
            try:
                _validate_ip_address(address, allow_private=allow_private)
            except ValueError as exc:
                raise _BlockedResolution("Resolved IP address is blocked") from exc
        return addresses[0]

    def _open_new_connection(
        self,
        scheme: str,
        host: str,
        port: int,
        timeout: float,
        *,
        allow_private: bool,
    ) -> http.client.HTTPConnection:
        end = time.monotonic() + timeout
        ctx = _get_ssl_context() if scheme == "https" else None
        if self._connection_factory is not None:
            return self._connection_factory(scheme, host, port, timeout, ctx)
        pinned_ip = self._resolve_pinned_ip(host, port, allow_private=allow_private, end=end)
        if scheme == "https":
            if ctx is None:
                raise RuntimeError("TLS context unavailable")
            return _PinnedHTTPSConnection(host, port, pinned_ip=pinned_ip, timeout=timeout, context=ctx)
        return _PinnedHTTPConnection(host, port, pinned_ip=pinned_ip, timeout=timeout)

    def _checkout(self, key: tuple[str, str, int, bool], timeout: float) -> tuple[http.client.HTTPConnection, bool]:
        now = time.monotonic()
        stale: list[http.client.HTTPConnection] = []
        chosen: http.client.HTTPConnection | None = None
        with self._lock:
            bucket = self._idle.get(key)
            if bucket:
                while bucket:
                    saved_at, conn = bucket.pop()
                    if now - saved_at <= self._idle_ttl:
                        chosen = conn
                        break
                    stale.append(conn)
                if not bucket:
                    self._idle.pop(key, None)
        for conn in stale:
            try:
                conn.close()
            except Exception:
                pass
        if chosen is not None:
            chosen.timeout = timeout
            sock = getattr(chosen, "sock", None)
            if sock is not None:
                try:
                    sock.settimeout(timeout)
                except OSError:
                    try:
                        chosen.close()
                    except Exception:
                        pass
                    chosen = None
        if chosen is not None:
            return chosen, True
        scheme, host, port, allow_private = key
        return self._open_new_connection(scheme, host, port, timeout, allow_private=allow_private), False

    def _checkin(self, key: tuple[str, str, int, bool], conn: http.client.HTTPConnection) -> None:
        evicted: list[http.client.HTTPConnection] = []
        now = time.monotonic()
        with self._lock:
            if key not in self._idle and len(self._idle) >= self._max_hosts:
                oldest_key = next(iter(self._idle))
                evicted.extend(c for _, c in self._idle.pop(oldest_key, []))
            bucket = self._idle.setdefault(key, [])
            if len(bucket) >= self._max_per_host:
                evicted.append(conn)
            else:
                bucket.append((now, conn))
        for old in evicted:
            try:
                old.close()
            except Exception:
                pass

    def close_all(self) -> None:
        conns: list[http.client.HTTPConnection] = []
        with self._lock:
            for bucket in self._idle.values():
                conns.extend(c for _, c in bucket)
            self._idle.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def open(self, request: Request, *, timeout: int | float) -> _PooledHttpResponse:
        parsed = urlsplit(request.full_url)
        scheme = (parsed.scheme or "").lower()
        hostname = parsed.hostname
        if scheme not in {"http", "https"} or not hostname:
            raise URLError("Unsupported URL scheme or missing host")
        port = parsed.port or (443 if scheme == "https" else 80)
        method = (request.get_method() or "GET").upper()
        target = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        headers = dict(request.header_items())
        headers.setdefault("Connection", "keep-alive")
        allow_private = bool(getattr(request, "_relaydesk_allow_private_ip", False))
        key = (scheme, hostname, port, allow_private)
        reusable = method == "GET"

        end = time.monotonic() + remaining_timeout(timeout)
        for attempt in range(2):
            timeout = remaining(end)
            conn, from_pool = self._checkout(key, float(timeout)) if reusable else (
                self._open_new_connection(scheme, hostname, port, float(timeout), allow_private=allow_private),
                False,
            )
            guard = SocketDeadline(end)
            try:
                if isinstance(conn, (_PinnedHTTPConnection, _PinnedHTTPSConnection)) and conn.sock is None:
                    conn.timeout = remaining(end)
                    conn.connect()
                if getattr(conn, "sock", None) is not None:
                    guard.attach(conn.sock)
                remaining(end)
                conn.request(method, target, headers=headers)
                remaining(end)
                response = conn.getresponse()
                try:
                    remaining(end)
                except BaseException:
                    response.close()
                    raise
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, BrokenPipeError, ConnectionResetError):
                in_time = guard.stop()
                try:
                    conn.close()
                except Exception:
                    pass
                if in_time and from_pool and attempt == 0:
                    continue
                raise
            except BaseException:
                guard.stop()
                try:
                    conn.close()
                except Exception:
                    pass
                raise

            if response.status in REDIRECT_STATUS_CODES or response.status >= 400:
                guard.stop()
                status = response.status
                reason = getattr(response, "reason", "")
                resp_headers = response.headers
                try:
                    response.close()
                finally:
                    try:
                        conn.close()
                    except Exception:
                        pass
                raise HTTPError(request.full_url, status, reason, resp_headers, BytesIO(b""))

            return _PooledHttpResponse(
                pool=self,
                key=key,
                conn=conn,
                response=response,
                reusable=reusable,
                guard=guard,
            )
        raise URLError("Connection retry exhausted")


_HTTP_POOL = _SafeHttpConnectionPool()


def urlopen(request: Request, *, timeout: int | float):
    # Implicit proxies would resolve the host again, bypassing IP pinning.
    return _HTTP_POOL.open(request, timeout=timeout)


@runtime_checkable
class XSourceProvider(Protocol):
    provider_name: str
    supports_stream: bool

    def lookup_user(self, username: str) -> XUser: ...

    def fetch_user_posts(
        self,
        x_user_id: str,
        *,
        username: str | None = None,
        since_id: str | None = None,
        start_time: str | None = None,
        max_pages: int = 3,
    ) -> list[XPostEnvelope]: ...


def _has_unsafe_chars(value: str) -> bool:
    return any(ord(ch) < 33 or ord(ch) >= 127 or ch == "\\" for ch in value)


def _validate_user_agent(user_agent: str) -> str:
    if not isinstance(user_agent, str) or not user_agent.strip():
        raise ValueError("user_agent must be a non-empty string")
    if len(user_agent) > MAX_USER_AGENT_LENGTH:
        raise ValueError("user_agent exceeds maximum length")
    if any(ord(ch) < 32 or ord(ch) >= 127 for ch in user_agent):
        raise ValueError("user_agent must contain only printable ASCII characters")
    return user_agent.strip()


def _validate_timeout(timeout_seconds: int) -> int:
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be a positive integer")
    return timeout_seconds


def _validate_username(username: str) -> str:
    if not isinstance(username, str) or not X_USERNAME_RE.fullmatch(username):
        raise ValueError("Invalid X username")
    return username


def _validate_ip_address(address: str, *, allow_private: bool) -> None:
    if "%" in address:
        raise ValueError("IPv6 zone ID is not allowed")
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_unspecified
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip == AWS_IPV6_METADATA_IP
    ):
        raise ValueError("Blocked IP address")
    if not allow_private and (not ip.is_global or ip.is_private or ip.is_loopback):
        raise ValueError("Non-public IP address is not allowed")


def _validate_host_safety(hostname: str, *, allow_private: bool) -> None:
    if not hostname or "%" in hostname:
        raise ValueError("Invalid host")
    lower = hostname.rstrip(".").lower()
    if not lower or lower in BLOCKED_METADATA_HOSTS:
        raise ValueError("Blocked metadata host")
    if not allow_private and (lower == "localhost" or lower.endswith(".localhost")):
        raise ValueError("Loopback host is not allowed")
    try:
        ipaddress.ip_address(lower)
    except ValueError:
        return
    _validate_ip_address(lower, allow_private=allow_private)


def validate_fxtwitter_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url or _has_unsafe_chars(base_url):
        raise ValueError("Invalid FxTwitter base_url")
    try:
        parsed = urlsplit(base_url)
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid FxTwitter base_url") from None
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Invalid FxTwitter port")
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("FxTwitter base_url must be a clean https URL without userinfo, query, or fragment")
    _validate_host_safety(parsed.hostname, allow_private=False)
    segments = [seg for seg in parsed.path.split("/") if seg]
    if any(seg in {".", ".."} for seg in segments):
        raise ValueError("FxTwitter base_url path must not contain dot segments")
    return base_url.rstrip("/")


_validate_fxtwitter_base_url = validate_fxtwitter_base_url


def _validate_rss_url_template(url_template: str) -> tuple[str, str, str]:
    if not isinstance(url_template, str) or not url_template or _has_unsafe_chars(url_template):
        raise ValueError("Invalid RSS url_template")
    if "{username}" not in url_template:
        raise ValueError("RSS url_template must contain {username}")
    scheme_sep = url_template.find("://")
    if scheme_sep <= 0:
        raise ValueError("RSS url_template must be an absolute http/https URL")
    raw_scheme = url_template[:scheme_sep]
    after_scheme = url_template[scheme_sep + 3:]
    authority_end = len(after_scheme)
    for delim in ("/", "?", "#"):
        idx = after_scheme.find(delim)
        if idx != -1 and idx < authority_end:
            authority_end = idx
    raw_authority = after_scheme[:authority_end]
    if "{username}" in raw_scheme or "{username}" in raw_authority:
        raise ValueError("RSS url_template must not place {username} in scheme or host")
    sample = url_template.replace("{username}", "example_user")
    try:
        parsed = urlsplit(sample)
        port = parsed.port
    except ValueError:
        raise ValueError("Invalid RSS url_template") from None
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Invalid RSS url_template port")
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ValueError("RSS url_template must be a valid http/https URL without userinfo or fragment")
    _validate_host_safety(parsed.hostname, allow_private=True)
    segments = [seg for seg in parsed.path.split("/") if seg]
    if any(seg in {".", ".."} for seg in segments):
        raise ValueError("RSS url_template path must not contain dot segments")
    return url_template, parsed.scheme, parsed.netloc


def validate_rss_url_template(url_template: str) -> str:
    template, _, _ = _validate_rss_url_template(url_template)
    return template


def _parse_retry_after(headers: Any, status_code: int | None) -> int | None:
    if headers is None:
        return None
    retry_after: int | None = None
    raw_retry = headers.get("Retry-After")
    if isinstance(raw_retry, str):
        trimmed = raw_retry.strip()
        if trimmed.isascii() and trimmed.isdecimal() and len(trimmed) <= 8:
            retry_after = min(int(trimmed), MAX_RETRY_AFTER_SECONDS)
        else:
            try:
                target_dt = parsedate_to_datetime(trimmed)
                if target_dt.tzinfo is None:
                    target_dt = target_dt.replace(tzinfo=timezone.utc)
                delta = math.ceil((target_dt - datetime.now(timezone.utc)).total_seconds())
                if delta > 0:
                    retry_after = min(delta, MAX_RETRY_AFTER_SECONDS)
            except (TypeError, ValueError, OverflowError):
                pass
    reset = headers.get("x-rate-limit-reset")
    remaining_requests = headers.get("x-rate-limit-remaining")
    if (
        status_code == 429
        and remaining_requests in (None, "0")
        and isinstance(reset, str)
        and reset.isascii()
        and reset.isdecimal()
        and len(reset) <= 12
    ):
        remaining = math.ceil(int(reset) - time.time())
        if remaining > 0:
            retry_after = max(retry_after or 0, min(remaining, MAX_RETRY_AFTER_SECONDS))
    return retry_after


def _http_error(exc: HTTPError, provider_label: str) -> XApiError:
    retry_after = _parse_retry_after(exc.headers, exc.code)
    if exc.code == 404:
        return XApiError(404, "not_found", "X 用户不存在")
    if exc.code == 429:
        return XApiError(429, "rate_limited", f"{provider_label} 请求频率受限", retry_after)
    if exc.code == 401:
        return XApiError(401, "credential_rejected", f"{provider_label} 请求被拒绝", retry_after)
    if exc.code == 403:
        return XApiError(403, "access_denied", f"{provider_label} 访问被拒绝", retry_after)
    return XApiError(exc.code, "http_error", f"{provider_label} 请求失败", retry_after)


def _normalize_avatar_url(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = html.unescape(value).strip()
    if not candidate:
        return None
    if candidate.startswith("http://pbs.twimg.com/profile_images/"):
        candidate = "https://" + candidate[len("http://"):]
    return candidate if valid_x_avatar_url(candidate) else None


def _normalize_twimg_media_url(value: Any, *, allow_avatar: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = html.unescape(value).strip()
    if not candidate or len(candidate) > 2048 or _has_unsafe_chars(candidate):
        return None
    try:
        parsed = urlsplit(candidate)
        port = parsed.port
    except ValueError:
        return None
    hostname = (parsed.hostname or "").lower()
    if hostname not in ALLOWED_MEDIA_HOSTS or parsed.username is not None or parsed.password is not None or parsed.fragment:
        return None
    if parsed.scheme == "http":
        if port not in (None, 80):
            return None
        parsed = parsed._replace(scheme="https", netloc=hostname)
    elif parsed.scheme == "https":
        if port not in (None, 443):
            return None
    else:
        return None
    if not parsed.path.startswith("/") or len(parsed.path) <= 1:
        return None
    if not allow_avatar and any(parsed.path.startswith(prefix) for prefix in EXCLUDED_MEDIA_PATH_PREFIXES):
        return None
    if hostname == "pbs.twimg.com" and parsed.query:
        pairs = parse_qsl(parsed.query, keep_blank_values=True)
        changed = False
        rewritten: list[tuple[str, str]] = []
        for k, v in pairs:
            if k.lower() == "format" and v.lower() == "webp":
                rewritten.append((k, "jpg"))
                changed = True
            else:
                rewritten.append((k, v))
        if changed:
            parsed = parsed._replace(query=urlencode(rewritten))
    normalized = urlunsplit(parsed)
    if len(normalized) > 2048 or _has_unsafe_chars(normalized):
        return None
    return normalized


def _is_gif_type(value: Any) -> bool:
    return isinstance(value, str) and value.partition(";")[0].strip().lower() in {"image/gif", "gif", "animated_gif"}


def _is_gif_url(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.path.lower().endswith(".gif") or (
        parsed.hostname == "pbs.twimg.com" and any(
            key.lower() == "format" and value.lower() == "gif" for key, value in parse_qsl(parsed.query)
        )
    )


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if value < 0 or value > 4102444800 or not math.isfinite(value):
            return None
        try:
            return datetime.fromtimestamp(value, tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        pass
    try:
        parsed = datetime.strptime(text, "%a %b %d %H:%M:%S %z %Y")
        return parsed.astimezone(timezone.utc)
    except (OverflowError, ValueError):
        pass
    try:
        parsed = parsedate_to_datetime(text)
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_boundaries(since_id: str | None, start_time: str | None, max_pages: int) -> tuple[int | None, datetime | None]:
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or max_pages <= 0:
        raise ValueError("max_pages must be a positive integer")
    since_id_int: int | None = None
    if since_id is not None:
        if not isinstance(since_id, str) or not NUMERIC_ID_RE.fullmatch(since_id):
            raise ValueError("since_id must be a numeric tweet ID string")
        since_id_int = int(since_id)
    start_dt: datetime | None = None
    if start_time is not None:
        start_dt = _parse_datetime(start_time)
        if start_dt is None:
            raise ValueError("start_time must be a valid ISO-8601 timestamp")
    return since_id_int, start_dt


def _as_non_empty_id(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        value = str(value)
    if isinstance(value, str):
        trimmed = value.strip()
        if trimmed and len(trimmed) <= 32:
            return trimmed
    return None


def _as_positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and 0 < value <= 2_147_483_647:
        return value
    if isinstance(value, str) and len(value) <= 10 and value.isascii() and value.isdecimal():
        parsed = int(value)
        return parsed if 0 < parsed <= 2_147_483_647 else None
    return None


def _strip_tco(text: str) -> str:
    return TCO_URL_RE.sub("", text)


def _numeric_id(value: Any) -> str | None:
    candidate = _as_non_empty_id(value)
    return candidate if candidate and NUMERIC_ID_RE.fullmatch(candidate) else None


def _validate_source(x_user_id: str, username: str | None) -> str | None:
    handle = _validate_username(username) if username is not None else None
    if isinstance(x_user_id, str) and x_user_id.startswith("rss:"):
        name = _validate_username(x_user_id[4:])
        if handle and name.lower() != handle.lower():
            raise ValueError("RSS 账号与指定的用户名不一致")
        return handle or name
    if not isinstance(x_user_id, str) or not NUMERIC_ID_RE.fullmatch(x_user_id):
        raise ValueError("Invalid x_user_id")
    return handle


def _actor_name(actor: Any) -> str | None:
    name = (actor.get("screen_name") or actor.get("username")) if isinstance(actor, dict) else actor
    return name if isinstance(name, str) and X_USERNAME_RE.fullmatch(name) else None


def _reposter(item: dict[str, Any]) -> Any:
    return item["reposted_by"] if item.get("reposted_by") is not None else item.get("retweeted_by")


def _unavailable(item: dict[str, Any]) -> bool:
    author = item.get("author")
    return bool(
        item.get("type") == "tombstone" or item.get("withheld") or item.get("deleted") is True
        or (isinstance(author, dict) and author.get("protected") is True)
    )


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _fx_article(item: dict[str, Any]) -> dict[str, str]:
    article = item.get("article")
    if not isinstance(article, dict):
        return {}
    normalized = {key: _clean_text(article.get(key)) for key in ("title", "preview_text", "plain_text")}
    content = article.get("content")
    if not normalized["plain_text"]:
        normalized["plain_text"] = _clean_text(article.get("text")) or _clean_text(content)
    if not normalized["plain_text"] and isinstance(content, dict):
        blocks = content.get("blocks")
        if isinstance(blocks, list):
            normalized["plain_text"] = "\n".join(
                _clean_text(block.get("text")) for block in blocks if isinstance(block, dict)
            ).strip()
    return {key: val for key, val in normalized.items() if val}


def _fx_poll(item: dict[str, Any]) -> dict[str, Any] | None:
    poll = item.get("poll")
    if not isinstance(poll, dict):
        return None
    choices = poll.get("choices") or poll.get("options")
    if not isinstance(choices, list):
        return None
    options = []
    for choice in choices[:32]:
        if not isinstance(choice, dict):
            continue
        label = _clean_text(choice.get("label")).strip()
        if not label:
            continue
        option: dict[str, Any] = {"label": label}
        votes = choice.get("count", choice.get("votes"))
        if type(votes) is int and votes >= 0:
            option["votes"] = votes
        options.append(option)
    if not options:
        return None
    result: dict[str, Any] = {"options": options}
    end = _parse_datetime(poll.get("ends_at") or poll.get("end_datetime"))
    status = poll.get("voting_status")
    if end:
        result["end_datetime"] = _format_utc_iso(end)
        if status not in ("open", "closed"):
            status = "closed" if end <= datetime.now(timezone.utc) else "open"
    if status in ("open", "closed"):
        result["voting_status"] = status
    return result


def _fx_card(item: dict[str, Any]) -> dict[str, str]:
    media = item.get("media")
    card = item.get("card")
    if not isinstance(card, dict) and isinstance(media, dict):
        card = media.get("broadcast") or media.get("external")
    if not isinstance(card, dict):
        return {}
    result = {key: _clean_text(card.get(key)) for key in ("title", "description")}
    if card.get("state") in ("LIVE", "ENDED"):
        result["description"] = "直播中" if card["state"] == "LIVE" else "直播已结束"
    if url := _web_link(card.get("expanded_url")) or _web_link(card.get("url")):
        result["url"] = url
    return {key: value for key, value in result.items() if value}


def _fx_restricted_attachment(post: dict[str, Any]) -> bool:
    # Normalization discards most provider metadata. Retain visibility before
    # converting an unplayable attachment into a public-page fallback.
    def hidden(value: Any) -> bool:
        for item in value if isinstance(value, list) else (value,):
            if isinstance(item, dict) and (_unavailable(item) or any(item.get(k) is True for k in (
                "protected", "possibly_sensitive", "subscribers_only", "is_subscriber_only", "super_followers_only",
            ))):
                return True
        return False

    for key, fields in (
        ("media", ("all", "photos", "videos", "gifs", "audio", "voice", "broadcast", "external")),
        ("article", ("cover_media", "media_entities")), ("card", ("image",)), ("poll", ()),
        ("community_note", ()), ("note_tweet", ()),
    ):
        node = post.get(key)
        if hidden(node) or (isinstance(node, dict) and any(hidden(node.get(field)) for field in fields)):
            return True
    return False


def _web_link(value: Any) -> str | None:
    """Only display ordinary public links. Never fetch the targets here."""
    if not isinstance(value, str) or not value or len(value) > 2048 or _has_unsafe_chars(value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or parsed.username is not None or not parsed.hostname:
            return None
        if parsed.port == 0:
            return None
        _validate_host_safety(parsed.hostname, allow_private=False)
    except ValueError:
        return None
    return value


def _status_link(value: str, extra_host: str | None = None) -> tuple[str | None, str] | None:
    if not value or len(value) > 2048 or _has_unsafe_chars(value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in ("http", "https") or parsed.username is not None or
                not parsed.hostname or (parsed.hostname not in STATUS_HOSTS and parsed.hostname != extra_host)):
            return None
        if parsed.hostname in STATUS_HOSTS and parsed.port not in (None, 443 if parsed.scheme == "https" else 80):
            return None
    except ValueError:
        return None
    match = STATUS_HANDLE_ID_RE.fullmatch(parsed.path)
    if not match:
        return None
    name = (match.group(1) or "").lower()
    return (name if name and name != "i" else None, match.group(2))


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


_RSS_RESTRICTION_FLAGS = frozenset({
    "restricted", "protected", "withheld", "deleted", "possiblysensitive", "sensitive",
    "subscribersonly", "issubscriberonly", "superfollowersonly",
})


def _rss_restricted(entry: ET.Element) -> bool:
    """Read explicit flags on the entry and its author, never words in a post or quote."""

    def enabled(name: str, value: str | None) -> bool:
        key = _local_tag(name).replace("_", "").replace("-", "")
        return key in _RSS_RESTRICTION_FLAGS and (value or "").strip().lower() in {"true", "1", "yes"}

    def has_flag(node: ET.Element) -> bool:
        return any(enabled(k, v) for k, v in node.attrib.items()) or any(
            enabled(child.tag, child.text) for child in node
        )

    return has_flag(entry) or any(
        has_flag(child) for child in entry if _local_tag(child.tag) in {"author", "creator"}
    )


def _decode_xml_bytes(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
        allowed = {"utf-16", "utf-16le" if raw.startswith(b"\xff\xfe") else "utf-16be"}
    else:
        text = raw.decode("utf-8-sig")
        allowed = {"utf-8", "utf8", "us-ascii"}
    if re.match(r"<\?xml\s", text):
        declaration = text.partition("?>")[0]
        encoding = re.search(r"""encoding\s*=\s*["']([^"']+)["']""", declaration, re.IGNORECASE)
        if encoding and encoding[1].lower() not in allowed:
            raise ValueError("Unsupported XML encoding")
    return text


def _strip_cdata_sections(text: str) -> str:
    parts: list[str] = []
    pos = 0
    marker = "<![CDATA["
    while True:
        start = text.find(marker, pos)
        if start == -1:
            parts.append(text[pos:])
            break
        end = text.find("]]>", start + len(marker))
        if end == -1:
            parts.append(text[pos:])
            break
        parts.append(text[pos:start])
        pos = end + 3
    return "".join(parts)


def _safe_parse_xml(raw: bytes) -> ET.Element:
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("XML payload exceeds size limit")
    text = _decode_xml_bytes(raw)
    if XXE_FORBIDDEN_TEXT_RE.search(_strip_cdata_sections(text)):
        raise ValueError("Forbidden XML DOCTYPE or ENTITY declaration")

    builder = ET.TreeBuilder()
    parser = expat.ParserCreate(namespace_separator=" ")
    depth = 0
    element_count = 0

    def _forbid(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError("Forbidden XML DTD or ENTITY construct")

    def _convert_name(name: str) -> str:
        if " " in name:
            uri, local = name.rsplit(" ", 1)
            return f"{{{uri}}}{local}"
        return name

    def _start(name: str, attrs: dict[str, str]) -> None:
        nonlocal depth, element_count
        depth += 1
        element_count += 1
        if not element_count % 128:
            check_deadline()
        if depth > MAX_XML_DEPTH:
            raise ValueError("XML nesting depth limit exceeded")
        if element_count > MAX_XML_ELEMENTS:
            raise ValueError("XML element count limit exceeded")
        fixed_attrs = {_convert_name(k): v for k, v in attrs.items()}
        builder.start(_convert_name(name), fixed_attrs)

    def _end(name: str) -> None:
        nonlocal depth
        if depth > 0:
            depth -= 1
        builder.end(_convert_name(name))

    parser.StartDoctypeDeclHandler = _forbid
    parser.EntityDeclHandler = _forbid
    parser.UnparsedEntityDeclHandler = _forbid
    parser.NotationDeclHandler = _forbid
    parser.ExternalEntityRefHandler = _forbid
    parser.StartElementHandler = _start
    parser.EndElementHandler = _end
    parser.CharacterDataHandler = builder.data
    parser.buffer_text = True

    parser.Parse(text, True)
    return builder.close()


class _RssHtmlExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text_parts: list[str] = []
        self.media_candidates: list[dict[str, Any]] = []
        self.quoted_status_ids: list[str] = []
        self._skip_depth = 0
        self._quote_depth = 0
        self._tag_stack: list[tuple[str, bool]] = []
        self._video_poster_stack: list[str | None] = []
        self._anchor: tuple[str, int] | None = None

    def _add_media_candidate(self, candidate: dict[str, Any]) -> None:
        if not self._quote_depth and not self._skip_depth and len(self.media_candidates) < MAX_RSS_MEDIA_CANDIDATES:
            self.media_candidates.append(candidate)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if lower in {"script", "style"}:
            self._skip_depth += 1
            return
        if lower == "br" or lower == "hr":
            self.text_parts.append("\n")
        is_quote = lower == "blockquote" or "quote" in attr_map.get("class", "").lower()
        if lower not in HTML_VOID_TAGS:
            self._tag_stack.append((lower, is_quote))
            if is_quote:
                self._quote_depth += 1
        if lower == "a":
            href = _web_link(attr_map.get("href", ""))
            if href:
                self._anchor = (href, len(self.text_parts))
                if self._quote_depth > 0 and (target := _status_link(href)):
                    self.quoted_status_ids.append(target[1])
        if lower == "img":
            src = attr_map.get("src", "").strip()
            if src:
                self._add_media_candidate(
                    {
                        "url": src,
                        "hint": "photo",
                        "content_type": attr_map.get("type", "").strip().lower(),
                        "alt_text": attr_map.get("alt", "").strip() or None,
                        "width": _as_positive_int(attr_map.get("width")),
                        "height": _as_positive_int(attr_map.get("height")),
                    }
                )
        elif lower == "video":
            poster = attr_map.get("poster", "").strip() or None
            self._video_poster_stack.append(poster)
            src = attr_map.get("src", "").strip()
            if src:
                self._add_media_candidate(
                    {
                        "url": src,
                        "hint": "video",
                        "preview_image_url": poster,
                        "width": _as_positive_int(attr_map.get("width")),
                        "height": _as_positive_int(attr_map.get("height")),
                    }
                )
        elif lower in {"source", "audio"}:
            src = attr_map.get("src", "").strip()
            if src:
                poster = self._video_poster_stack[-1] if self._video_poster_stack else None
                audio = lower == "audio" or (self._tag_stack and self._tag_stack[-1][0] == "audio")
                self._add_media_candidate(
                    {
                        "url": src,
                        "hint": "audio" if audio else "video",
                        "content_type": attr_map.get("type", "").strip().lower(),
                        "preview_image_url": poster,
                    }
                )

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if lower == "a" and self._anchor:
            href, begin = self._anchor
            self._anchor = None
            label = "".join(self.text_parts[begin:]).strip()
            if href not in label and not label.startswith(("@", "#")):
                self.text_parts.append(f" ({href})" if label else href)
        if lower in {"p", "div", "blockquote", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self.text_parts.append("\n")
        if lower == "video" and self._video_poster_stack:
            self._video_poster_stack.pop()
        if lower not in HTML_VOID_TAGS and self._tag_stack:
            search_limit = max(0, len(self._tag_stack) - 16)
            for idx in range(len(self._tag_stack) - 1, search_limit - 1, -1):
                if self._tag_stack[idx][0] == lower:
                    for _, was_quote in self._tag_stack[idx:]:
                        if was_quote and self._quote_depth > 0:
                            self._quote_depth -= 1
                    del self._tag_stack[idx:]
                    break

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self.text_parts.append(data)

    def cleaned_text(self) -> str:
        joined = "".join(self.text_parts).replace("\r\n", "\n").replace("\r", "\n")
        lines = [INLINE_WHITESPACE_RE.sub(" ", line).strip() for line in joined.split("\n")]
        collapsed = EXCESS_NEWLINES_RE.sub("\n\n", "\n".join(lines))
        return collapsed.strip()

    @classmethod
    def from_block(cls, block: ET.Element, *, is_atom: bool) -> "_RssHtmlExtractor":
        parser = cls()
        if len(block):
            # XHTML is already decoded XML. Walking the tree keeps namespace
            # prefixes out of tag names and retains text before/after children.
            def visit(node: ET.Element) -> None:
                if node.text:
                    parser.handle_data(node.text)
                for child in node:
                    tag = _local_tag(child.tag)
                    parser.handle_starttag(tag, [(_local_tag(k), v) for k, v in child.attrib.items()])
                    visit(child)
                    parser.handle_endtag(tag)
                    if child.tail:
                        tail = child.tail.lstrip() if tag in ("br", "hr") else child.tail
                        parser.handle_data(tail)

            visit(block)
        elif is_atom and block.attrib.get("type", "text").lower() in ("text", "text/plain"):
            parser.handle_data((block.text or "")[:MAX_HTML_INPUT_CHARS])
        else:
            parser.feed((block.text or "")[:MAX_HTML_INPUT_CHARS])
            parser.close()
        return parser


class _BaseHttpXProvider:
    _allow_private_ip = False

    def __init__(
        self,
        *,
        timeout_seconds: int = 20,
        observer=None,
        budget=None,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self._timeout_seconds = _validate_timeout(timeout_seconds)
        self._observer = observer
        self._budget = budget
        self._user_agent = _validate_user_agent(user_agent)

    def _check_budget(self) -> None:
        if self._budget is None:
            return
        from apps.platform_policy import PolicyUnavailable, RequestLimitReached

        try:
            self._budget.reserve()
        except RequestLimitReached:
            raise XApiError(429, "local_request_limit", "本地 UTC 日请求上限已达到") from None
        except PolicyUnavailable:
            raise XApiError(None, "local_budget_unavailable", "本地请求预算暂不可用") from None

    def _observe(self, event: str, status: int | None = None) -> None:
        if self._observer:
            try:
                self._observer(event, status)
            except Exception:
                pass

    def _fetch_bytes(self, url: str, *, accept: str, provider_label: str) -> bytes:
        request = Request(
            url,
            headers={
                "Accept": accept,
                "Accept-Encoding": "gzip, identity",
                "User-Agent": self._user_agent,
            },
            method="GET",
        )
        setattr(request, "_relaydesk_allow_private_ip", self._allow_private_ip)
        check_deadline()
        self._check_budget()
        self._observe("attempt")
        effective_timeout = remaining_timeout(min(self._timeout_seconds, 30))
        deadline = time.monotonic() + effective_timeout
        try:
            with urlopen(request, timeout=effective_timeout) as response:
                reader = getattr(response, "read1", None) or response.read
                set_timeout = getattr(response, "set_socket_timeout", None)
                headers = getattr(response, "headers", None)
                encoding = (headers.get("Content-Encoding") or "").strip().lower() if headers else ""
                if encoding in {"", "identity"}:
                    decompressor = None
                elif encoding in {"gzip", "x-gzip"}:
                    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                else:
                    self._observe("invalid_response")
                    raise XApiError(None, "invalid_response", f"{provider_label} 返回了不支持的内容编码")

                raw = bytearray()
                compressed_total = 0
                while True:
                    check_deadline()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError(f"{provider_label} response deadline")
                    if set_timeout is not None:
                        set_timeout(remaining)
                    read_limit = 65536 if decompressor is not None else min(65536, MAX_RESPONSE_BYTES + 1 - len(raw))
                    chunk = reader(read_limit)
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"{provider_label} response deadline")
                    if not chunk:
                        break
                    if decompressor is None:
                        raw.extend(chunk)
                        if len(raw) > MAX_RESPONSE_BYTES:
                            self._observe("invalid_response")
                            raise XApiError(None, "invalid_response", f"{provider_label} 响应超过大小限制")
                    else:
                        compressed_total += len(chunk)
                        if compressed_total > MAX_RESPONSE_BYTES:
                            self._observe("invalid_response")
                            raise XApiError(None, "invalid_response", f"{provider_label} 压缩响应超过大小限制")
                        budget_left = MAX_RESPONSE_BYTES - len(raw)
                        expanded = decompressor.decompress(chunk, budget_left + 1)
                        raw.extend(expanded)
                        if len(raw) > MAX_RESPONSE_BYTES or decompressor.unconsumed_tail:
                            self._observe("invalid_response")
                            raise XApiError(None, "invalid_response", f"{provider_label} 解压响应超过大小限制")
                if decompressor is not None:
                    if not decompressor.eof or decompressor.unused_data:
                        self._observe("invalid_response")
                        raise XApiError(None, "invalid_response", f"{provider_label} gzip 响应不完整或包含多余数据")
                    budget_left = MAX_RESPONSE_BYTES - len(raw)
                    tail = decompressor.flush(budget_left + 1)
                    raw.extend(tail)
                    if len(raw) > MAX_RESPONSE_BYTES:
                        self._observe("invalid_response")
                        raise XApiError(None, "invalid_response", f"{provider_label} 解压响应超过大小限制")
                return bytes(raw)
        except HTTPError as exc:
            self._observe("http_error", exc.code)
            raise _http_error(exc, provider_label) from None
        except zlib.error:
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", f"{provider_label} gzip 响应损坏") from None
        except OperationTimeout:
            raise
        except _BlockedResolution:
            self._observe("network_error")
            log_skip(_LOGGER, "public.resolve", "address_blocked")
            raise XApiError(None, "address_blocked", "采集源域名解析到了不允许访问的地址") from None
        except (URLError, TimeoutError, socket.timeout, http.client.HTTPException, OSError):
            self._observe("network_error")
            raise XApiError(None, "network_unavailable", f"无法连接 {provider_label}") from None
        except XApiError:
            raise


class FxTwitterProvider(_BaseHttpXProvider):
    provider_name = "fxtwitter"
    supports_stream = False
    supports_pagination = True

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_FXTWITTER_BASE_URL,
        timeout_seconds: int = 20,
        observer=None,
        budget=None,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        super().__init__(
            timeout_seconds=timeout_seconds,
            observer=observer,
            budget=budget,
            user_agent=user_agent,
        )
        self._base_url = _validate_fxtwitter_base_url(base_url)

    def _get_json(self, path: str) -> dict[str, Any]:
        raw = self._fetch_bytes(
            f"{self._base_url}{path}",
            accept="application/json",
            provider_label="FxTwitter",
        )
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError, RecursionError):
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", "FxTwitter 返回了无效 JSON") from None
        if not isinstance(payload, dict):
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", "FxTwitter 返回格式无效")
        code = payload.get("code")
        if isinstance(code, int) and not isinstance(code, bool) and code >= 400:
            if code == 404:
                if payload.get("reason") in ("protected", "private", "suspended", "blocked"):
                    raise XApiError(403, "access_denied", "账号受限，无法采集公开内容")
                raise XApiError(404, "not_found", "X 用户不存在")
            if code == 429:
                raise XApiError(429, "rate_limited", "FxTwitter 请求频率受限")
            raise XApiError(code if code <= 599 else None, "http_error", "FxTwitter 返回错误状态")
        return payload

    def lookup_user(self, username: str) -> XUser:
        valid_username = _validate_username(username)
        payload = self._get_json(f"/2/profile/{quote(valid_username, safe='')}")
        user = payload.get("user")
        if not isinstance(user, dict):
            message = payload.get("message")
            if isinstance(message, str) and "not_found" in message.lower().replace(" ", "_"):
                raise XApiError(404, "not_found", "X 用户不存在")
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", "FxTwitter 用户响应缺少 user")

        if user.get("protected") is True:
            raise XApiError(403, "access_denied", "无法采集受保护账号的内容")
        user_id = _as_non_empty_id(user.get("id"))
        resolved_username = user.get("screen_name") or user.get("username")
        raw_name = user.get("name")
        if (
            not user_id
            or not NUMERIC_ID_RE.fullmatch(user_id)
            or not isinstance(resolved_username, str)
            or not X_USERNAME_RE.fullmatch(resolved_username.strip())
            or resolved_username.strip().lower() != valid_username.lower()
        ):
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", "FxTwitter 用户响应字段无效")
        resolved_username = resolved_username.strip()
        display_name = (
            raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else resolved_username
        )[:255]
        avatar_url = _normalize_avatar_url(user.get("avatar_url") or user.get("profile_image_url"))
        return XUser(
            id=user_id,
            username=resolved_username,
            name=display_name,
            profile_image_url=avatar_url,
        )

    def fetch_user_posts(
        self,
        x_user_id: str,
        *,
        username: str | None = None,
        since_id: str | None = None,
        start_time: str | None = None,
        max_pages: int = 3,
        pagination_token: str | None = None,
        return_page: bool = False,
    ) -> list[XPostEnvelope]:
        since_id_int, start_dt = _parse_boundaries(since_id, start_time, max_pages)
        handle, encoded_handle = self._resolve_profile_handle(x_user_id, username)
        if pagination_token is not None and not self._valid_cursor(pagination_token):
            raise ValueError("无效的时间线分页标记")

        envelopes: list[XPostEnvelope] = []
        seen_ids: set[str] = set()
        seen_cursors = {pagination_token} if pagination_token else set()
        cursor = pagination_token
        for _ in range(1 if return_page else max_pages):
            check_deadline()
            query = {"with_replies": "1"}
            if cursor:
                query["cursor"] = cursor
            payload = self._get_json(f"/2/profile/{encoded_handle}/statuses?{urlencode(query)}")
            raw_items = self._extract_timeline_items(payload)
            reached_boundary = False
            for item, in_thread in raw_items:
                check_deadline()
                post_id = _numeric_id(item.get("id")) if isinstance(item, dict) else None
                if not post_id or not isinstance(item, dict):
                    log_skip(_LOGGER, "fx.item", "invalid_post", source_id=x_user_id)
                    continue
                if post_id in seen_ids:
                    continue
                if not self._belongs_to_source(item, x_user_id=x_user_id, expected_handle=handle):
                    log_skip(_LOGGER, "fx.item", "unverified_author", source_id=x_user_id, post_id=post_id)
                    continue
                # Thread members and pinned rows are context, not chronological
                # positions. An old original can represent a fresh repost only
                # when the source has a standalone repost in the timeline.
                context = in_thread or item.get("pinned") or item.get("is_pinned") or item.get("pinned_tweet")
                old_id = since_id_int is not None and int(post_id) <= since_id_int
                try:
                    if old_id and (context or _reposter(item) is None):
                        if not context and not self._is_repost(item):
                            reached_boundary = True
                        continue
                    created_dt = self._parse_tweet_created_at(item)
                    if created_dt is None:
                        raise ValueError("Missing post timestamp")
                    if start_dt is not None and created_dt < start_dt:
                        if not context and not self._is_repost(item):
                            reached_boundary = True
                        continue
                    envelope = self._tweet_to_envelope(
                        item, post_id=post_id, created_dt=created_dt, x_user_id=x_user_id,
                    )
                    if old_id and not envelope.data.get("repost_uses_original_id"):
                        continue
                    # A newer post after an earlier one invalidates a provisional
                    # boundary, including an unmarked pinned first post.
                    if not old_id:
                        reached_boundary = False
                except OperationTimeout:
                    raise
                except (ValueError, OverflowError, TypeError, KeyError, IndexError, RecursionError):
                    log_skip(_LOGGER, "fx.item", "invalid_post", source_id=x_user_id, post_id=post_id)
                    continue
                seen_ids.add(post_id)
                envelopes.append(envelope)

            cursor_obj = payload.get("cursor")
            if reached_boundary or cursor_obj is None:
                return XPostPage(envelopes)
            next_cursor = cursor_obj.get("bottom") if isinstance(cursor_obj, dict) else False
            if next_cursor is None or next_cursor == "":
                return XPostPage(envelopes)
            if not self._valid_cursor(next_cursor) or next_cursor in seen_cursors:
                log_skip(_LOGGER, "fx.timeline", "invalid_cursor", source_id=x_user_id)
                return XPostPage(envelopes, truncated=True)
            cursor = next_cursor
            seen_cursors.add(cursor)

        if not return_page:
            log_skip(_LOGGER, "fx.timeline", "page_limit", source_id=x_user_id)
        return XPostPage(envelopes, next_token=cursor, truncated=not return_page)

    @staticmethod
    def _valid_cursor(value: Any) -> bool:
        return isinstance(value, str) and 0 < len(value) <= MAX_CURSOR_LENGTH and not _has_unsafe_chars(value)

    @staticmethod
    def _resolve_profile_handle(x_user_id: str, username: str | None) -> tuple[str | None, str]:
        handle = _validate_source(x_user_id, username)
        if handle:
            return handle.lower(), quote(handle, safe="")
        return None, quote(f"id:{x_user_id}", safe=":")

    def _extract_timeline_items(self, payload: dict[str, Any]) -> list[tuple[Any, bool]]:
        """Pair each post with its thread membership without altering upstream data."""
        for key in ("statuses", "results", "tweets"):
            if key in payload:
                value = payload.get(key)
                if isinstance(value, list):
                    items = []
                    for row in value:
                        if isinstance(row, dict) and row.get("type") == "thread":
                            members = row.get("statuses")
                            if isinstance(members, list):
                                items.extend((member, True) for member in members)
                            else:
                                log_skip(_LOGGER, "fx.item", "invalid_thread")
                        else:
                            items.append((row, False))
                    return items
                self._observe("invalid_response")
                raise XApiError(None, "invalid_response", "FxTwitter 时间线响应列表字段无效")
        self._observe("invalid_response")
        raise XApiError(None, "invalid_response", "FxTwitter 时间线响应缺少推文列表")

    @staticmethod
    def _actor_matches_source(actor: Any, *, x_user_id: str, expected_handle: str | None) -> bool:
        if not isinstance(actor, dict) or actor.get("protected") is True:
            return False
        actor_id = _numeric_id(actor.get("id"))
        actor_name = _actor_name(actor)
        if actor.get("id") is not None and not actor_id:
            return False
        if expected_handle and (actor.get("screen_name") or actor.get("username")):
            if not actor_name or actor_name.lower() != expected_handle:
                return False
        if not x_user_id.startswith("rss:") and actor_id is not None:
            return actor_id == x_user_id
        return bool(expected_handle and actor_name and actor_name.lower() == expected_handle)

    @classmethod
    def _belongs_to_source(cls, item: dict[str, Any], *, x_user_id: str, expected_handle: str | None) -> bool:
        if _unavailable(item):
            return False
        actors = [item[k] for k in ("reposted_by", "retweeted_by") if item.get(k) is not None]
        return all(
            cls._actor_matches_source(actor, x_user_id=x_user_id, expected_handle=expected_handle)
            for actor in actors or [item.get("author")]
        )

    @staticmethod
    def _parse_tweet_created_at(item: dict[str, Any]) -> datetime | None:
        ts = item.get("created_timestamp")
        if ts is not None:
            parsed = _parse_datetime(ts)
            if parsed is not None:
                return parsed
        return _parse_datetime(item.get("created_at"))

    @classmethod
    def _is_repost(cls, item: dict[str, Any]) -> bool:
        refs = cls._extract_referenced_tweets(item, cls._extract_tweet_text(item))
        return any(ref["type"] == "retweeted" for ref in refs)

    @staticmethod
    def _extract_tweet_text(item: dict[str, Any]) -> str:
        plain = item.get("text") if isinstance(item.get("text"), str) else ""
        raw_obj = item.get("raw_text")
        raw_text = ""
        if isinstance(raw_obj, dict) and isinstance(raw_obj.get("text"), str):
            raw_text = raw_obj["text"]
        elif isinstance(raw_obj, str):
            raw_text = raw_obj
        note_obj = item.get("note_tweet")
        note_text = note_obj.get("text") if isinstance(note_obj, dict) and isinstance(note_obj.get("text"), str) else ""

        chosen = plain
        if raw_text:
            if not chosen or len(_strip_tco(raw_text).strip()) > len(_strip_tco(chosen).strip()) or raw_text == chosen:
                chosen = raw_text
        if note_text and len(_strip_tco(note_text).strip()) >= len(_strip_tco(chosen).strip()):
            chosen = note_text
        full = _clean_text(item.get("full_text"))
        if len(_strip_tco(full).strip()) > len(_strip_tco(chosen).strip()):
            chosen = full
        return _clean_text(chosen)

    @staticmethod
    def _extract_referenced_tweets(item: dict[str, Any], text: str) -> list[dict[str, str]]:
        refs: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def _add(ref_type: str, ref_id: Any) -> None:
            resolved_id = _numeric_id(ref_id) or "unknown"
            key = (ref_type, resolved_id)
            if key not in seen:
                seen.add(key)
                refs.append({"type": ref_type, "id": resolved_id})

        existing = item.get("referenced_tweets")
        if isinstance(existing, list):
            for ref in existing:
                if isinstance(ref, dict) and ref.get("type") in ("replied_to", "quoted", "retweeted"):
                    _add(ref["type"], ref.get("id"))

        replying_to = item.get("replying_to")
        reply_id = (
            item.get("replying_to_status")
            or (replying_to.get("status") if isinstance(replying_to, dict) else None)
            or item.get("in_reply_to_status_id_str")
            or item.get("in_reply_to_status_id")
        )
        if reply_id:
            _add("replied_to", reply_id.get("id") if isinstance(reply_id, dict) else reply_id)
        elif _actor_name(replying_to):
            _add("replied_to", "unknown")

        quote = item.get("quote") or item.get("quoted_status") or item.get("quoted_tweet")
        if isinstance(quote, dict):
            _add("quoted", quote.get("id"))
        elif item.get("quoted_status_id_str") or item.get("quoted_status_id"):
            _add("quoted", item.get("quoted_status_id_str") or item.get("quoted_status_id"))

        retweet = item.get("retweet") or item.get("retweeted_status") or item.get("retweeted_tweet")
        if isinstance(retweet, dict):
            _add("retweeted", retweet.get("id"))
        elif (
            retweet is True
            or item.get("is_retweet") is True
            or item.get("retweeted_status_id")
            or isinstance(_reposter(item), dict)
        ):
            _add("retweeted", item.get("retweeted_status_id") or item.get("id"))
        elif not any(r["type"] == "retweeted" for r in refs) and FX_RT_PREFIX_RE.match(text[:64]):
            _add("retweeted", "unknown")

        return refs

    @staticmethod
    def _select_playable_url(media_item: dict[str, Any], *, allow_gif: bool = False) -> str | None:
        """Prefer the highest bitrate MP4. A native GIF ranks below any MP4."""
        candidates: list[tuple[int, str]] = []
        for container_key in ("formats", "variants"):
            entries = media_item.get(container_key)
            if not isinstance(entries, list):
                continue
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                url = _normalize_twimg_media_url(entry.get("url"))
                if not url:
                    continue
                content_type = str(entry.get("content_type") or entry.get("mime_type") or "").lower()
                container = str(entry.get("container") or "").lower()
                lower_path = urlsplit(url).path.lower()
                if ".m3u8" in lower_path or "mpegurl" in content_type or container == "m3u8":
                    continue
                if content_type == "video/mp4" or container == "mp4" or lower_path.endswith(".mp4"):
                    raw_bitrate = entry.get("bitrate") if "bitrate" in entry else entry.get("bit_rate")
                    bitrate = _as_positive_int(raw_bitrate) or 0
                    candidates.append((bitrate, url))
                elif allow_gif and (_is_gif_type(content_type) or container == "gif" or _is_gif_url(url)):
                    candidates.append((-1, url))

        direct_url = _normalize_twimg_media_url(media_item.get("url"))
        if direct_url:
            lower_path = urlsplit(direct_url).path.lower()
            content_type = _clean_text(media_item.get("content_type") or media_item.get("mime_type")).lower()
            container = _clean_text(media_item.get("container")).lower()
            if ".m3u8" not in lower_path and "mpegurl" not in content_type and container != "m3u8":
                if lower_path.endswith(".mp4"):
                    candidates.append((0, direct_url))
                elif allow_gif and (_is_gif_type(content_type) or container == "gif" or _is_gif_url(direct_url)):
                    candidates.append((-1, direct_url))

        if not candidates:
            return None
        return max(candidates, key=lambda pair: pair[0])[1]

    @staticmethod
    def _article_media(article: Any) -> list[dict[str, Any]]:
        if not isinstance(article, dict):
            return []
        entities = article.get("media_entities")
        candidates = [article.get("cover_media")]
        if isinstance(entities, list):
            candidates.extend(entities)
        media = []
        for entity in candidates:
            if not isinstance(entity, dict):
                continue
            info = entity.get("media_info")
            if not isinstance(info, dict):
                media.append(entity)
                continue
            data = {"media_key": entity.get("media_key"), "id": entity.get("media_id")}
            video = info.get("video_info")
            if isinstance(video, dict):
                data.update(
                    type=info.get("type") or "video",
                    variants=video.get("variants"),
                    preview_image_url=info.get("media_url_https"),
                    alt_text=info.get("ext_alt_text"),
                )
            else:
                data.update(
                    type="photo", url=info.get("original_img_url"),
                    width=info.get("original_img_width"), height=info.get("original_img_height"),
                )
            media.append(data)
        return media

    def _extract_media(self, item: dict[str, Any], *, post_id: str) -> tuple[list[str], list[dict[str, Any]], bool]:
        media_block = item.get("media")
        raw_media: list[Any] = []
        unsupported = False
        if isinstance(media_block, dict):
            unsupported = any(media_block.get(kind) for kind in ("audio", "voice", "broadcast"))
            all_items = media_block.get("all")
            if isinstance(all_items, list) and all_items:
                raw_media = list(all_items)
            elif all_items:
                unsupported = True
            for field, kind in (("photos", "photo"), ("videos", "video"), ("gifs", "gif")):
                entries = media_block.get(field)
                if isinstance(entries, list):
                    raw_media.extend({"type": kind, **entry} if isinstance(entry, dict) else entry for entry in entries)
                elif entries:
                    unsupported = True
        elif isinstance(media_block, list):
            raw_media = list(media_block)
        elif media_block:
            unsupported = True
        raw_media.extend(self._article_media(item.get("article")))
        card = item.get("card")
        if isinstance(card, dict) and isinstance(card.get("image"), dict):
            image = card["image"]
            raw_media.append({**image, "type": "photo", "alt_text": image.get("alt")})

        media_keys: list[str] = []
        includes_media: list[dict[str, Any]] = []
        used_keys: set[str] = set()
        seen_urls: set[str] = set()
        seen_ids: set[str] = set()

        for idx, entry in enumerate(raw_media):
            check_deadline()
            if not isinstance(entry, dict):
                unsupported = True
                continue
            raw_type = _clean_text(entry.get("type")).strip().lower()
            direct = _normalize_twimg_media_url(entry.get("url"))
            if raw_type in {"", "photo", "image"} and direct:
                if _is_gif_url(direct) or _is_gif_type(entry.get("content_type") or entry.get("mime_type")):
                    raw_type = "gif"
                elif not raw_type:
                    parsed = urlsplit(direct)
                    if "/tweet_video/" in parsed.path:
                        raw_type = "gif"
                    else:
                        raw_type = "video" if parsed.hostname == "video.twimg.com" else "photo"
            if raw_type in {"photo", "image"}:
                media_type = "photo"
                prefix = "3"
                url = direct
            elif raw_type in {"gif", "animated_gif"}:
                media_type = "animated_gif"
                prefix = "16"
                url = self._select_playable_url(entry, allow_gif=True)
            elif raw_type == "video":
                media_type = "video"
                prefix = "7"
                url = self._select_playable_url(entry)
            else:
                unsupported = True
                continue

            entry_id = _numeric_id(entry.get("id"))
            if url in seen_urls or (entry_id and entry_id in seen_ids) or (direct and direct in seen_urls):
                continue
            if not url:
                unsupported = True
                continue
            seen_urls.add(url)
            if direct:
                seen_urls.add(direct)
            if entry_id:
                seen_ids.add(entry_id)

            raw_key = entry.get("media_key")
            if isinstance(raw_key, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", raw_key):
                media_key = raw_key
            else:
                media_key = f"{prefix}_{entry_id}" if entry_id else f"{prefix}_{post_id}_{idx}"
            if media_key in used_keys:
                serial = idx
                while media_key in used_keys:
                    serial += 1
                    media_key = f"{prefix}_{post_id}_{serial}"
            used_keys.add(media_key)

            preview = _normalize_twimg_media_url(entry.get("preview_image_url") or entry.get("thumbnail_url"))
            alt_text = entry.get("alt_text") if isinstance(entry.get("alt_text"), str) else entry.get("altText")
            normalized_alt = _clean_text(alt_text).strip() or None

            media_record: dict[str, Any] = {
                "media_key": media_key,
                "type": media_type,
                "url": url,
            }
            if preview:
                media_record["preview_image_url"] = preview
            width = _as_positive_int(entry.get("width"))
            height = _as_positive_int(entry.get("height"))
            if width is not None:
                media_record["width"] = width
            if height is not None:
                media_record["height"] = height
            if normalized_alt is not None:
                media_record["alt_text"] = normalized_alt

            media_keys.append(media_key)
            includes_media.append(media_record)
            if len(media_keys) >= MAX_RSS_MEDIA_CANDIDATES:
                break

        return media_keys, includes_media, unsupported

    @staticmethod
    def _extract_media_short_url_entities(
        item: dict[str, Any],
        *,
        text: str,
        media_keys: list[str],
    ) -> list[dict[str, str]]:
        entities: dict[str, dict[str, str]] = {}
        short_urls = set(TCO_URL_RE.findall(text))

        def add(entry: dict[str, Any], *, facet: bool = False) -> None:
            short = (entry.get("original") if facet else None) or entry.get("url")
            if not isinstance(short, str) or short not in short_urls:
                return
            result = entities.setdefault(short, {"url": short})
            if facet and entry.get("type") == "media" and media_keys:
                result["media_key"] = media_keys[0]
            elif entry.get("media_key") in media_keys:
                result["media_key"] = entry["media_key"]
            expanded = _web_link(entry.get("replacement") if facet else entry.get("expanded_url"))
            if expanded:
                result["expanded_url"] = expanded
            for key in ("title", "description"):
                if value := _clean_text(entry.get(key)):
                    result[key] = value

        raw_obj = item.get("raw_text")
        facets = raw_obj.get("facets") if isinstance(raw_obj, dict) else None
        if isinstance(facets, list):
            for facet in facets:
                if isinstance(facet, dict) and facet.get("type") in ("url", "media"):
                    add(facet, facet=True)

        for block in (item, item.get("note_tweet")):
            existing = block.get("entities") if isinstance(block, dict) else None
            urls = existing.get("urls") if isinstance(existing, dict) else None
            if isinstance(urls, list):
                for url in urls:
                    if isinstance(url, dict):
                        add(url)
        return list(entities.values())

    def _tweet_to_envelope(
        self,
        item: dict[str, Any],
        *,
        post_id: str,
        created_dt: datetime,
        x_user_id: str,
    ) -> XPostEnvelope:
        includes: dict[str, list[dict[str, Any]]] = {}
        visited_ids: set[str] = set()
        users: dict[str, str] = {}
        media_ids: set[str] = set()

        def convert(post: dict[str, Any], current_id: str, depth: int) -> dict[str, Any]:
            check_deadline()
            visited_ids.add(current_id)
            author = post.get("author")
            reposter = _reposter(post)
            actor = reposter if reposter is not None else author
            author_id = _numeric_id(actor.get("id")) if isinstance(actor, dict) else None
            if depth == 0:
                # Source was checked against the reposter (or original author)
                # before conversion. Preserve RSS identity for the ingestor.
                author_id = x_user_id
            data: dict[str, Any] = {"id": current_id, "text": self._extract_tweet_text(post)}
            if author_id:
                data["author_id"] = author_id
                if name := _actor_name(actor):
                    users.setdefault(author_id, name)
            elif name := _actor_name(actor):
                data["username"] = name
            if reposter is not None and (original := _actor_name(author)):
                data["retweeted_from"] = original
            if name := _actor_name(post.get("replying_to")):
                data["replying_to"] = name
            if conversation_id := _numeric_id(post.get("conversation_id")):
                data["conversation_id"] = conversation_id
            if community_id := _numeric_id(post.get("community_id")):
                data["community_id"] = community_id
            note = post.get("community_note")
            if isinstance(note, dict) and isinstance(note.get("text"), str):
                data["community_note"] = {"text": note["text"]}
            if post.get("protected") is True or (isinstance(author, dict) and author.get("withheld")):
                data["withheld"] = True
            for flag in ("paid_partnership", "subscribers_only", "is_subscriber_only", "super_followers_only"):
                if post.get(flag) is True:
                    data[flag] = True
            if _fx_restricted_attachment(post):
                data["withheld"] = True
            if isinstance(post.get("article"), dict) and post["article"]:
                data["article"] = _fx_article(post)
            if isinstance(post.get("poll"), dict) and post["poll"]:
                data["poll"] = _fx_poll(post) or {"options": []}
            uri = post.get("card_uri")
            if isinstance(uri, str) and (re.fullmatch(r"card://[A-Za-z0-9_-]{1,128}", uri) or _web_link(uri)):
                data["card_uri"] = uri
            if card := _fx_card(post):
                data["card"] = card
            elif ((isinstance(post.get("card"), dict) and post["card"] and "card_uri" not in data)
                  or (isinstance(post.get("media"), dict) and post["media"].get("external"))):
                data["unsupported_media"] = True
            if post.get("possibly_sensitive") is True:
                data["possibly_sensitive"] = True
            retweet = post.get("retweet") or post.get("retweeted_status") or post.get("retweeted_tweet")
            if isinstance(retweet, dict) and _unavailable(retweet):
                data["withheld"] = True
            edits = post.get("edit_history_tweet_ids")
            if isinstance(edits, list):
                data["edit_history_tweet_ids"] = [v for edit in edits if (v := _numeric_id(edit))]
            refs = self._extract_referenced_tweets(post, data["text"])
            if refs:
                data["referenced_tweets"] = refs
                if reposter is not None and {r["id"] for r in refs if r["type"] == "retweeted"} == {current_id}:
                    data["repost_uses_original_id"] = True
            keys, media, unsupported = self._extract_media(post, post_id=current_id)
            if unsupported:
                data["unsupported_media"] = True
            if media:
                # Nested attachments belong to the cited post only. Do not let
                # an upstream media_key collision overwrite the outer one.
                for idx, record in enumerate(media):
                    if keys[idx] in media_ids:
                        serial = len(media_ids)
                        while (key := f"fx_{current_id}_{serial}") in media_ids:
                            serial += 1
                        keys[idx] = record["media_key"] = key
                    media_ids.add(keys[idx])
                includes.setdefault("media", []).extend(media)
                data["attachments"] = {"media_keys": keys}
            urls = self._extract_media_short_url_entities(post, text=data["text"], media_keys=keys)
            if urls:
                data["entities"] = {"urls": urls}
            if depth < 3:
                reply = post.get("replying_to")
                for nested in (
                    retweet,
                    post.get("quote") or post.get("quoted_status") or post.get("quoted_tweet"),
                    post.get("replying_to_status") or (reply.get("status") if isinstance(reply, dict) else None),
                ):
                    if not isinstance(nested, dict) or _unavailable(nested):
                        continue
                    nested_id = _numeric_id(nested.get("id"))
                    if not nested_id or nested_id in visited_ids:
                        continue
                    child = convert(nested, nested_id, depth + 1)
                    includes.setdefault("tweets", []).append(child)
            return data

        data = convert(item, post_id, 0)
        data["created_at"] = _format_utc_iso(created_dt)
        if users:
            includes["users"] = [{"id": user_id, "username": name} for user_id, name in users.items()]
        return XPostEnvelope(data=data, includes=includes)


class RssXProvider(_BaseHttpXProvider):
    provider_name = "rss"
    supports_stream = False
    _allow_private_ip = True

    def __init__(
        self,
        *,
        url_template: str,
        timeout_seconds: int = 20,
        observer=None,
        budget=None,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        super().__init__(
            timeout_seconds=timeout_seconds,
            observer=observer,
            budget=budget,
            user_agent=user_agent,
        )
        template, scheme, netloc = _validate_rss_url_template(url_template)
        self._url_template = template
        self._expected_scheme = scheme
        self._expected_netloc = netloc
        self._feed_host = urlsplit(template).hostname

    def _build_feed_url(self, username: str) -> str:
        valid_username = _validate_username(username)
        url = self._url_template.replace("{username}", valid_username)
        parsed = urlsplit(url)
        if parsed.scheme != self._expected_scheme or parsed.netloc != self._expected_netloc:
            raise ValueError("Resolved RSS URL altered scheme or host")
        return url

    def _fetch_feed_root(self, username: str) -> ET.Element:
        url = self._build_feed_url(username)
        raw = self._fetch_bytes(
            url,
            accept="application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.1",
            provider_label="RSS",
        )
        try:
            root = _safe_parse_xml(raw)
        except (expat.ExpatError, UnicodeDecodeError, ValueError, LookupError, RecursionError):
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", "RSS XML 响应无效或包含禁止的实体声明") from None

        tag = _local_tag(root.tag)
        if tag == "rss":
            channel = next((child for child in root if _local_tag(child.tag) == "channel"), None)
            if channel is None:
                self._observe("invalid_response")
                raise XApiError(None, "invalid_response", "RSS 2.0 响应缺少 channel")
            return root
        if tag == "feed":
            return root
        self._observe("invalid_response")
        raise XApiError(None, "invalid_response", "响应不是有效的 RSS 2.0 或 Atom Feed")

    def _feed_matches(self, root: ET.Element, username: str) -> bool:
        """Require an explicit channel identity or a matching status permalink."""
        channel = root if _local_tag(root.tag) == "feed" else next(
            child for child in root if _local_tag(child.tag) == "channel"
        )
        handles = set()
        own_post = False
        for field in channel:
            check_deadline()
            tag = _local_tag(field.tag)
            if tag in ("item", "entry"):
                if not own_post:
                    for child in field:
                        if _local_tag(child.tag) not in ("link", "guid", "id"):
                            continue
                        if child.attrib.get("rel", "alternate").lower() != "alternate":
                            continue
                        url = (child.attrib.get("href") or child.text or "").strip()
                        target = _status_link(url, self._feed_host)
                        if target and target[0] == username:
                            own_post = True
                            break
            elif tag == "title":
                match = re.search(r"(?:^|[\s(/])@([A-Za-z0-9_]{1,15})(?=[\s)/]|$)", field.text or "")
                if match:
                    handles.add(match[1].lower())
            elif tag == "link" and field.attrib.get("rel", "alternate").lower() == "alternate":
                href = (field.attrib.get("href") or field.text or "").strip()
                if _web_link(href):
                    parsed = urlsplit(href)
                    name = parsed.path.strip("/")
                    if parsed.hostname in STATUS_HOSTS and X_USERNAME_RE.fullmatch(name):
                        handles.add(name.lower())
        if handles - {username}:
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", "RSS 频道与请求的 X 用户名不符")
        return own_post or username in handles

    def lookup_user(self, username: str) -> XUser:
        valid_username = _validate_username(username)
        root = self._fetch_feed_root(valid_username)
        normalized_username = valid_username.lower()
        if not self._feed_matches(root, normalized_username):
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", "RSS 频道缺少可核实的 X 账号或帖子链接")
        root_tag = _local_tag(root.tag)

        title = ""
        avatar_candidate: str | None = None

        if root_tag == "rss":
            channel = next(child for child in root if _local_tag(child.tag) == "channel")
            for child in channel:
                child_tag = _local_tag(child.tag)
                if child_tag == "title" and not title and child.text:
                    title = child.text.strip()
                elif child_tag == "image":
                    if child.attrib.get("href") and not avatar_candidate:
                        avatar_candidate = child.attrib.get("href")
                    for img_child in child:
                        if _local_tag(img_child.tag) == "url" and img_child.text and not avatar_candidate:
                            avatar_candidate = img_child.text.strip()
                elif child_tag in {"icon", "logo"} and child.text and not avatar_candidate:
                    avatar_candidate = child.text.strip()
        else:
            for child in root:
                child_tag = _local_tag(child.tag)
                if child_tag == "title" and not title and child.text:
                    title = child.text.strip()
                elif child_tag in {"icon", "logo"} and child.text and not avatar_candidate:
                    avatar_candidate = child.text.strip()

        display_name = (html.unescape(title).strip() or normalized_username)[:255]
        return XUser(
            id=f"rss:{normalized_username}",
            username=normalized_username,
            name=display_name,
            profile_image_url=_normalize_avatar_url(avatar_candidate),
        )

    def fetch_user_posts(
        self,
        x_user_id: str,
        *,
        username: str | None = None,
        since_id: str | None = None,
        start_time: str | None = None,
        max_pages: int = 3,
    ) -> list[XPostEnvelope]:
        since_id_int, start_dt = _parse_boundaries(since_id, start_time, max_pages)
        resolved_username = self._resolve_username(x_user_id, username)
        root = self._fetch_feed_root(resolved_username)
        verified_feed = self._feed_matches(root, resolved_username.lower())

        root_tag = _local_tag(root.tag)
        if root_tag == "rss":
            channel = next(child for child in root if _local_tag(child.tag) == "channel")
            entries = [child for child in channel if _local_tag(child.tag) == "item"]
        else:
            entries = [child for child in root if _local_tag(child.tag) == "entry"]

        envelopes: dict[str, XPostEnvelope] = {}
        boundary = since_id_int in (None, 0) and start_dt is None
        for entry in entries:
            check_deadline()
            try:
                envelope = self._entry_to_envelope(
                    entry,
                    is_atom=(root_tag == "feed"),
                    author_id=x_user_id,
                    expected_username=resolved_username.lower(),
                    verified_feed=verified_feed,
                    feed_host=self._feed_host,
                )
            except OperationTimeout:
                raise
            except (AssertionError, ValueError, OverflowError, TypeError, LookupError, RecursionError):
                envelope = None
            if envelope is None:
                log_skip(_LOGGER, "rss.item", "invalid_post", source_id=x_user_id)
                continue
            post_id = envelope.data["id"]
            created = _parse_datetime(envelope.data["created_at"])
            if not created:
                log_skip(_LOGGER, "rss.item", "invalid_date", source_id=x_user_id, post_id=post_id)
                continue
            if ((since_id_int is not None and int(post_id) <= since_id_int
                 and not envelope.data.get("repost_uses_original_id"))
                    or (start_dt is not None and created < start_dt)):
                if not any(ref["type"] == "retweeted" for ref in envelope.data.get("referenced_tweets", [])):
                    boundary = True
                continue
            # A duplicate can carry a restriction missing from the first copy.
            if post_id not in envelopes or envelope.data.get("withheld"):
                envelopes[post_id] = envelope

        gap = bool(envelopes) and not boundary
        if gap:
            log_skip(_LOGGER, "rss.feed", "unconfirmed_boundary", source_id=x_user_id)
        return XPostPage(envelopes.values(), truncated=gap)

    @staticmethod
    def _resolve_username(x_user_id: str, username: str | None) -> str:
        if handle := _validate_source(x_user_id, username):
            return handle
        raise ValueError("RssXProvider requires a valid username")

    @staticmethod
    def _entry_to_envelope(
        entry: ET.Element,
        *,
        is_atom: bool,
        author_id: str,
        expected_username: str,
        verified_feed: bool,
        feed_host: str | None,
    ) -> XPostEnvelope | None:
        id_candidates: list[str] = []
        date_candidates: dict[str, str] = {}
        author_handles: set[str] = set()
        parent_post: tuple[str | None, str] | None = None
        title_text = ""
        html_blocks_by_priority: dict[str, ET.Element] = {}
        xml_media_candidates: list[dict[str, Any]] = []
        thumbnails: list[str] = []

        def _collect_mrss(elem: ET.Element) -> None:
            sub_tag = _local_tag(elem.tag)
            if sub_tag == "content" and elem.attrib.get("url"):
                xml_media_candidates.append(
                    {
                        "url": elem.attrib["url"].strip(),
                        "content_type": (elem.attrib.get("type") or "").strip().lower(),
                        "medium": (elem.attrib.get("medium") or "").strip().lower(),
                        "width": _as_positive_int(elem.attrib.get("width")),
                        "height": _as_positive_int(elem.attrib.get("height")),
                    }
                )
            elif sub_tag == "thumbnail" and elem.attrib.get("url"):
                normalized_thumb = _normalize_twimg_media_url(elem.attrib["url"])
                if normalized_thumb:
                    thumbnails.append(normalized_thumb)
            elif sub_tag == "group":
                for nested in elem:
                    _collect_mrss(nested)

        for child in entry:
            tag = _local_tag(child.tag)
            text_val = (child.text or "").strip()
            if tag == "link":
                href = (child.attrib.get("href") or "").strip()
                rel = (child.attrib.get("rel") or "alternate").strip().lower()
                if is_atom and rel == "enclosure" and href:
                    xml_media_candidates.append(
                        {
                            "url": href,
                            "content_type": (child.attrib.get("type") or "").strip().lower(),
                        }
                    )
                elif rel == "alternate":
                    if href:
                        id_candidates.append(href)
                    if text_val:
                        id_candidates.append(text_val)
            elif tag in {"guid", "id"} and text_val:
                id_candidates.append(text_val)
            elif tag == "in-reply-to":
                parent_post = _status_link(child.attrib.get("href") or child.attrib.get("ref") or "", feed_host)
            elif tag in {"author", "creator"}:
                for name in [text_val, *((n.text or "").strip() for n in child if _local_tag(n.tag) == "name")]:
                    if name.startswith("@") and X_USERNAME_RE.fullmatch(name[1:]):
                        author_handles.add(name[1:].lower())
            elif tag in {"pubdate", "published", "updated", "date"} and text_val:
                date_candidates[tag] = text_val
            elif tag == "title" and text_val:
                title_text = html.unescape(text_val).strip()
            elif tag == "enclosure":
                url = (child.attrib.get("url") or "").strip()
                if url:
                    xml_media_candidates.append(
                        {
                            "url": url,
                            "content_type": (child.attrib.get("type") or "").strip().lower(),
                        }
                    )
            elif tag in {"thumbnail", "group"} or (tag == "content" and child.attrib.get("url")):
                _collect_mrss(child)
            elif tag in {"encoded", "content", "description", "summary"}:
                if text_val or len(child):
                    html_blocks_by_priority.setdefault(tag, child)

        targets = []
        for candidate in id_candidates:
            parsed_target = _status_link(candidate, feed_host)
            if parsed_target:
                targets.append(parsed_target)
            elif "/status/" in candidate or "/statuses/" in candidate:
                return None
        post_ids = {post_id for _, post_id in targets}
        handles = {name for name, _ in targets if name}
        if len(post_ids) != 1 or len(handles) > 1:
            return None
        post_id = post_ids.pop()
        link_handle = next(iter(handles), None)
        if not link_handle and not verified_feed and author_handles != {expected_username}:
            return None

        created_dt = None
        for tag in ("published", "pubdate", "date", "updated"):
            if tag in date_candidates and (created_dt := _parse_datetime(date_candidates[tag])):
                break
        if not created_dt:
            return None

        clean_text = ""
        all_candidates = []
        quoted_ids = []
        for key in ("encoded", "content", "description", "summary"):
            block = html_blocks_by_priority.get(key)
            if block is None:
                continue
            extractor = _RssHtmlExtractor.from_block(block, is_atom=is_atom)
            body = extractor.cleaned_text()
            if not clean_text or body.startswith(clean_text):
                clean_text = body
            all_candidates.extend(extractor.media_candidates)
            quoted_ids.extend(extractor.quoted_status_ids)
        clean_text = clean_text or title_text

        referenced_tweets: list[dict[str, str]] = []
        ref_seen: set[str] = set()
        for probe in (title_text, clean_text):
            if not probe:
                continue
            head = probe[:128]
            if "retweeted" not in ref_seen and RT_PREFIX_RE.match(head):
                referenced_tweets.append({"type": "retweeted", "id": "rss_retweet"})
                ref_seen.add("retweeted")
            if "replied_to" not in ref_seen and "retweeted" not in ref_seen and REPLY_PREFIX_RE.match(head):
                referenced_tweets.append({"type": "replied_to", "id": "rss_reply"})
                ref_seen.add("replied_to")
        for quoted_id in quoted_ids:
            if quoted_id != post_id and "quoted" not in ref_seen:
                referenced_tweets.append({"type": "quoted", "id": quoted_id})
                ref_seen.add("quoted")

        reposters = {
            match[1].lower()
            for text in (title_text, clean_text)
            if (match := RETWEETER_RE.match(text[:128]))
        }
        if reposters - {expected_username}:
            return None
        if link_handle and link_handle != expected_username and expected_username not in reposters:
            return None
        if author_handles - {expected_username, link_handle}:
            return None

        data: dict[str, Any] = {
            "id": post_id,
            "author_id": author_id,
            "text": clean_text.replace("\x00", ""),
            "created_at": _format_utc_iso(created_dt),
        }
        if reposters and link_handle and link_handle != expected_username:
            data["retweeted_from"] = link_handle
            data["repost_uses_original_id"] = True
            referenced_tweets = [ref for ref in referenced_tweets if ref["type"] != "retweeted"]
            referenced_tweets.append({"type": "retweeted", "id": post_id})
        if parent_post:
            referenced_tweets = [ref for ref in referenced_tweets if ref["type"] != "replied_to"]
            referenced_tweets.append({"type": "replied_to", "id": parent_post[1]})
            if parent_post[0]:
                data["replying_to"] = parent_post[0]
        if referenced_tweets:
            data["referenced_tweets"] = referenced_tweets
        if _rss_restricted(entry):
            # Keep verified identity and repost routing for redaction of existing rows.
            data.update(text="", withheld=True)
            return XPostEnvelope(data=data, includes={})

        all_candidates.extend(xml_media_candidates)
        media_keys, includes_media = RssXProvider._build_media(
            all_candidates,
            thumbnails=thumbnails,
            post_id=post_id,
        )
        if media_keys:
            data["attachments"] = {"media_keys": media_keys}
        elif any(_normalize_twimg_media_url(item.get("url")) for item in all_candidates):
            # A real X attachment was present but only a playlist or audio was
            # available. Ignore third-party images, tracking pixels and avatars.
            data["unsupported_media"] = True

        includes: dict[str, Any] = {"media": includes_media} if includes_media else {}
        return XPostEnvelope(data=data, includes=includes)

    @staticmethod
    def _build_media(
        candidates: list[dict[str, Any]],
        *,
        thumbnails: list[str],
        post_id: str,
    ) -> tuple[list[str], list[dict[str, Any]]]:
        media_keys: list[str] = []
        includes_media: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        video_posters: set[str] = set()
        gif_urls: set[str] = set()

        for candidate in candidates:
            check_deadline()
            poster = _normalize_twimg_media_url(candidate.get("preview_image_url"))
            if poster:
                video_posters.add(poster)
            # An HTML image may precede the enclosure that declares its MIME type.
            if any(_is_gif_type(candidate.get(field)) for field in ("content_type", "type", "medium", "hint")):
                declared = _normalize_twimg_media_url(candidate.get("url"))
                if declared:
                    gif_urls.add(declared)

        for idx, candidate in enumerate(candidates):
            check_deadline()
            url = _normalize_twimg_media_url(candidate.get("url"))
            if not url or url in seen_urls:
                continue
            parsed = urlsplit(url)
            lower_path = parsed.path.lower()
            content_type = str(candidate.get("content_type") or "").lower()
            medium = str(candidate.get("medium") or "").lower()
            hint = str(candidate.get("hint") or "").lower()

            if (".m3u8" in lower_path or "mpegurl" in content_type or content_type.startswith("audio/")
                    or medium == "audio" or hint == "audio" or lower_path.endswith((".mp3", ".m4a", ".wav", ".ogg"))):
                continue

            is_video = (parsed.hostname == "video.twimg.com" or content_type.startswith("video/")
                        or medium == "video" or hint == "video")
            if not is_video and url in video_posters:
                continue
            if url in gif_urls or _is_gif_url(url) or (is_video and "/tweet_video/" in lower_path):
                media_type = "animated_gif"
                prefix = "16"
            elif is_video:
                media_type = "video"
                prefix = "7"
            else:
                media_type = "photo"
                prefix = "3"

            seen_urls.add(url)
            media_key = f"{prefix}_rss_{post_id}_{idx}"[:64]
            record: dict[str, Any] = {
                "media_key": media_key,
                "type": media_type,
                "url": url,
            }
            poster = _normalize_twimg_media_url(candidate.get("preview_image_url"))
            if not poster and media_type in {"video", "animated_gif"} and thumbnails:
                poster = thumbnails[0]
            if poster:
                record["preview_image_url"] = poster
            if candidate.get("width"):
                record["width"] = candidate["width"]
            if candidate.get("height"):
                record["height"] = candidate["height"]
            if candidate.get("alt_text"):
                record["alt_text"] = candidate["alt_text"]

            media_keys.append(media_key)
            includes_media.append(record)
            if len(media_keys) >= MAX_RSS_MEDIA_CANDIDATES:
                break

        return media_keys, includes_media


class FallbackXProvider:
    supports_stream = False
    manages_rate_limits = True

    def __init__(self, primary: XSourceProvider, fallback: XSourceProvider | None, *, allow_verified_404: bool = False,
                 rate_limits: PublicRateLimits | None = None) -> None:
        self.primary = primary
        self.fallback = fallback
        self.provider_name = primary.provider_name
        self.supports_pagination = getattr(primary, "supports_pagination", False) is True
        self._allow_verified_404 = allow_verified_404 and isinstance(fallback, RssXProvider)
        self._limits = rate_limits or PublicRateLimits()
        self._primary_endpoint = self._endpoint(primary)
        self._fallback_endpoint = self._endpoint(fallback) if fallback is not None else None

    @staticmethod
    def _endpoint(provider):
        if isinstance(provider, RssXProvider):
            return provider._url_template
        if isinstance(provider, FxTwitterProvider):
            return provider._base_url
        return provider.provider_name

    def _should_fallback(self, exc: XApiError) -> bool:
        if exc.title in {"local_request_limit", "local_budget_unavailable"}:
            return False
        if exc.status_code == 404 or exc.title == "not_found":
            return self._allow_verified_404
        if exc.status_code is None:
            return True
        if exc.status_code == 429 or exc.status_code >= 500:
            return True
        if exc.title in {"network_unavailable", "invalid_response", "rate_limited"}:
            return True
        return False

    def _retry(self, failure: XApiError, source_id: str, operation: Callable[[], Any]) -> Any:
        check_deadline()
        log_skip(_LOGGER, "public.primary", "trying_fallback", source_id=source_id)
        try:
            return operation()
        except XApiError as secondary:
            log_skip(_LOGGER, "public.fallback", "unavailable", source_id=source_id)
            # Never lose a local budget halt or primary rate-limit backoff
            # to an unrelated 404 returned by the optional feed.
            if secondary.title in {"local_request_limit", "local_budget_unavailable"}:
                raise
            if (failure.status_code == secondary.status_code == 429
                    and (secondary.retry_after or 0) < (failure.retry_after or 0)):
                raise
            if failure.status_code == 429 or secondary.status_code == 404:
                raise failure from None
            raise
        except ValueError:
            raise failure from None

    def lookup_user(self, username: str) -> XUser:
        account = _validate_username(username)
        try:
            return self._limits.call(
                self._primary_endpoint, "lookup", account, lambda: self.primary.lookup_user(username),
            )
        except XApiError as exc:
            if self.fallback is None or not self._should_fallback(exc):
                raise
            return self._retry(exc, username, lambda: self._limits.call(
                self._fallback_endpoint, "lookup", account, lambda: self.fallback.lookup_user(username),
            ))

    def fetch_user_posts(
        self,
        x_user_id: str,
        *,
        username: str | None = None,
        since_id: str | None = None,
        start_time: str | None = None,
        max_pages: int = 3,
        pagination_token: str | None = None,
        return_page: bool = False,
    ) -> list[XPostEnvelope]:
        account = _validate_source(x_user_id, username) or f"id:{x_user_id}"
        options = {}
        if pagination_token is not None or return_page:
            options = {"pagination_token": pagination_token, "return_page": return_page}
        try:
            return self._limits.call(
                self._primary_endpoint, "timeline", account,
                lambda: self.primary.fetch_user_posts(
                    x_user_id, username=username, since_id=since_id, start_time=start_time,
                    max_pages=max_pages, **options,
                ),
            )
        except XApiError as exc:
            # A cursor is opaque and provider-specific. Switching to a fresh
            # RSS snapshot here would silently skip the remaining FX pages.
            if self.fallback is None or pagination_token is not None or not self._should_fallback(exc):
                raise
            posts = self._retry(
                exc, x_user_id,
                lambda: self._limits.call(
                    self._fallback_endpoint, "timeline", account,
                    lambda: self.fallback.fetch_user_posts(
                        x_user_id, username=username, since_id=since_id, start_time=start_time, max_pages=max_pages,
                    ),
                ),
            )
            if exc.status_code == 404 and not posts:
                raise
            return XPostPage(
                posts, is_fallback=True, truncated=getattr(posts, "truncated", False),
                primary_retry_after=exc.retry_after if exc.status_code == 429 else None,
            )


def build_public_x_provider(settings: Any, *, observer=None, budget=None) -> XSourceProvider:
    from apps.platform_policy import XRequestBudget

    # API lookups and collector reads already share a persistent request budget.
    # Keep standalone single-provider adapters unchanged when no store is present.
    limits = PublicRateLimits(budget.session_factory) if isinstance(budget, XRequestBudget) else None
    provider_kind = (getattr(settings, "x_collector_provider", None) or "fxtwitter").strip().lower()
    timeout_seconds = getattr(settings, "x_api_timeout_seconds", 20) or 20
    raw_rss_template = getattr(settings, "x_rss_url_template", None)
    rss_template = raw_rss_template.strip() if isinstance(raw_rss_template, str) and raw_rss_template.strip() else None
    raw_base_url = getattr(settings, "fxtwitter_api_base_url", None)
    base_url = raw_base_url.strip() if isinstance(raw_base_url, str) and raw_base_url.strip() else DEFAULT_FXTWITTER_BASE_URL

    if provider_kind == "rss":
        rss = RssXProvider(
            url_template=rss_template or DEFAULT_RSS_URL_TEMPLATE,
            timeout_seconds=timeout_seconds,
            observer=observer,
            budget=budget,
        )
        return FallbackXProvider(rss, None, rate_limits=limits) if limits else rss
    if provider_kind in {"fxtwitter", "auto"}:
        fx = FxTwitterProvider(
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            observer=observer,
            budget=budget,
        )
        if rss_template:
            rss = RssXProvider(
                url_template=rss_template,
                timeout_seconds=timeout_seconds,
                observer=observer,
                budget=budget,
            )
            return FallbackXProvider(fx, rss, allow_verified_404=True, rate_limits=limits)
        return FallbackXProvider(fx, None, rate_limits=limits) if limits else fx
    raise ValueError("Unsupported public X collector provider")

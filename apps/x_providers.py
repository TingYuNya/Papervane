from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
from html.parser import HTMLParser
import http.client
from io import BytesIO
import ipaddress
import json
import math
import re
import socket
import ssl
import threading
import time
from typing import Any, Callable, Protocol, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, build_opener, getproxies
import xml.etree.ElementTree as ET
from xml.parsers import expat
import zlib

from apps.avatars import valid_x_avatar_url
from apps.x_api import NoRedirect, XApiError, XPostEnvelope, XUser


DEFAULT_FXTWITTER_BASE_URL = "https://api.fxtwitter.com"
DEFAULT_RSS_URL_TEMPLATE = "https://fxtwitter.com/{username}/feed.xml"
DEFAULT_USER_AGENT = "RelayDesk/0.6"
MAX_USER_AGENT_LENGTH = 256
MAX_CURSOR_LENGTH = 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_RETRY_AFTER_SECONDS = 86400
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
STATUS_ID_RE = re.compile(r"/status(?:es)?/([0-9]{1,32})(?:[/?#]|$)")
STATUS_HANDLE_ID_RE = re.compile(r"(?:/i/web|/([A-Za-z0-9_]{1,32}))/status(?:es)?/([0-9]{1,32})(?:[/?#]|$)", re.IGNORECASE)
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
_NO_REDIRECT_OPENER = build_opener(NoRedirect)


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
            sock.settimeout(self.timeout)
            sock.connect((self._pinned_ip, self.port))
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
    ) -> None:
        self._pool = pool
        self._key = key
        self._conn = conn
        self._response = response
        self._reusable = reusable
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
        if not chunk:
            self._eof = True
        return chunk

    def read(self, size: int = -1) -> bytes:
        chunk = self._response.read(size)
        if not chunk or size < 0:
            self._eof = True
        return chunk

    def close(self, *, reusable: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        conn_header = (self.headers.get("Connection") or "").lower() if self.headers else ""
        can_reuse = (
            reusable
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
        self._resolver = resolver or socket.getaddrinfo
        self._lock = threading.Lock()
        self._idle: dict[tuple[str, str, int, bool], list[tuple[float, http.client.HTTPConnection]]] = {}

    def _resolve_pinned_ip(self, host: str, port: int, *, allow_private: bool) -> str:
        try:
            records = self._resolver(host, port, type=socket.SOCK_STREAM)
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
                raise URLError("Resolved IP address is blocked") from exc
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
        ctx = _get_ssl_context() if scheme == "https" else None
        if self._connection_factory is not None:
            return self._connection_factory(scheme, host, port, timeout, ctx)
        pinned_ip = self._resolve_pinned_ip(host, port, allow_private=allow_private)
        if scheme == "https":
            assert ctx is not None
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

        for attempt in range(2):
            conn, from_pool = self._checkout(key, float(timeout)) if reusable else (
                self._open_new_connection(scheme, hostname, port, float(timeout), allow_private=allow_private),
                False,
            )
            try:
                conn.request(method, target, headers=headers)
                response = conn.getresponse()
            except (http.client.RemoteDisconnected, http.client.BadStatusLine, BrokenPipeError, ConnectionResetError):
                try:
                    conn.close()
                except Exception:
                    pass
                if from_pool and attempt == 0:
                    continue
                raise
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass
                raise

            if response.status in REDIRECT_STATUS_CODES or response.status >= 400:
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
            )
        raise URLError("Connection retry exhausted")


_HTTP_POOL = _SafeHttpConnectionPool()


def urlopen(request: Request, *, timeout: int | float):
    scheme = (urlsplit(request.full_url).scheme or "").lower()
    proxies = getproxies()
    if proxies and (scheme in proxies or "all" in proxies):
        return _NO_REDIRECT_OPENER.open(request, timeout=timeout)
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
    except ValueError as exc:
        raise ValueError("Invalid FxTwitter base_url") from exc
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
    except ValueError as exc:
        raise ValueError("Invalid RSS url_template") from exc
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
    if hostname not in ALLOWED_MEDIA_HOSTS:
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
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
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


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        if not math.isfinite(value) or value < 0 or value > 4102444800:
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
    except ValueError:
        pass
    try:
        parsed = datetime.strptime(text, "%a %b %d %H:%M:%S %z %Y")
        return parsed.astimezone(timezone.utc)
    except ValueError:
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
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        parsed = int(value)
        return parsed if parsed > 0 else None
    return None


def _strip_tco(text: str) -> str:
    return TCO_URL_RE.sub("", text)


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    return tag.lower()


def _decode_xml_bytes(raw: bytes) -> str:
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    return raw.decode("utf-8")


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

    parser.Parse(text.encode("utf-8"), True)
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

    def _add_media_candidate(self, candidate: dict[str, Any]) -> None:
        if len(self.media_candidates) < MAX_RSS_MEDIA_CANDIDATES:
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
        if lower == "a" and self._quote_depth > 0:
            href = attr_map.get("href", "")
            match = STATUS_ID_RE.search(href)
            if match:
                self.quoted_status_ids.append(match.group(1))
        if lower == "img":
            src = attr_map.get("src", "").strip()
            if src:
                self._add_media_candidate(
                    {
                        "url": src,
                        "hint": "photo",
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
        elif lower == "source":
            src = attr_map.get("src", "").strip()
            if src:
                poster = self._video_poster_stack[-1] if self._video_poster_stack else None
                self._add_media_candidate(
                    {
                        "url": src,
                        "hint": "video",
                        "content_type": attr_map.get("type", "").strip().lower(),
                        "preview_image_url": poster,
                    }
                )

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1
            return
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
        except RequestLimitReached as exc:
            raise XApiError(429, "local_request_limit", "本地 UTC 日请求上限已达到") from exc
        except PolicyUnavailable as exc:
            raise XApiError(None, "local_budget_unavailable", "本地请求预算暂不可用") from exc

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
        self._check_budget()
        self._observe("attempt")
        effective_timeout = min(self._timeout_seconds, 30)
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
        except (URLError, TimeoutError, socket.timeout, http.client.HTTPException, OSError):
            self._observe("network_error")
            raise XApiError(None, "network_unavailable", f"无法连接 {provider_label}") from None
        except XApiError:
            raise


class FxTwitterProvider(_BaseHttpXProvider):
    provider_name = "fxtwitter"
    supports_stream = False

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
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", "FxTwitter 返回了无效 JSON") from exc
        if not isinstance(payload, dict):
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", "FxTwitter 返回格式无效")
        code = payload.get("code")
        if isinstance(code, int) and not isinstance(code, bool) and code >= 400:
            if code == 404:
                raise XApiError(404, "not_found", "X 用户不存在")
            if code == 429:
                raise XApiError(429, "rate_limited", "FxTwitter 请求频率受限")
            raise XApiError(code, "http_error", f"FxTwitter 返回错误状态 {code}")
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
    ) -> list[XPostEnvelope]:
        since_id_int, start_dt = _parse_boundaries(since_id, start_time, max_pages)
        handle, encoded_handle = self._resolve_profile_handle(x_user_id, username)

        envelopes: list[XPostEnvelope] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor_bottom: str | None = None

        for page_index in range(max_pages):
            path = f"/2/profile/{encoded_handle}/statuses"
            if cursor_bottom:
                path = f"{path}?{urlencode({'cursor': cursor_bottom})}"
            payload = self._get_json(path)
            raw_items = self._extract_timeline_items(payload)
            if not raw_items:
                break

            implicit_pinned_index = (
                self._detect_implicit_pinned_index(
                    raw_items,
                    page_index=page_index,
                    x_user_id=x_user_id,
                    expected_handle=handle,
                )
                if (since_id_int is not None or start_dt is not None)
                else None
            )
            reached_boundary = False

            for idx, item in enumerate(raw_items):
                if not isinstance(item, dict):
                    continue
                if not self._belongs_to_source(item, x_user_id=x_user_id, expected_handle=handle):
                    continue
                post_id = _as_non_empty_id(item.get("id"))
                if not post_id or not NUMERIC_ID_RE.fullmatch(post_id):
                    continue

                is_pinned = bool(item.get("pinned") or item.get("is_pinned") or item.get("pinned_tweet")) or (
                    idx == implicit_pinned_index
                )
                if since_id_int is not None and int(post_id) <= since_id_int:
                    if is_pinned:
                        continue
                    reached_boundary = True
                    break

                created_dt = self._parse_tweet_created_at(item)
                if created_dt is None:
                    continue

                if start_dt is not None and created_dt < start_dt:
                    if is_pinned:
                        continue
                    reached_boundary = True
                    break

                if post_id in seen_ids:
                    continue
                seen_ids.add(post_id)
                envelopes.append(self._tweet_to_envelope(item, post_id=post_id, created_dt=created_dt, x_user_id=x_user_id))

            if reached_boundary:
                break

            cursor_obj = payload.get("cursor")
            next_cursor = cursor_obj.get("bottom") if isinstance(cursor_obj, dict) else None
            if (
                not isinstance(next_cursor, str)
                or not next_cursor
                or len(next_cursor) > MAX_CURSOR_LENGTH
                or _has_unsafe_chars(next_cursor)
                or next_cursor in seen_cursors
            ):
                break
            seen_cursors.add(next_cursor)
            cursor_bottom = next_cursor

        return envelopes

    @staticmethod
    def _resolve_profile_handle(x_user_id: str, username: str | None) -> tuple[str | None, str]:
        if username is not None:
            valid_username = _validate_username(username)
            return valid_username.lower(), quote(valid_username, safe="")
        if isinstance(x_user_id, str) and x_user_id.startswith("rss:"):
            candidate = x_user_id[4:]
            valid_username = _validate_username(candidate)
            return valid_username.lower(), quote(valid_username, safe="")
        if not isinstance(x_user_id, str) or not NUMERIC_ID_RE.fullmatch(x_user_id):
            raise ValueError("Invalid x_user_id")
        return None, quote(f"id:{x_user_id}", safe=":")

    def _extract_timeline_items(self, payload: dict[str, Any]) -> list[Any]:
        for key in ("statuses", "results", "tweets"):
            if key in payload:
                value = payload.get(key)
                if isinstance(value, list):
                    return value
                self._observe("invalid_response")
                raise XApiError(None, "invalid_response", "FxTwitter 时间线响应列表字段无效")
        self._observe("invalid_response")
        raise XApiError(None, "invalid_response", "FxTwitter 时间线响应缺少推文列表")

    @staticmethod
    def _actor_matches_source(actor: Any, *, x_user_id: str, expected_handle: str | None) -> bool | None:
        if not isinstance(actor, dict):
            return None
        actor_id = _as_non_empty_id(actor.get("id"))
        actor_handle = actor.get("screen_name") or actor.get("username")
        is_rss_id = isinstance(x_user_id, str) and x_user_id.startswith("rss:")
        if not is_rss_id and actor_id is not None:
            return actor_id == x_user_id
        if expected_handle and isinstance(actor_handle, str) and actor_handle.strip():
            return actor_handle.strip().lower() == expected_handle
        return None

    @classmethod
    def _belongs_to_source(cls, item: dict[str, Any], *, x_user_id: str, expected_handle: str | None) -> bool:
        retweeted_by_match = cls._actor_matches_source(
            item.get("retweeted_by"),
            x_user_id=x_user_id,
            expected_handle=expected_handle,
        )
        if retweeted_by_match is True:
            return True
        author_match = cls._actor_matches_source(
            item.get("author"),
            x_user_id=x_user_id,
            expected_handle=expected_handle,
        )
        return author_match is True

    def _detect_implicit_pinned_index(
        self,
        raw_items: list[Any],
        *,
        page_index: int,
        x_user_id: str,
        expected_handle: str | None,
    ) -> int | None:
        if page_index != 0 or len(raw_items) < 2:
            return None
        first_own_idx: int | None = None
        first_own_id: int | None = None
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict) or not self._belongs_to_source(item, x_user_id=x_user_id, expected_handle=expected_handle):
                continue
            post_id = _as_non_empty_id(item.get("id"))
            if not post_id or not NUMERIC_ID_RE.fullmatch(post_id):
                continue
            numeric = int(post_id)
            if first_own_idx is None:
                first_own_idx = idx
                first_own_id = numeric
            elif first_own_id is not None and numeric > first_own_id:
                return first_own_idx
        return None

    @staticmethod
    def _parse_tweet_created_at(item: dict[str, Any]) -> datetime | None:
        ts = item.get("created_timestamp")
        if ts is not None:
            parsed = _parse_datetime(ts)
            if parsed is not None:
                return parsed
        return _parse_datetime(item.get("created_at"))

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
        if note_text and len(note_text) > len(chosen):
            chosen = note_text
        if not chosen:
            article = item.get("article")
            if isinstance(article, dict):
                title = article.get("title") if isinstance(article.get("title"), str) else ""
                preview = article.get("preview_text") if isinstance(article.get("preview_text"), str) else ""
                chosen = "\n\n".join(part.strip() for part in (title, preview) if part.strip())
        return chosen.replace("\x00", "")

    @staticmethod
    def _extract_referenced_tweets(item: dict[str, Any], text: str) -> list[dict[str, str]]:
        refs: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def _add(ref_type: str, ref_id: Any) -> None:
            resolved_id = _as_non_empty_id(ref_id) or "unknown"
            key = (ref_type, resolved_id)
            if key not in seen:
                seen.add(key)
                refs.append({"type": ref_type, "id": resolved_id})

        existing = item.get("referenced_tweets")
        if isinstance(existing, list):
            for ref in existing:
                if isinstance(ref, dict) and ref.get("type") in {"replied_to", "quoted", "retweeted"}:
                    _add(ref["type"], ref.get("id"))

        reply_id = (
            item.get("replying_to_status")
            or item.get("in_reply_to_status_id_str")
            or item.get("in_reply_to_status_id")
        )
        if reply_id:
            _add("replied_to", reply_id)
        elif isinstance(item.get("replying_to"), str) and item["replying_to"].strip():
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
            or isinstance(item.get("retweeted_by"), dict)
        ):
            _add("retweeted", item.get("retweeted_status_id") or item.get("id"))
        elif not any(r["type"] == "retweeted" for r in refs) and FX_RT_PREFIX_RE.match(text[:64]):
            _add("retweeted", "unknown")

        return refs

    @staticmethod
    def _select_best_mp4_url(media_item: dict[str, Any]) -> str | None:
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
                if content_type == "video/mp4" or container == "mp4" or lower_path.endswith(".mp4") or ".mp4" in url:
                    raw_bitrate = entry.get("bitrate") if "bitrate" in entry else entry.get("bit_rate")
                    bitrate = raw_bitrate if isinstance(raw_bitrate, int) and not isinstance(raw_bitrate, bool) else 0
                    candidates.append((bitrate, url))

        direct_url = _normalize_twimg_media_url(media_item.get("url"))
        if direct_url:
            lower_path = urlsplit(direct_url).path.lower()
            if ".m3u8" not in lower_path and (lower_path.endswith(".mp4") or ".mp4" in direct_url):
                candidates.append((0, direct_url))

        if not candidates:
            return None
        return max(candidates, key=lambda pair: pair[0])[1]

    def _extract_media(self, item: dict[str, Any], *, post_id: str) -> tuple[list[str], list[dict[str, Any]]]:
        media_block = item.get("media")
        raw_media: list[Any] = []
        if isinstance(media_block, dict):
            all_items = media_block.get("all")
            if isinstance(all_items, list) and all_items:
                raw_media = list(all_items)
            else:
                photos = media_block.get("photos")
                videos = media_block.get("videos")
                if isinstance(photos, list):
                    raw_media.extend(photos)
                if isinstance(videos, list):
                    raw_media.extend(videos)
        elif isinstance(media_block, list):
            raw_media = list(media_block)

        media_keys: list[str] = []
        includes_media: list[dict[str, Any]] = []
        used_keys: set[str] = set()
        seen_urls: set[str] = set()

        for idx, entry in enumerate(raw_media):
            if not isinstance(entry, dict):
                continue
            raw_type = str(entry.get("type") or "").strip().lower()
            if raw_type in {"photo", "image"}:
                media_type = "photo"
                prefix = "3"
                url = _normalize_twimg_media_url(entry.get("url"))
            elif raw_type in {"gif", "animated_gif"}:
                media_type = "animated_gif"
                prefix = "16"
                url = self._select_best_mp4_url(entry)
            elif raw_type == "video":
                media_type = "video"
                prefix = "7"
                url = self._select_best_mp4_url(entry)
            else:
                continue

            if not url or url in seen_urls:
                continue
            seen_urls.add(url)

            raw_key = entry.get("media_key")
            if isinstance(raw_key, str) and raw_key.strip() and len(raw_key.strip()) <= 64:
                media_key = raw_key.strip()
            else:
                entry_id = _as_non_empty_id(entry.get("id"))
                media_key = f"{prefix}_{entry_id}" if entry_id else f"{prefix}_{post_id}_{idx}"
                media_key = media_key[:64]
            if media_key in used_keys:
                media_key = f"{prefix}_{post_id}_{idx}"[:64]
            used_keys.add(media_key)

            preview = _normalize_twimg_media_url(entry.get("preview_image_url") or entry.get("thumbnail_url"))
            alt_text = entry.get("alt_text") if isinstance(entry.get("alt_text"), str) else entry.get("altText")
            normalized_alt = alt_text.strip() if isinstance(alt_text, str) and alt_text.strip() else None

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

        return media_keys, includes_media

    @staticmethod
    def _extract_media_short_url_entities(
        item: dict[str, Any],
        *,
        text: str,
        media_keys: list[str],
    ) -> list[dict[str, str]]:
        if not media_keys:
            return []
        entities_urls: list[dict[str, str]] = []
        seen_shorts: set[str] = set()
        default_key = media_keys[0]

        def _add_short(short_url: Any, *, media_key: str | None = None, expanded_url: Any = None) -> None:
            if not isinstance(short_url, str) or not TCO_URL_RE.fullmatch(short_url):
                return
            if short_url in seen_shorts or short_url not in text:
                return
            seen_shorts.add(short_url)
            entry: dict[str, str] = {"url": short_url, "media_key": media_key if media_key in media_keys else default_key}
            if isinstance(expanded_url, str) and expanded_url:
                entry["expanded_url"] = expanded_url
            entities_urls.append(entry)

        raw_obj = item.get("raw_text")
        facets = raw_obj.get("facets") if isinstance(raw_obj, dict) else None
        if isinstance(facets, list):
            for facet in facets:
                if not isinstance(facet, dict):
                    continue
                if facet.get("type") == "media":
                    _add_short(facet.get("original") or facet.get("url"), expanded_url=facet.get("replacement"))

        existing_entities = item.get("entities")
        urls = existing_entities.get("urls") if isinstance(existing_entities, dict) else None
        if isinstance(urls, list):
            for url_item in urls:
                if not isinstance(url_item, dict):
                    continue
                _add_short(
                    url_item.get("url"),
                    media_key=url_item.get("media_key") if isinstance(url_item.get("media_key"), str) else None,
                    expanded_url=url_item.get("expanded_url"),
                )

        return entities_urls

    def _tweet_to_envelope(
        self,
        item: dict[str, Any],
        *,
        post_id: str,
        created_dt: datetime,
        x_user_id: str,
    ) -> XPostEnvelope:
        author = item.get("author")
        retweeted_by = item.get("retweeted_by")
        tweet_author_id = _as_non_empty_id(author.get("id")) if isinstance(author, dict) else None
        retweeter_id = _as_non_empty_id(retweeted_by.get("id")) if isinstance(retweeted_by, dict) else None
        if isinstance(x_user_id, str) and x_user_id.startswith("rss:"):
            effective_author_id = x_user_id
        elif retweeter_id is not None:
            effective_author_id = retweeter_id
        else:
            effective_author_id = tweet_author_id or x_user_id

        text = self._extract_tweet_text(item)
        conversation_id = _as_non_empty_id(item.get("conversation_id")) or post_id
        referenced_tweets = self._extract_referenced_tweets(item, text)
        media_keys, includes_media = self._extract_media(item, post_id=post_id)
        entity_urls = self._extract_media_short_url_entities(item, text=text, media_keys=media_keys)

        data: dict[str, Any] = {
            "id": post_id,
            "author_id": effective_author_id,
            "conversation_id": conversation_id,
            "text": text,
            "created_at": _format_utc_iso(created_dt),
        }
        if referenced_tweets:
            data["referenced_tweets"] = referenced_tweets
        if media_keys:
            data["attachments"] = {"media_keys": media_keys}
        if entity_urls:
            data["entities"] = {"urls": entity_urls}

        includes: dict[str, Any] = {"media": includes_media} if includes_media else {}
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
        except (expat.ExpatError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            self._observe("invalid_response")
            raise XApiError(None, "invalid_response", "RSS XML 响应无效或包含禁止的实体声明") from exc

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

    def lookup_user(self, username: str) -> XUser:
        valid_username = _validate_username(username)
        root = self._fetch_feed_root(valid_username)
        normalized_username = valid_username.lower()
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
        effective_author_id = (
            x_user_id.strip()
            if isinstance(x_user_id, str) and x_user_id.strip() and len(x_user_id.strip()) <= 32
            else f"rss:{resolved_username.lower()}"
        )

        root_tag = _local_tag(root.tag)
        if root_tag == "rss":
            channel = next(child for child in root if _local_tag(child.tag) == "channel")
            entries = [child for child in channel if _local_tag(child.tag) == "item"]
        else:
            entries = [child for child in root if _local_tag(child.tag) == "entry"]

        envelopes: list[XPostEnvelope] = []
        seen_ids: set[str] = set()

        for entry in entries:
            envelope = self._entry_to_envelope(
                entry,
                is_atom=(root_tag == "feed"),
                author_id=effective_author_id,
                expected_username=resolved_username.lower(),
                since_id_int=since_id_int,
                start_dt=start_dt,
            )
            if envelope is None:
                continue
            post_id = envelope.data["id"]
            if post_id in seen_ids:
                continue
            seen_ids.add(post_id)
            envelopes.append(envelope)

        return envelopes

    @staticmethod
    def _resolve_username(x_user_id: str, username: str | None) -> str:
        if username is not None:
            return _validate_username(username)
        if isinstance(x_user_id, str) and x_user_id.startswith("rss:"):
            return _validate_username(x_user_id[4:])
        raise ValueError("RssXProvider requires a valid username")

    @staticmethod
    def _entry_to_envelope(
        entry: ET.Element,
        *,
        is_atom: bool,
        author_id: str,
        expected_username: str,
        since_id_int: int | None,
        start_dt: datetime | None,
    ) -> XPostEnvelope | None:
        id_candidates: list[str] = []
        date_candidates: list[str] = []
        title_text = ""
        html_blocks_by_priority: dict[str, str] = {}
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
                else:
                    if href:
                        id_candidates.append(href)
                    if text_val:
                        id_candidates.append(text_val)
            elif tag in {"guid", "id"} and text_val:
                id_candidates.append(text_val)
            elif tag in {"pubdate", "published", "updated", "date"} and text_val:
                date_candidates.append(text_val)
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
                block = text_val
                if not block and len(child) > 0:
                    block = "".join(ET.tostring(sub, encoding="unicode") for sub in child).strip()
                if block and tag not in html_blocks_by_priority:
                    html_blocks_by_priority[tag] = block

        post_id: str | None = None
        link_handle: str | None = None
        for candidate in id_candidates:
            handle_match = STATUS_HANDLE_ID_RE.search(candidate)
            if handle_match:
                link_handle = handle_match.group(1)
                post_id = handle_match.group(2)
                break
            match = STATUS_ID_RE.search(candidate)
            if match:
                post_id = match.group(1)
                break
        if not post_id:
            return None
        if since_id_int is not None and int(post_id) <= since_id_int:
            return None

        created_dt: datetime | None = None
        for raw_date in date_candidates:
            created_dt = _parse_datetime(raw_date)
            if created_dt is not None:
                break
        if created_dt is None:
            return None

        if start_dt is not None and created_dt < start_dt:
            return None

        extractor = _RssHtmlExtractor()
        primary_html = next(
            (html_blocks_by_priority[k] for k in ("encoded", "content", "description", "summary") if k in html_blocks_by_priority),
            "",
        )
        if primary_html:
            extractor.feed(primary_html[:MAX_HTML_INPUT_CHARS])
            extractor.close()
        clean_text = extractor.cleaned_text() or title_text

        all_candidates = [*extractor.media_candidates, *xml_media_candidates]
        media_keys, includes_media = RssXProvider._build_media(
            all_candidates,
            thumbnails=thumbnails,
            post_id=post_id,
        )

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
        for quoted_id in extractor.quoted_status_ids:
            if quoted_id != post_id and "quoted" not in ref_seen:
                referenced_tweets.append({"type": "quoted", "id": quoted_id})
                ref_seen.add("quoted")

        if link_handle is not None and link_handle.lower() not in {expected_username, "i"} and "retweeted" not in ref_seen:
            return None

        data: dict[str, Any] = {
            "id": post_id,
            "author_id": author_id,
            "conversation_id": post_id,
            "text": clean_text.replace("\x00", ""),
            "created_at": _format_utc_iso(created_dt),
        }
        if referenced_tweets:
            data["referenced_tweets"] = referenced_tweets
        if media_keys:
            data["attachments"] = {"media_keys": media_keys}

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

        for candidate in candidates:
            poster = _normalize_twimg_media_url(candidate.get("preview_image_url"))
            if poster:
                video_posters.add(poster)

        for idx, candidate in enumerate(candidates):
            url = _normalize_twimg_media_url(candidate.get("url"))
            if not url or url in seen_urls:
                continue
            parsed = urlsplit(url)
            lower_path = parsed.path.lower()
            content_type = str(candidate.get("content_type") or "").lower()
            medium = str(candidate.get("medium") or "").lower()
            hint = str(candidate.get("hint") or "").lower()

            if ".m3u8" in lower_path or "mpegurl" in content_type:
                continue

            if parsed.hostname == "video.twimg.com" or content_type.startswith("video/") or medium == "video" or hint == "video":
                if "/tweet_video/" in lower_path:
                    media_type = "animated_gif"
                    prefix = "16"
                else:
                    media_type = "video"
                    prefix = "7"
            else:
                if url in video_posters:
                    continue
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

        return media_keys, includes_media


class FallbackXProvider:
    supports_stream = False

    def __init__(self, primary: XSourceProvider, fallback: XSourceProvider) -> None:
        self.primary = primary
        self.fallback = fallback
        self.provider_name = primary.provider_name

    @staticmethod
    def _should_fallback(exc: XApiError) -> bool:
        if exc.status_code == 404 or exc.title == "not_found":
            return False
        if exc.title in {"local_request_limit", "local_budget_unavailable"}:
            return False
        if exc.status_code is None:
            return True
        if exc.status_code == 429 or exc.status_code >= 500:
            return True
        if exc.title in {"network_unavailable", "invalid_response", "rate_limited"}:
            return True
        return False

    def lookup_user(self, username: str) -> XUser:
        try:
            return self.primary.lookup_user(username)
        except XApiError as exc:
            if not self._should_fallback(exc):
                raise
            return self.fallback.lookup_user(username)

    def fetch_user_posts(
        self,
        x_user_id: str,
        *,
        username: str | None = None,
        since_id: str | None = None,
        start_time: str | None = None,
        max_pages: int = 3,
    ) -> list[XPostEnvelope]:
        try:
            return self.primary.fetch_user_posts(
                x_user_id,
                username=username,
                since_id=since_id,
                start_time=start_time,
                max_pages=max_pages,
            )
        except XApiError as exc:
            if not self._should_fallback(exc):
                raise
            try:
                return self.fallback.fetch_user_posts(
                    x_user_id,
                    username=username,
                    since_id=since_id,
                    start_time=start_time,
                    max_pages=max_pages,
                )
            except ValueError:
                raise exc


def build_public_x_provider(settings: Any, *, observer=None, budget=None) -> XSourceProvider:
    provider_kind = (getattr(settings, "x_collector_provider", None) or "fxtwitter").strip().lower()
    timeout_seconds = getattr(settings, "x_api_timeout_seconds", 20) or 20
    raw_rss_template = getattr(settings, "x_rss_url_template", None)
    rss_template = raw_rss_template.strip() if isinstance(raw_rss_template, str) and raw_rss_template.strip() else None
    raw_base_url = getattr(settings, "fxtwitter_api_base_url", None)
    base_url = raw_base_url.strip() if isinstance(raw_base_url, str) and raw_base_url.strip() else DEFAULT_FXTWITTER_BASE_URL

    if provider_kind == "rss":
        return RssXProvider(
            url_template=rss_template or DEFAULT_RSS_URL_TEMPLATE,
            timeout_seconds=timeout_seconds,
            observer=observer,
            budget=budget,
        )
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
            return FallbackXProvider(fx, rss)
        return fx
    raise ValueError(f"Unsupported public X collector provider: {provider_kind}")
